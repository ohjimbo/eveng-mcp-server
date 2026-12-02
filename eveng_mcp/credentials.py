"""Console credential store — lab logins the server uses on its own.

The point: an MCP client (an AI assistant, usually) should be able to drive a
lab end to end without ever seeing, typing or relaying a device password. The
server keeps the logins, resolves the right one per node, types it into the
console itself, and scrubs every stored secret from what its tools return.

Where logins come from (lowest → highest precedence, merged field by field):

  1. CONSOLE_USER / CONSOLE_PASS env          (legacy single default)
  2. CONSOLE_CREDENTIALS_YAML env             (inline YAML, same schema)
  3. CONSOLE_CREDENTIALS_FILE                 (default /run/secrets/console_credentials.yaml)

and inside the YAML, most specific wins:

  default → os_families[<family>] → templates[<template>] → nodes[<name>]
          → labs[<lab path>][<name>]

Each entry may set ``username``, ``password`` and ``initial_password``. The
last is the factory login (FortiGate: empty; vSRX: none) tried once if
``password`` is rejected; when the device then demands a new password, the
server sets it to ``password``.

The file is re-read when its mtime changes, so editing it needs no restart.
Parse errors name the file and line, never a value.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import yaml

from eveng_mcp.client import EvengError

DEFAULT_PATH = "/run/secrets/console_credentials.yaml"
REDACTED = "********"
_FIELDS = ("username", "password", "initial_password")
_SECRET_FIELDS = ("password", "initial_password")
_MAPPED_SECTIONS = ("os_families", "templates", "nodes")
_ALL_SECTIONS = ("default", *_MAPPED_SECTIONS, "labs")


class CredentialStoreError(EvengError):
    """The credential file/env is unreadable or malformed. Messages never
    contain a secret value."""


@dataclass(frozen=True)
class Credential:
    username: str = ""
    password: str = field(default="", repr=False)
    initial_password: str | None = field(default=None, repr=False)
    source: str = "none"  # which entry decided — safe to show


def _lab_key(lab_path: str) -> str:
    return lab_path if lab_path.startswith("/") else "/" + lab_path


def _validate_entry(entry: Any, where: str) -> dict:
    if entry is None:
        return {}
    if not isinstance(entry, dict):
        raise CredentialStoreError(f"{where}: expected a mapping of username/password")
    out: dict = {}
    for key, value in entry.items():
        if key not in _FIELDS:
            raise CredentialStoreError(
                f"{where}: unknown field {key!r} (allowed: {', '.join(_FIELDS)})"
            )
        if value is None:
            # explicit null: 'initial_password: ~' means "no factory fallback"
            out[key] = None if key == "initial_password" else ""
            continue
        if not isinstance(value, str):
            # Unquoted YAML turns `no` into False and `0123` into 83 — refuse
            # rather than type a mangled password into a device.
            raise CredentialStoreError(
                f"{where}.{key}: must be a quoted string (YAML read it as "
                f"{type(value).__name__})"
            )
        out[key] = value
    return out


def _parse(raw: Any, origin: str) -> dict:
    """Validate the YAML document into {section: ...} with clean entries."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise CredentialStoreError(f"{origin}: top level must be a mapping")
    unknown = set(raw) - set(_ALL_SECTIONS)
    if unknown:
        raise CredentialStoreError(
            f"{origin}: unknown section(s) {sorted(unknown)} "
            f"(allowed: {', '.join(_ALL_SECTIONS)})"
        )
    data: dict = {"default": _validate_entry(raw.get("default"), f"{origin}: default")}
    for section in _MAPPED_SECTIONS:
        block = raw.get(section) or {}
        if not isinstance(block, dict):
            raise CredentialStoreError(f"{origin}: {section} must be a mapping")
        entries = {
            str(name): _validate_entry(e, f"{origin}: {section}[{name}]")
            for name, e in block.items()
        }
        if section == "templates":  # EVE template names: case-insensitive
            entries = {k.lower(): v for k, v in entries.items()}
        data[section] = entries
    labs = raw.get("labs") or {}
    if not isinstance(labs, dict):
        raise CredentialStoreError(f"{origin}: labs must be a mapping")
    data["labs"] = {}
    for lab, nodes in labs.items():
        if not isinstance(nodes, dict):
            raise CredentialStoreError(f"{origin}: labs[{lab}] must map node names to logins")
        data["labs"][_lab_key(str(lab))] = {
            str(n): _validate_entry(e, f"{origin}: labs[{lab}][{n}]") for n, e in nodes.items()
        }
    return data


