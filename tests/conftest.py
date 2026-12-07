import json
import logging
import os
import sys
import types

import pytest

from security_notebook_tools import _config as config
from security_notebook_tools import _log, _query


@pytest.fixture(autouse=True)
def _log_file(tmp_path, monkeypatch):
    """Send the package's log file to a temp dir so tests never write into the repo."""
    path = tmp_path / "logs" / _log.LOG_FILE_NAME
    path.parent.mkdir()
    monkeypatch.setattr(_log, "log_file_path", lambda: path)
    yield path
    _log.close_log_file()


@pytest.fixture(autouse=True)
def azure_profile(tmp_path, monkeypatch):
    """Point ``$AZURE_CONFIG_DIR`` at a fake Azure CLI profile and return a function to rewrite it.

    ``azure_profile(user="bob@example.com")`` signs in as another account; ``user=None`` deletes
    the profile (the account becomes unknown). The default account is ``alice@example.com``.
    Every write sets the same modification time, so only the content tells accounts apart.
    """
    config_dir = tmp_path / "azure"
    config_dir.mkdir()
    path = config_dir / "azureProfile.json"
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(config_dir))

    def write(
        user="alice@example.com", *, user_type="user", tenant="tenant-1", assigned=None, cloud=None
    ):
        if user is None:
            path.unlink(missing_ok=True)
            return path
        subscription = {"id": "s1", "isDefault": True, "tenantId": tenant}
        subscription["user"] = {"name": user, "type": user_type}
        if assigned is not None:
            subscription["user"]["assignedIdentityInfo"] = assigned
        if cloud is not None:
            subscription["environmentName"] = cloud
        other = {"id": "s2", "isDefault": False, "tenantId": "other", "user": {"name": "x"}}
        path.write_text(json.dumps({"subscriptions": [other, subscription]}), encoding="utf-8-sig")
        os.utime(path, ns=(10**9, 10**9))  # one fixed time: a rewrite must be seen by its bytes
        return path

    write()
    return write


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, _log_file, azure_profile):
    """Keep the developer's real env vars and cached clients out of tests."""
    for var in (
        config.TENANT_ID_VAR,
        config.WORKSPACE_ID_VAR,
        config.SUBSCRIPTION_ID_VAR,
        config.RESOURCE_GROUP_VAR,
        config.WORKSPACE_NAME_VAR,
        config.CLUSTER_URI_VAR,
        config.DATABASE_VAR,
        _log._NOTEBOOK_ENV,
    ):
        monkeypatch.delenv(var, raising=False)
    _query.clear_cache()
    _log.close_log_file()
    _log_file.unlink(missing_ok=True)  # clear_cache logs; tests start with no log file
    yield
    _query.clear_cache()


@pytest.fixture(autouse=True)
def _propagate_package_logs():
    """Let ``caplog`` (a root-logger handler) see package records, as the package itself does not.

    A test of the real default sets ``propagate = False`` itself (or uses a subprocess).
    """
    pkg = logging.getLogger("security_notebook_tools")
    before = pkg.propagate
    pkg.propagate = True
    yield
    pkg.propagate = before


@pytest.fixture
def displayed(monkeypatch):
    """Fake a running IPython kernel and return the list of objects passed to ``display``."""
    shown = []
    ipython = types.ModuleType("IPython")
    ipython.get_ipython = lambda: object()
    ipython_display = types.ModuleType("IPython.display")
    ipython_display.display = shown.append
    ipython_display.shown = shown
    ipython.display = ipython_display
    monkeypatch.setitem(sys.modules, "IPython", ipython)
    monkeypatch.setitem(sys.modules, "IPython.display", ipython_display)
    return shown
