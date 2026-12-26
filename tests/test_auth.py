import hashlib
import json
import logging
import os
import threading
from unittest import mock

import pytest

from security_notebook_tools import _auth as auth
from security_notebook_tools._exceptions import ConfigurationError


@pytest.fixture(autouse=True)
def _clear():
    auth.clear_credential_cache()
    auth.clear_account_cache()
    yield
    auth.clear_credential_cache()
    auth.clear_account_cache()


def test_cli_credential_cached():
    with mock.patch.object(auth, "AzureCliCredential") as m:
        a = auth.get_credential()
        b = auth.get_credential()
    assert a is b
    m.assert_called_once_with()


def test_cache_per_tenant():
    with mock.patch.object(auth, "AzureCliCredential") as m:
        auth.get_credential(tenant_id="t1")
        auth.get_credential(tenant_id="t2")
        auth.get_credential(tenant_id="t1")
    assert m.call_count == 2
    m.assert_any_call(tenant_id="t1")


def test_tenant_from_env(monkeypatch):
    monkeypatch.setenv("AZURE_TENANT_ID", "env-tenant")
    with mock.patch.object(auth, "AzureCliCredential") as m:
        auth.get_credential()
        auth.get_credential(tenant_id="arg-tenant")
    m.assert_any_call(tenant_id="env-tenant")
    m.assert_any_call(tenant_id="arg-tenant")


@pytest.mark.parametrize("tenant", ["a b", "t/../x", "https://x", "t;id", "-", "a..b", "é"])
def test_invalid_tenant(tenant):
    with mock.patch.object(auth, "AzureCliCredential") as m, pytest.raises(ConfigurationError):
        auth.get_credential(tenant_id=tenant)
    m.assert_not_called()


def test_invalid_tenant_from_env(monkeypatch):
    monkeypatch.setenv("AZURE_TENANT_ID", "bad tenant")
    with pytest.raises(ConfigurationError, match="AZURE_TENANT_ID"):
        auth.get_credential()


def test_valid_tenants():
    with mock.patch.object(auth, "AzureCliCredential"):
        auth.get_credential(tenant_id="11111111-1111-1111-1111-111111111111")
        auth.get_credential(tenant_id="contoso.onmicrosoft.com")


def test_credential_creation_is_logged_with_a_masked_tenant(caplog):
    caplog.set_level("INFO", logger="security_notebook_tools")
    guid = "1a2b3c4d-5e6f-7a8b-9c0d-112233445566"
    with mock.patch.object(auth, "AzureCliCredential"):
        auth.get_credential(tenant_id=guid)
        auth.get_credential(tenant_id="contoso.onmicrosoft.com")
        auth.get_credential()
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        m.startswith("AzureCliCredential creation: done in") and "tenant=1a2b…" in m
        for m in messages
    )
    assert any("tenant=<id>" in m for m in messages)
    assert any("tenant=CLI default tenant" in m for m in messages)
    assert guid not in caplog.text
    assert "contoso" not in caplog.text


def test_credential_reuse_and_failure(caplog):
    caplog.set_level("DEBUG", logger="security_notebook_tools")
    with mock.patch.object(auth, "AzureCliCredential"):
        auth.get_credential()
        auth.get_credential()
    assert "Reusing cached AzureCliCredential" in caplog.text
    with (
        mock.patch.object(auth, "AzureCliCredential", side_effect=OSError("no az")),
        pytest.raises(OSError),
    ):
        auth.get_credential(tenant_id="other.example")
    assert any(
        r.levelname == "WARNING" and "creation: failed" in r.getMessage() for r in caplog.records
    )


def test_concurrent_callers_share_one_credential():
    start = threading.Barrier(8)
    found = []

    def worker():
        start.wait()
        found.append(auth.get_credential(tenant_id="contoso.onmicrosoft.com"))

    with mock.patch.object(auth, "AzureCliCredential") as m:
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert m.call_count == 1
    assert len({id(c) for c in found}) == 1


def test_clearing_while_other_threads_get_never_raises():
    errors = []
    stop = threading.Event()
    start = threading.Barrier(5)  # four getters and the clearing loop begin together

    def getter():
        try:
            start.wait()
            while not stop.is_set():
                auth.get_credential(tenant_id="contoso.onmicrosoft.com")
        except Exception as exc:
            errors.append(exc)

    with mock.patch.object(auth, "AzureCliCredential"):
        threads = [threading.Thread(target=getter) for _ in range(4)]
        for thread in threads:
            thread.start()
        start.wait()
        for _ in range(2000):
            auth.clear_credential_cache()
        stop.set()
        for thread in threads:
            thread.join()
    assert errors == []


def test_account_key_is_a_hash_of_the_default_accounts_identity():
    expected = hashlib.sha256(b"user\0alice@example.com\0\0tenant-1\0").hexdigest()
    assert auth.account_key() == expected
    assert "alice" not in auth.account_key()


def test_account_key_changes_with_user_type_tenant_assigned_identity_or_cloud(azure_profile):
    keys = {auth.account_key()}
    for kwargs in (
        {"user": "bob@example.com"},
        {"user_type": "servicePrincipal"},
        {"tenant": "tenant-2"},
        {"assigned": "client-id-1"},
        {"assigned": "client-id-2"},
        {"cloud": "AzureUSGovernment"},
    ):
        azure_profile(**kwargs)
        keys.add(auth.account_key())
        azure_profile()
        assert auth.account_key() in keys
    assert len(keys) == 7