def _load_yaml(text: str, origin: str) -> dict:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        # yaml's own message quotes the offending line — which may hold a
        # password. Report the position only.
        mark = getattr(e, "problem_mark", None)
        where = f" near line {mark.line + 1}" if mark is not None else ""
        raise CredentialStoreError(f"{origin}: not valid YAML{where}") from None
    return _parse(raw, origin)


def _overlay(merged: dict, entry: dict) -> bool:
    changed = False
    for key, value in entry.items():
        merged[key] = value
        changed = True
    return changed


class CredentialStore:
    """Resolves console logins per node. Construct via ``for_config`` so all
    tools share one instance (and one mtime cache) per configuration."""

    _instances: dict[tuple, CredentialStore] = {}

    def __init__(
        self,
        path: str | None = DEFAULT_PATH,
        inline: str = "",
        base_username: str = "",
        base_password: str = "",
    ):
        self.path = path or None
        self.inline = inline
        self.base = {"username": base_username, "password": base_password}
        self._file_mtime: float | None = None
        self._file_data: dict = {}
        self._inline_data: dict | None = None
        self._last_good_secrets: list[str] = []

    @classmethod
    def for_config(cls, cfg) -> CredentialStore:
        path = cfg.env("CONSOLE_CREDENTIALS_FILE") or DEFAULT_PATH
        inline = cfg.env("CONSOLE_CREDENTIALS_YAML")
        key = (path, inline, cfg.console_user, cfg.console_pass)
        if key not in cls._instances:
            cls._instances[key] = cls(path, inline, cfg.console_user, cfg.console_pass)
        return cls._instances[key]

    # ── loading ─────────────────────────────────────────────────────────────────────────

    def _file_layer(self) -> dict:
        if not self.path:
            return {}
        try:
            mtime = os.stat(self.path).st_mtime
        except FileNotFoundError:
            self._file_mtime, self._file_data = None, {}
            return {}
        except OSError as e:
            raise CredentialStoreError(
                f"{self.path}: cannot read ({type(e).__name__})"
            ) from None
        if mtime != self._file_mtime:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    text = fh.read()
            except OSError as e:
                raise CredentialStoreError(
                    f"{self.path}: cannot read ({type(e).__name__})"
                ) from None
            self._file_data = _load_yaml(text, self.path)
            self._file_mtime = mtime
        return self._file_data

    def _inline_layer(self) -> dict:
        if not self.inline:
            return {}
        if self._inline_data is None:
            self._inline_data = _load_yaml(self.inline, "CONSOLE_CREDENTIALS_YAML")
        return self._inline_data

    def _layers(self) -> list[tuple[str, dict]]:
        layers = []
        inline = self._inline_layer()
        if inline:
            layers.append(("env", inline))
        file_data = self._file_layer()
        if file_data:
            layers.append(("file", file_data))
        return layers

    # ── resolution ──────────────────────────────────────────────────────────────────────

    def resolve(
        self,
        *,
        lab_path: str = "",
        node: str = "",
        template: str = "",
        os_family: str | None = "",
        username: str = "",
        password: str = "",
    ) -> Credential:
        """The login for one node. Explicit username/password (a tool
        argument) win over everything; a caller-supplied password disables
        the factory fallback."""
        merged: dict = {"username": "", "password": "", "initial_password": None}
        source = "none"
        if _overlay(merged, {k: v for k, v in self.base.items() if v}):
            source = "CONSOLE_USER/CONSOLE_PASS"

        lookups = [
            ("default", lambda d: d.get("default", {})),
            (f"os_families[{os_family}]",
             lambda d: d.get("os_families", {}).get(os_family or "", {})),
            (f"templates[{template}]",
             lambda d: d.get("templates", {}).get((template or "").lower(), {})),
            (f"nodes[{node}]", lambda d: d.get("nodes", {}).get(node, {})),
            (f"labs[{_lab_key(lab_path) if lab_path else ''}][{node}]",
             lambda d: d.get("labs", {}).get(_lab_key(lab_path), {}).get(node, {})
             if lab_path else {}),
        ]
        layers = self._layers()
        for label, pick in lookups:
            for _origin, data in layers:  # env first, then file (file wins)
                if _overlay(merged, pick(data)):
                    source = label

        if username:
            merged["username"] = username
            source = "tool argument"
        if password:
            merged["password"] = password
            merged["initial_password"] = None
            source = "tool argument"
        return Credential(
            username=merged["username"] or "",
            password=merged["password"] or "",
            initial_password=merged["initial_password"],
            source=source,
        )

    # ── redaction ───────────────────────────────────────────────────────────────────────

    def secrets(self) -> list[str]:
        """Every stored secret, longest first (so a password containing
        another is scrubbed whole). Falls back to the last good set if the
        file is currently broken — redaction must never fail open."""
        found: set[str] = set()
        if self.base["password"]:
            found.add(self.base["password"])
        try:
            for _origin, data in self._layers():
                entries = [data.get("default", {})]
                for section in _MAPPED_SECTIONS:
                    entries.extend(data.get(section, {}).values())
                for nodes in data.get("labs", {}).values():
                    entries.extend(nodes.values())
                for entry in entries:
                    for f in _SECRET_FIELDS:
                        if entry.get(f):
                            found.add(entry[f])
        except CredentialStoreError:
            found.update(self._last_good_secrets)
        result = sorted(found, key=len, reverse=True)
        self._last_good_secrets = result
        return result

    def redact(self, obj: Any, extra: tuple[str, ...] = ()) -> Any:
        """Replace every stored secret (plus ``extra``) in strings anywhere in
        ``obj`` (dicts, lists, tuples) with ********."""
        secrets = sorted({*self.secrets(), *(s for s in extra if s)}, key=len, reverse=True)
        if not secrets:
            return obj
        return _scrub(obj, secrets)

    # ── introspection (never returns a secret) ────────────────────────────────────────────────

    def describe(self) -> dict:
        def show(entry: dict) -> dict:
            return {
                "username": entry.get("username"),
                "has_password": bool(entry.get("password")),
                "has_initial_password": entry.get("initial_password") is not None,
            }

        file_state = "not configured"
        if self.path:
            file_state = "present" if os.path.exists(self.path) else "missing"
        out: dict = {
            "file": {"path": self.path, "state": file_state},
            "inline_env": bool(self.inline),
            "env_default": {"username": self.base["username"] or None,
                            "has_password": bool(self.base["password"])},
        }
        for origin, data in self._layers():
            out[f"entries_from_{origin}"] = {
                "default": show(data.get("default", {})),
                **{s: {k: show(v) for k, v in data.get(s, {}).items()}
                   for s in _MAPPED_SECTIONS},
                "labs": {lab: {n: show(e) for n, e in nodes.items()}
                         for lab, nodes in data.get("labs", {}).items()},
            }
        return out


def _scrub(obj: Any, secrets: list[str]) -> Any:
    if isinstance(obj, str):
        for s in secrets:
            if s in obj:
                obj = obj.replace(s, REDACTED)
        return obj
    if isinstance(obj, dict):
        return {k: _scrub(v, secrets) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v, secrets) for v in obj]
    if isinstance(obj, tuple):
        return tuple(_scrub(v, secrets) for v in obj)
    return obj
