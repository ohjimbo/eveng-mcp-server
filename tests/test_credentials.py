"""Credential store: precedence, validation, redaction — and that no error
message or introspection result ever carries a secret."""

from __future__ import annotations

import os
import time

import pytest

from eveng_mcp.credentials import REDACTED, CredentialStore, CredentialStoreError

# Obviously-fake test values; nothing here is a real login.
FILE = """
default:
  username: labadmin
  password: "test-default-pw"
os_families:
  junos:
    username: root
    password: "test-junos-pw"
  fortios:
    username: admin
    password: "test-forti-pw"
    initial_password: ""
templates:
  vSRX:
    password: "test-vsrx-pw"
nodes:
  FGT74-NORTH:
    password: "test-node-pw"
labs:
  SVSU.unl:
    FGT74-NORTH:
      password: "test-lab-node-pw"
"""


@pytest.fixture
def cred_file(tmp_path):
    p = tmp_path / "console_credentials.yaml"
    p.write_text(FILE)
    return p


def test_precedence_most_specific_wins(cred_file):
    s = CredentialStore(str(cred_file), base_username="envuser", base_password="test-env-pw")
    # default only
    c = s.resolve(node="x", template="veos", os_family="eos")
    assert (c.username, c.password, c.source) == ("labadmin", "test-default-pw", "default")
    # family overrides default
    c = s.resolve(node="r1", template="vjunosrouter", os_family="junos")
    assert (c.username, c.password) == ("root", "test-junos-pw")
    # template overrides family field-by-field (username inherited from family)
    c = s.resolve(node="fw", template="vsrx", os_family="junos")
    assert (c.username, c.password) == ("root", "test-vsrx-pw")
    assert c.source == "templates[vsrx]"
    # node beats template/family; factory fallback inherited from family
    c = s.resolve(lab_path="/Other.unl", node="FGT74-NORTH", template="fortinet",
                  os_family="fortios")
    assert (c.username, c.password, c.initial_password) == ("admin", "test-node-pw", "")
    # lab+node beats node
    c = s.resolve(lab_path="/SVSU.unl", node="FGT74-NORTH", template="fortinet",
                  os_family="fortios")
    assert c.password == "test-lab-node-pw"
    assert c.source == "labs[/SVSU.unl][FGT74-NORTH]"


def test_env_default_used_without_file(tmp_path):
    s = CredentialStore(str(tmp_path / "missing.yaml"), base_username="u",
                        base_password="test-env-pw")
    c = s.resolve(node="n", template="t", os_family="junos")
    assert (c.username, c.password, c.source) == ("u", "test-env-pw",
                                                  "CONSOLE_USER/CONSOLE_PASS")


def test_inline_env_layer_under_file(cred_file):
    inline = 'os_families: {eos: {username: arista, password: "test-inline-pw"}}\n' \
             'default: {username: inline-default}'
    s = CredentialStore(str(cred_file), inline=inline)
    assert s.resolve(os_family="eos").username == "arista"
    # the file's default beats the inline default
    assert s.resolve(os_family="ios").username == "labadmin"


def test_call_arguments_win_and_disable_fallback(cred_file):
    s = CredentialStore(str(cred_file))
    c = s.resolve(node="FGT74-NORTH", os_family="fortios", password="test-call-pw")
    assert c.password == "test-call-pw"
    assert c.initial_password is None
    assert c.source == "tool argument"


def test_file_reloads_on_change(cred_file):
    s = CredentialStore(str(cred_file))
    assert s.resolve(os_family="eos").username == "labadmin"
    cred_file.write_text('default: {username: changed, password: "test-new-pw"}\n')
    later = time.time() + 5
    os.utime(cred_file, (later, later))
    assert s.resolve(os_family="eos").username == "changed"


def test_unquoted_non_string_rejected_without_value(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("default:\n  username: root\n  password: 012345\n")
    s = CredentialStore(str(p))
    with pytest.raises(CredentialStoreError) as e:
        s.resolve()
    assert "quoted string" in str(e.value)
    assert "012345" not in str(e.value) and "5349" not in str(e.value)


def test_yaml_error_never_quotes_the_line(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text('default:\n  password: "test-broken-pw\n  username: [x\n')
    s = CredentialStore(str(p))
    with pytest.raises(CredentialStoreError) as e:
        s.resolve()
    assert "test-broken-pw" not in str(e.value)
    assert "line" in str(e.value)


def test_unknown_field_rejected(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text('default: {user: root, password: "test-pw-x"}\n')
    with pytest.raises(CredentialStoreError, match="unknown field 'user'"):
        CredentialStore(str(p)).resolve()


def test_redact_scrubs_every_secret_everywhere(cred_file):
    s = CredentialStore(str(cred_file), base_password="test-env-pw")
    payload = {
        "output": "echo test-junos-pw and test-lab-node-pw",
        "results": [{"output": "x test-default-pw y"}, ("test-env-pw",)],
        "n": 3,
    }
    clean = s.redact(payload, extra=("test-call-pw",))
    flat = repr(clean)
    for secret in ("test-junos-pw", "test-lab-node-pw", "test-default-pw", "test-env-pw"):
        assert secret not in flat
    assert REDACTED in clean["output"]
    assert clean["n"] == 3
    assert s.redact("say test-call-pw", extra=("test-call-pw",)) == f"say {REDACTED}"


def test_redact_survives_a_broken_file(cred_file):
    s = CredentialStore(str(cred_file))
    s.secrets()  # remember the good set
    cred_file.write_text("default: [unterminated\n")
    later = time.time() + 5
    os.utime(cred_file, (later, later))
    assert "test-junos-pw" not in s.redact("leak test-junos-pw?")


def test_describe_and_repr_never_show_passwords(cred_file):
    s = CredentialStore(str(cred_file), base_username="u", base_password="test-env-pw")
    text = repr(s.describe()) + repr(s.resolve(os_family="junos"))
    for secret in ("test-default-pw", "test-junos-pw", "test-forti-pw", "test-vsrx-pw",
                   "test-node-pw", "test-lab-node-pw", "test-env-pw"):
        assert secret not in text
    d = s.describe()
    assert d["entries_from_file"]["os_families"]["fortios"] == {
        "username": "admin", "has_password": True, "has_initial_password": True}
