"""Console tools — three tiers of vendor-agnostic serial-console access.

tier 1 (driver): console_command / console_get_config / console_send_config
tier 2 (expect): console_expect
tier 3 (raw):    console_read / console_write / console_wait_for
any tier:        console_login (sign in with the stored lab login)
                 console_credentials (which stored login a node gets — never
                 the password)

Console logins live server-side (see eveng_mcp/credentials.py). Every tool
here scrubs stored secrets from what it returns, so a password the device
echoes (or a desynced login typing one in clear) never reaches the client.
"""

from __future__ import annotations

import functools
import time
from collections.abc import Callable

from eveng_mcp.client import EvengClient, EvengError
from eveng_mcp.config import Config
from eveng_mcp.console import TelnetConsole, at_login_prompt, driver_run, login_walk
from eveng_mcp.credentials import Credential, CredentialStore
from eveng_mcp.inventory import PlatformMap, node_to_device
from eveng_mcp.tools._common import make_tool


async def _find_device(
    client: EvengClient, platforms: PlatformMap, lab_path: str, node: str
) -> dict:
    """Resolve a node by name or id to its inventory view; require a usable
    telnet console."""
    nodes = await client.get_nodes(lab_path)
    match = None
    for node_id, obj in nodes.items():
        if obj.get("name") == node or str(node_id) == str(node):
            match = (node_id, obj)
            break
    if match is None:
        raise EvengError(
            f"Node {node!r} not found in {lab_path}. "
            f"Available: {sorted(o.get('name', '?') for o in nodes.values())}"
        )
    dev = node_to_device(lab_path, match[0], match[1], platforms)
    if dev["state"] != "running":
        raise EvengError(f"Node {dev['name']} is {dev['state']} — start it first")
    con = dev["console"]
    if con["protocol"] != "telnet" or not con["port"]:
        raise EvengError(
            f"Node {dev['name']} has no telnet console "
            f"(protocol={con['protocol']}) — VNC consoles cannot be text-driven"
        )
    return dev


