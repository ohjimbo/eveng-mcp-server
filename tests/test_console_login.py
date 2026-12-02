"""The login walk and console_login against scripted fake devices on a real
local TCP socket — FortiGate first boot (blank factory password + forced
change), a configured FortiGate, Junos root shell → cli, Aruba "User:", and
a rejected login that must stop without retrying."""

from __future__ import annotations

import asyncio

import pytest
from fastmcp import FastMCP

from eveng_mcp.console import ConsoleAuthError, TelnetConsole, at_login_prompt, login_walk
from eveng_mcp.credentials import CredentialStore
from tests.conftest import make_config


class FakeDevice:
    """Line-oriented fake console. ``password`` is what the device accepts;
    ``force_change`` makes it demand a new password after a successful login
    (FortiOS first boot). Records every line it receives."""

    def __init__(self, *, login_prompt="FGT login: ", user="admin", password="",
                 force_change=False, prompt="FGT # ", shell=None, replay=True,
                 echo_password=False):
        self.login_prompt = login_prompt
        self.user = user
        self.password = password
        self.force_change = force_change
        self.prompt = prompt
        self.shell = shell  # (shell_prompt, "cli") → prompt
        self.replay = replay
        self.echo_password = echo_password
        self.received: list[str] = []
        self.new_password: str | None = None
        self.failures = 0
        self.server = None
        self.port = 0

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    async def _line(self, reader) -> str:
        buf = b""
        while not buf.endswith(b"\r"):
            ch = await reader.read(1)
            if not ch:
                raise ConnectionResetError
            buf += ch
        line = buf[:-1].decode()
        self.received.append(line)
        return line

    async def _handle(self, reader, writer):
        def say(text):
            writer.write(text.encode())

        try:
            if self.replay:
                say(self.login_prompt)
            while True:
                line = await self._line(reader)
                if line == "":
                    say("\r\n" + self.login_prompt)
                    continue
                if line != self.user:
                    say("\r\n" + self.login_prompt)
                    continue
                say("\r\nPassword: ")
                pw = await self._line(reader)
                if self.echo_password:
                    say(pw)
                if pw != self.password:
                    self.failures += 1
                    say("\r\nLogin incorrect\r\n" + self.login_prompt)
                    continue
                if self.force_change:
                    say("\r\nYou are forced to change your password. "
                        "Please input a new password.\r\nNew Password: ")
                    new = await self._line(reader)
                    say("\r\nConfirm Password: ")
                    confirm = await self._line(reader)
                    assert new == confirm
                    self.new_password = new
                if self.shell:
                    say("\r\n" + self.shell[0])
                    cmd = await self._line(reader)
                    assert cmd == self.shell[1]
                say("\r\n" + self.prompt)
                while True:
                    await self._line(reader)
                    say("\r\n" + self.prompt)
        except (ConnectionResetError, AssertionError):
            pass
        finally:
            writer.close()


async def _walk(dev: FakeDevice, **cred):
    async with TelnetConsole("127.0.0.1", dev.port) as con:
        screen = await con.read(duration=0.3)
        return await login_walk(con, screen=screen, **cred)


async def test_fortigate_first_boot_sets_stored_password():
    async with FakeDevice(password="", force_change=True) as dev:
        r = await _walk(dev, username="admin", password="test-new-forti-pw",
                        initial_password="")
    assert r["logged_in"] and r["password_changed"] and r["used_initial_password"]
    assert dev.new_password == "test-new-forti-pw"
    assert dev.failures == 1  # stored password first, factory blank second
    assert "test-new-forti-pw" not in repr(r)


async def test_configured_fortigate_logs_straight_in():
    async with FakeDevice(password="test-forti-pw") as dev:
        r = await _walk(dev, username="admin", password="test-forti-pw",
                        initial_password="")
    assert r == {"logged_in": True, "prompt": r["prompt"], "password_changed": False,
                 "used_initial_password": False}
    assert r["prompt"].endswith("FGT # ")
    assert dev.failures == 0


async def test_rejected_login_stops_after_one_fallback():
    async with FakeDevice(password="something-else") as dev:
        with pytest.raises(ConsoleAuthError) as e:
            await _walk(dev, username="admin", password="test-wrong-pw",
                        initial_password="")
    assert dev.failures == 2
    assert "test-wrong-pw" not in str(e.value)