def test_account_key_tells_two_managed_identities_apart(azure_profile):
    azure_profile("systemAssignedIdentity", user_type="servicePrincipal", assigned="id-a")
    first = auth.account_key()
    azure_profile("systemAssignedIdentity", user_type="servicePrincipal", assigned="id-b")
    assert auth.account_key() not in (None, first)


def test_account_key_ignores_the_case_of_the_user(azure_profile):
    azure_profile("ALICE@Example.com")
    expected = hashlib.sha256(b"user\0alice@example.com\0\0tenant-1\0").hexdigest()
    assert auth.account_key() == expected


def test_account_key_is_parsed_again_only_when_the_bytes_change(azure_profile):
    path = azure_profile()
    auth.account_key()
    with mock.patch.object(auth.json, "loads", wraps=auth.json.loads) as loads:
        for _ in range(3):
            auth.account_key()
        assert loads.call_count == 0
        azure_profile("bob@example.com")
        auth.account_key()
        assert loads.call_count == 1
        path.touch()  # a new modification time with the same bytes is no change
        auth.account_key()
        assert loads.call_count == 1


def test_account_key_sees_a_rewrite_of_the_same_size_and_modification_time(azure_profile):
    path = azure_profile("alice@example.com")
    before = auth.account_key()
    stat = path.stat()
    azure_profile("carol@example.com")  # same length, same fixed mtime (see the fixture)
    assert path.stat().st_size == stat.st_size
    assert path.stat().st_mtime_ns == stat.st_mtime_ns
    assert auth.account_key() not in (None, before)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_account_key_is_none_for_a_fifo_without_hanging(azure_profile):
    path = azure_profile()
    path.unlink()
    os.mkfifo(path)
    assert auth.account_key() is None


def test_account_key_is_none_for_a_file_over_the_size_cap(azure_profile):
    path = azure_profile()
    padding = " " * auth._MAX_PROFILE_BYTES
    path.write_text(path.read_text(encoding="utf-8-sig") + padding, encoding="utf-8-sig")
    assert auth.account_key() is None


def test_account_key_is_none_for_a_directory(azure_profile):
    path = azure_profile()
    path.unlink()
    path.mkdir()
    assert auth.account_key() is None


def test_account_key_reads_the_profile_with_a_byte_order_mark(azure_profile):
    assert azure_profile().read_bytes().startswith(b"\xef\xbb\xbf")
    assert auth.account_key() is not None


def test_account_key_follows_the_config_dir_variable(azure_profile, tmp_path, monkeypatch):
    before = auth.account_key()
    other = tmp_path / "other"
    other.mkdir()
    (other / "azureProfile.json").write_text(_profile())
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(other))
    assert auth.account_key() not in (None, before)


def test_account_key_defaults_to_the_home_azure_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("AZURE_CONFIG_DIR")
    monkeypatch.setattr(auth, "_home_dir", lambda: tmp_path / "home")
    assert auth._profile_path() == tmp_path / "home" / ".azure" / "azureProfile.json"


def test_account_key_is_none_without_a_home_directory(monkeypatch):
    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.delenv("AZURE_CONFIG_DIR")
    monkeypatch.setattr(auth, "_home_dir", no_home)
    assert auth._profile_path() is None
    assert auth.account_key() is None


def test_account_key_is_none_without_a_profile_and_logs_once(azure_profile, caplog):
    azure_profile(None)
    with caplog.at_level(logging.INFO, logger="security_notebook_tools.auth"):
        assert auth.account_key() is None
        assert auth.account_key() is None
    notices = [r for r in caplog.records if "Caching is off" in r.getMessage()]
    assert len(notices) == 1
    assert notices[0].levelno == logging.INFO
    azure_profile()
    assert auth.account_key() is not None
    azure_profile(None)
    with caplog.at_level(logging.INFO, logger="security_notebook_tools.auth"):
        auth.account_key()
    assert len([r for r in caplog.records if "Caching is off" in r.getMessage()]) == 2


def _profile(**fields):
    default = {"isDefault": True, "tenantId": "t", "user": {"name": "n", "type": "u"}} | fields
    return json.dumps({"subscriptions": [{k: v for k, v in default.items() if v is not None}]})


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        "{}",
        '{"subscriptions": []}',
        '{"subscriptions": ["x"]}',
        _profile(isDefault=False),
        _profile(user={"type": "u"}),
        _profile(user={"name": "", "type": "u"}),
        _profile(user={"name": 1, "type": "u"}),
        _profile(tenantId=None),
    ],
)
def test_account_key_is_none_for_an_unusable_profile(azure_profile, content):
    azure_profile().write_text(content)
    assert auth.account_key() is None


def test_unknown_account_notice_has_no_values_and_no_hash(azure_profile, caplog):
    azure_profile(None)
    with caplog.at_level(logging.DEBUG, logger="security_notebook_tools"):
        auth.account_key()
        azure_profile("secret-user@example.com")
        key = auth.account_key()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret-user" not in text
    assert key not in text


def test_clear_account_cache_forces_a_new_read(azure_profile):
    auth.account_key()
    auth.clear_account_cache()
    with mock.patch.object(auth.json, "loads", wraps=auth.json.loads) as loads:
        auth.account_key()
    assert loads.call_count == 1


def test_account_key_is_none_when_reading_the_profile_fails(azure_profile):
    azure_profile()
    file = mock.MagicMock()
    file.__enter__.return_value.read.side_effect = OSError("I/O error")
    fdopen = os.fdopen  # the log file is opened with it too, for appending
    with mock.patch.object(
        os, "fdopen", lambda fd, mode, **kw: file if mode == "rb" else fdopen(fd, mode, **kw)
    ):
        assert auth.account_key() is None
    file.__enter__.return_value.read.assert_called_once()