def register(mcp, cfg: Config, client: EvengClient, platforms: PlatformMap) -> None:
    tool = make_tool(mcp, cfg)
    store = CredentialStore.for_config(cfg)

    def scrubbed(fn: Callable) -> Callable:
        """Strip every stored secret (and a per-call password) from the
        tool's result and from any error message it raises."""

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            extra = (kwargs.get("password") or "",)
            try:
                result = await fn(*args, **kwargs)
            except EvengError as e:
                clean = store.redact(str(e), extra)
                if clean != str(e):
                    raise EvengError(clean) from None
                raise
            return store.redact(result, extra)

        return wrapper

    def _cred(dev: dict, username: str = "", password: str = "") -> Credential:
        return store.resolve(
            lab_path=dev["lab_path"], node=dev["name"], template=dev["template"],
            os_family=dev.get("os_family"), username=username, password=password,
        )

    def _require_tier1(dev: dict) -> str:
        info = platforms.lookup(dev["template"])
        if not info or not info.scrapli_platform:
            raise EvengError(
                f"Template {dev['template']!r} has no driver (console tier "
                f"{dev['console_tier']}) — use console_login then console_expect, "
                "or add a scrapli platform in platforms.yaml"
            )
        return info.scrapli_platform

    def _driver_platform(dev: dict) -> str:
        info = platforms.lookup(dev["template"])
        return (info.scrapli_platform if info else None) or ""

    # ── tier 1 ──────────────────────────────────────────────────────────────────────────

    @tool()
    @scrubbed
    async def console_command(
        lab_path: str,
        node: str,
        command: str,
        username: str = "",
        password: str = "",
    ) -> dict:
        """Run one operational command on a node via its console, with proper
        prompt/paging handling (tier-1, driver-backed templates only). Logs
        in by itself with the server's stored lab login.

        Args:
            lab_path: e.g. '/MyLab.unl'.
            node: node name or numeric id.
            command: operational command, e.g. 'show version'.
            username/password: leave empty — the stored login is used. Only
                for a one-off override; never needed for normal lab work.
        """
        dev = await _find_device(client, platforms, lab_path, node)
        platform = _require_tier1(dev)
        cred = _cred(dev, username, password)
        return await driver_run(
            platform, dev["console"]["host"], dev["console"]["port"],
            commands=[command], username=cred.username, password=cred.password,
            initial_password=cred.initial_password,
        )

    @tool()
    @scrubbed
    async def console_get_config(
        lab_path: str, node: str, username: str = "", password: str = ""
    ) -> dict:
        """Fetch a node's running configuration via console (tier-1 templates;
        uses the platform's show_config command from platforms.yaml). Logs in
        by itself with the stored lab login.

        Args:
            lab_path: e.g. '/MyLab.unl'.
            node: node name or numeric id.
            username/password: leave empty — the stored login is used.
        """
        dev = await _find_device(client, platforms, lab_path, node)
        platform = _require_tier1(dev)
        info = platforms.lookup(dev["template"])
        if not info or not info.show_config:
            raise EvengError(
                f"No show_config command mapped for template {dev['template']!r}"
            )
        cred = _cred(dev, username, password)
        result = await driver_run(
            platform, dev["console"]["host"], dev["console"]["port"],
            commands=[info.show_config], username=cred.username,
            password=cred.password, initial_password=cred.initial_password,
        )
        out = result["results"][0] if result.get("results") else {}
        return {"node": dev["name"], "command": info.show_config,
                "failed": out.get("failed"), "config": out.get("output", "")}

    @tool(write=True)
    @scrubbed
    async def console_send_config(
        lab_path: str,
        node: str,
        configs: list[str],
        username: str = "",
        password: str = "",
    ) -> dict:
        """Push configuration lines to a node via console — enters config
        mode, applies lines, commits/ends per the platform's semantics
        (tier-1 templates only). Logs in by itself with the stored lab login.

        Args:
            lab_path: e.g. '/MyLab.unl'.
            node: node name or numeric id.
            configs: config lines in the device's native syntax.
            username/password: leave empty — the stored login is used.
        """
        dev = await _find_device(client, platforms, lab_path, node)
        platform = _require_tier1(dev)
        cred = _cred(dev, username, password)
        info = platforms.lookup(dev["template"])
        # Some platforms (junos) hold changes in a candidate config until an
        # explicit commit — append it unless the caller already did.
        if (info and info.config_commit
                and not any(c.strip().startswith(info.config_commit)
                            for c in configs)):
            configs = [*configs, info.config_commit]
        return await driver_run(
            platform, dev["console"]["host"], dev["console"]["port"],
            configs=configs, username=cred.username, password=cred.password,
            initial_password=cred.initial_password,
        )

    # ── any tier: stored-login sign-in ──────────────────────────────────────────────

    @tool(write=True)
    @scrubbed
    async def console_login(lab_path: str, node: str) -> dict:
        """Sign in to a node's console with the server's stored lab login, on
        ANY template (FortiGate, Aruba, Linux, Junos...). Answers login and
        password prompts, falls back once to the stored factory login if the
        normal one is rejected, and answers a first-boot "set a new password"
        prompt with the stored password. Returns where the console ended up
        — never a password. Already-logged-in consoles are left as they are.
        Use before console_expect on a node whose console is silent.

        Args:
            lab_path: e.g. '/MyLab.unl'.
            node: node name or numeric id.
        """
        dev = await _find_device(client, platforms, lab_path, node)
        cred = _cred(dev)
        async with TelnetConsole(dev["console"]["host"], dev["console"]["port"]) as con:
            screen = await con.read(duration=0.5)
            result = await login_walk(
                con, username=cred.username, password=cred.password,
                initial_password=cred.initial_password,
                platform=_driver_platform(dev), screen=screen,
            )
        return {"node": dev["name"], "credential_source": cred.source, **result}

    @tool()
    @scrubbed
    async def console_credentials(lab_path: str = "", node: str = "") -> dict:
        """Show which stored console login the server would use — usernames
        and where each came from, NEVER passwords (only has_password flags).
        With lab_path + node: the login that node resolves to. Without: an
        overview of the credential file and its entries.

        Args:
            lab_path: e.g. '/MyLab.unl' (optional).
            node: node name or numeric id (optional, needs lab_path).
        """
        if lab_path and node:
            nodes = await client.get_nodes(lab_path)
            match = next(((nid, o) for nid, o in nodes.items()
                          if o.get("name") == node or str(nid) == str(node)), None)
            if match is None:
                raise EvengError(f"Node {node!r} not found in {lab_path}")
            dev = node_to_device(lab_path, match[0], match[1], platforms)
            cred = _cred(dev)
            return {
                "node": dev["name"], "template": dev["template"],
                "os_family": dev.get("os_family"), "username": cred.username or None,
                "has_password": bool(cred.password),
                "has_initial_password": cred.initial_password is not None,
                "source": cred.source,
            }
        return store.describe()

    # ── tier 2 ──────────────────────────────────────────────────────────────────────────

    @tool(write=True)
    @scrubbed
    async def console_expect(
        lab_path: str,
        node: str,
        expect: str,
        send: str = "",
        timeout: float = 30,
        auto_login: bool = True,
    ) -> dict:
        """Generic expect: optionally send a line, then read until a regex
        matches. Works on ANY node with a telnet console — this is the escape
        hatch for templates without a driver.

        Args:
            lab_path: e.g. '/MyLab.unl'.
            node: node name or numeric id.
            expect: regex to wait for (searched over accumulated output).
            send: text to send first; '\\r' is appended unless it already ends
                with a newline. Empty = just read.
            timeout: seconds to wait for the pattern.
            auto_login: when sending and the console is sitting at a login or
                password prompt, sign in with the stored lab login first
                (default true) instead of typing `send` into the prompt.
        """
        dev = await _find_device(client, platforms, lab_path, node)
        login = None
        async with TelnetConsole(dev["console"]["host"], dev["console"]["port"]) as con:
            if send:
                # Settle first: some EVE console backends (vpcs) drop bytes
                # written during proxy attach, and discarding the replayed
                # screen also stops the pattern matching a STALE prompt.
                screen = await con.read(duration=0.5)
                if auto_login and at_login_prompt(screen):
                    cred = _cred(dev)
                    login = await login_walk(
                        con, username=cred.username, password=cred.password,
                        initial_password=cred.initial_password,
                        platform=_driver_platform(dev), screen=screen,
                    )
                    login["credential_source"] = cred.source
                if not send.endswith(("\n", "\r")):
                    send += "\r"
                await con.write(send)
            result = await con.expect(expect, timeout=timeout)
        if login is not None:
            result["logged_in_first"] = login
        return {"node": dev["name"], **result}

    # ── tier 3 ──────────────────────────────────────────────────────────────────────────

    @tool()
    @scrubbed
    async def console_read(
        lab_path: str, node: str, duration: float = 3
    ) -> dict:
        """Read whatever the console emits for N seconds (boot output, log
        spew, current prompt). Sends nothing.

        Args:
            lab_path: e.g. '/MyLab.unl'.
            node: node name or numeric id.
            duration: seconds to listen (default 3).
        """
        dev = await _find_device(client, platforms, lab_path, node)
        async with TelnetConsole(dev["console"]["host"], dev["console"]["port"]) as con:
            output = await con.read(duration=duration)
        return {"node": dev["name"], "output": output}

    @tool(write=True)
    @scrubbed
    async def console_write(lab_path: str, node: str, data: str) -> dict:
        """Write raw bytes to the console EXACTLY as given (no newline added).
        For bootloader interrupts, breaking a hung session, menu keys. To get
        past a login or password prompt use console_login instead — it types
        the stored login so you never need to.
        Returns anything the console echoes within 2s.

        Args:
            lab_path: e.g. '/MyLab.unl'.
            node: node name or numeric id.
            data: exact text to send (include your own \\r if needed).
        """
        dev = await _find_device(client, platforms, lab_path, node)
        async with TelnetConsole(dev["console"]["host"], dev["console"]["port"]) as con:
            await con.read(duration=0.5)  # settle: see console_expect
            await con.write(data)
            output = await con.read(duration=2)
        return {"node": dev["name"], "output": output}

    @tool()
    @scrubbed
    async def console_wait_for(
        lab_path: str,
        node: str,
        pattern: str = "",
        timeout: float = 0,
    ) -> dict:
        """Wait for a node's console to show signs of life (boot completion).
        Default pattern is the template's boot_pattern from platforms.yaml
        (which knows about two-stage boots — e.g. vJunos-switch shows a shim
        'login:' minutes before the inner Junos tty is usable), falling back
        to common login/shell prompts. Default timeout is the template's
        boot_seconds. Nudges the console with a newline every 15s to provoke
        a prompt (nudge disabled in read-only mode — purely passive then).

        Args:
            lab_path: e.g. '/MyLab.unl'.
            node: node name or numeric id.
            pattern: regex to wait for ('' = template boot_pattern / generic
                prompts).
            timeout: seconds (0 = use template boot_seconds).
        """
        dev = await _find_device(client, platforms, lab_path, node)
        if not pattern:
            info = platforms.lookup(dev["template"])
            pattern = ((info.boot_pattern if info else None)
                       or "(login:|Login:|>|#|\\$)")
        effective = timeout or dev["boot_seconds"]
        carry = ""
        async with TelnetConsole(dev["console"]["host"], dev["console"]["port"]) as con:
            remaining = float(effective)
            while remaining > 0:
                slice_t = min(15.0, remaining)
                t0 = time.monotonic()
                # carry the previous slice's tail so a pattern printed across
                # the slice boundary still matches
                result = await con.expect(pattern, timeout=slice_t, initial=carry)
                if result["matched"]:
                    return {"node": dev["name"], "booted": True,
                            "waited_max": effective, **result}
                if result.get("eof"):
                    return {"node": dev["name"], "booted": False, "eof": True,
                            "pattern": pattern, "output": result.get("output", ""),
                            "hint": "console closed mid-wait — node likely "
                                    "stopped/crashed or EVE-NG recycled the "
                                    "console; check eveng_list_nodes"}
                carry = result.get("output", "")[-1024:]
                remaining -= time.monotonic() - t0
                if remaining > 0 and not cfg.read_only:
                    await con.write("\r")
        return {"node": dev["name"], "booted": False, "waited": effective,
                "pattern": pattern, "output": carry,
                "hint": "increase timeout or check console_read for boot errors"}