async def test_rejected_without_fallback_stops_after_one_try():
    async with FakeDevice(password="something-else") as dev:
        with pytest.raises(ConsoleAuthError):
            await _walk(dev, username="admin", password="test-wrong-pw")
    assert dev.failures == 1


async def test_junos_root_shell_steps_into_cli():
    async with FakeDevice(login_prompt="login: ", user="root", password="test-junos-pw",
                          shell=("root@:~ # ", "cli"), prompt="root> ") as dev:
        r = await _walk(dev, username="root", password="test-junos-pw",
                        platform="juniper_junos")
    assert r["prompt"].endswith("root> ")
    assert "cli" in dev.received


async def test_aruba_user_prompt_and_silent_console_nudge():
    async with FakeDevice(login_prompt="User: ", user="admin", password="test-aruba-pw",
                          prompt="(gw) #", replay=False) as dev:
        dev.prompt = "(gw) # "
        r = await _walk(dev, username="admin", password="test-aruba-pw")
    assert r["prompt"].endswith("(gw) # ")
    assert dev.received[0] == ""  # nudged because the screen was silent


async def test_echoed_password_is_scrubbed():
    async with FakeDevice(password="", force_change=False, echo_password=True) as dev:
        with pytest.raises(ConsoleAuthError) as e:
            await _walk(dev, username="admin", password="test-echo-pw")
    assert "test-echo-pw" not in str(e.value)


def test_at_login_prompt():
    assert at_login_prompt("FGT74-NORTH login: ")
    assert at_login_prompt("\r\nUser: ")
    assert at_login_prompt("Password:")
    assert not at_login_prompt("Last login: Tue Dec  1\r\nroot@r1> ")
    assert not at_login_prompt("FGT # ")


# ── tool level: console_login / console_expect / console_credentials ───────


class _StubClient:
    def __init__(self, port: int):
        self.port = port

    async def get_nodes(self, lab_path):
        return {"9": {"name": "FGT74-NORTH", "template": "fortinet", "status": 2,
                      "url": f"telnet://127.0.0.1:{self.port}", "console": "telnet"}}


def _server(tmp_path, port):
    from eveng_mcp.inventory import PlatformMap
    from eveng_mcp.tools import console_tools

    creds = tmp_path / "creds.yaml"
    creds.write_text('os_families:\n  fortios:\n    username: admin\n'
                     '    password: "test-tool-pw"\n    initial_password: ""\n')
    CredentialStore._instances.clear()
    cfg = make_config(CONSOLE_CREDENTIALS_FILE=str(creds))
    mcp = FastMCP("t")
    console_tools.register(mcp, cfg, _StubClient(port), PlatformMap())
    return mcp


async def _call(mcp, name, args):
    res = await mcp.call_tool(name, args)
    return res.structured_content


async def test_console_login_tool_first_boot(tmp_path):
    async with FakeDevice(password="", force_change=True) as dev:
        mcp = _server(tmp_path, dev.port)
        out = await _call(mcp, "console_login", {"lab_path": "/SVSU.unl",
                                                 "node": "FGT74-NORTH"})
    assert out["logged_in"] and out["password_changed"]
    assert out["credential_source"] == "os_families[fortios]"
    assert dev.new_password == "test-tool-pw"
    assert "test-tool-pw" not in repr(out)


async def test_console_expect_logs_in_before_sending(tmp_path):
    async with FakeDevice(password="test-tool-pw", echo_password=True) as dev:
        mcp = _server(tmp_path, dev.port)
        out = await _call(mcp, "console_expect", {
            "lab_path": "/SVSU.unl", "node": "FGT74-NORTH",
            "send": "get system status", "expect": "# $"})
    assert out["matched"]
    assert out["logged_in_first"]["logged_in"]
    assert dev.received[-1] == "get system status"
    assert dev.received[0] == "admin"  # not "get system status" typed as a username
    assert "test-tool-pw" not in repr(out)


async def test_console_credentials_tool_never_returns_password(tmp_path):
    mcp = _server(tmp_path, 1)
    out = await _call(mcp, "console_credentials", {"lab_path": "/SVSU.unl",
                                                   "node": "FGT74-NORTH"})
    assert out["username"] == "admin" and out["has_password"]
    assert out["source"] == "os_families[fortios]"
    overview = await _call(mcp, "console_credentials", {})
    assert "test-tool-pw" not in repr(out) + repr(overview)
