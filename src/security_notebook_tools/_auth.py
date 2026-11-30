"""Azure CLI credential helper with per-tenant caching, and the signed-in account's cache key.

``AzureCliCredential`` is the only supported authentication method; it needs ``az login``.

It runs ``az account get-access-token`` without ``--subscription``, so the CLI answers for the
default subscription's account. :func:`account_key` identifies that account from the CLI's
``azureProfile.json``, which ``az login``, ``az logout`` and ``az account set`` rewrite, so the
result caches can tell accounts apart.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import threading
from pathlib import Path

from azure.identity import AzureCliCredential

from ._config import resolve_tenant_id
from ._log import SafeText, dependency_call, mask_id

logger = logging.getLogger("security_notebook_tools.auth")

_cache: dict[str | None, AzureCliCredential] = {}
_lock = threading.Lock()

_PROFILE_NAME = "azureProfile.json"
_MAX_PROFILE_BYTES = 1024**2  # a larger file is not a real profile: the account is unknown
_account: tuple[bytes, str | None] | None = None  # hash of the profile bytes, and its account key
_account_lock = threading.Lock()
_unknown_logged = False  # the "account unknown" notice is logged once per unknown spell


def get_credential(tenant_id: str | None = None) -> AzureCliCredential:
    """Return a cached ``AzureCliCredential`` (run ``az login`` first).

    ``tenant_id`` defaults to ``$AZURE_TENANT_ID``; if neither is set, the CLI's current tenant
    is used. One credential is cached per tenant. Use :func:`clear_credential_cache` to force
    a new one.

    Args:
        tenant_id: Tenant to authenticate against. Defaults to ``$AZURE_TENANT_ID``.

    Returns:
        The cached credential for the tenant.

    Raises:
        ConfigurationError: The tenant is not a GUID or domain name.
    """
    tenant_id = resolve_tenant_id(tenant_id)
    tenant_desc = mask_id(tenant_id) if tenant_id else SafeText("CLI default tenant")
    with _lock:
        credential = _cache.get(tenant_id)
        if credential is None:
            tenant_kw = {"tenant_id": tenant_id} if tenant_id else {}
            with dependency_call(logger, "AzureCliCredential creation", tenant=tenant_desc):
                credential = _cache[tenant_id] = AzureCliCredential(**tenant_kw)
            return credential
    logger.debug("Reusing cached AzureCliCredential (%s)", tenant_desc)
    return credential


def clear_credential_cache() -> None:
    """Forget all cached credentials."""
    with _lock:
        logger.debug("Clearing %d cached credential(s)", len(_cache))
        _cache.clear()


def _profile_path() -> Path:
    """The Azure CLI profile: in ``$AZURE_CONFIG_DIR``, else ``~/.azure`` (as the CLI does)."""
    return Path(os.environ.get("AZURE_CONFIG_DIR") or Path.home() / ".azure") / _PROFILE_NAME


def _read_profile(path: Path) -> bytes | None:
    """Return the profile's bytes, or None if it is missing, not a regular file or too large.

    The file is opened without blocking, so a FIFO cannot hang the call, and at most
    :data:`_MAX_PROFILE_BYTES` are read, so a device such as ``/dev/zero`` cannot fill memory.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as file:
            data = file.read(_MAX_PROFILE_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return data if len(data) <= _MAX_PROFILE_BYTES else None


def _parse_account(data: bytes) -> str | None:
    """The key of the default subscription's account in the profile, or None if there is none.

    The key hashes the user's type, name and assigned identity (a managed identity's name is a
    fixed literal, so the assigned identity tells two apart), and the tenant and cloud of the
    subscription.
    """
    try:
        profile = json.loads(data.decode("utf-8-sig"))
        default = next(sub for sub in profile["subscriptions"] if sub.get("isDefault") is True)
        user = default["user"]
        parts = (
            user["type"],
            user["name"],
            user.get("assignedIdentityInfo") or "",
            default["tenantId"],
            default.get("environmentName") or "",
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        StopIteration,
        AttributeError,
        RecursionError,
    ):
        logger.debug("The Azure CLI profile has no readable default account", exc_info=True)
        return None
    kind, name, _, tenant, _ = parts
    if not all(isinstance(part, str) for part in parts) or "" in (kind, name, tenant):
        return None
    return hashlib.sha256("\0".join(parts).lower().encode()).hexdigest()


def account_key() -> str | None:
    """Return a hash of the account the Azure CLI gets tokens for, or None if it is unknown.

    The account is the default subscription's user (type, name, assigned identity), tenant and
    cloud in the CLI's ``azureProfile.json``, so it changes as soon as ``az login``,
    ``az logout`` or ``az account set`` rewrites that file. The file is read on every call (at
    most 1 MiB, regular files only) and parsed again only when its bytes change. Cache keys hold
    this hash; it is never logged. None (no usable file, or one without a default account) means
    callers must not read or write a cache; that is logged once at INFO, without values.
    """
    global _account, _unknown_logged
    data = _read_profile(_profile_path())
    digest = hashlib.sha256(data).digest() if data is not None else None
    with _account_lock:
        known = _account
    if digest is not None and known is not None and known[0] == digest:
        key = known[1]
    else:
        key = _parse_account(data) if data is not None else None
        with _account_lock:
            _account = (digest, key) if digest is not None else None
    with _account_lock:
        if key is not None:
            _unknown_logged = False
        elif not _unknown_logged:
            _unknown_logged = True
            logger.info("Caching is off: the signed-in Azure account could not be determined")
    return key


def clear_account_cache() -> None:
    """Forget the parsed Azure CLI profile, so the next call reads it again."""
    global _account, _unknown_logged
    with _account_lock:
        _account = None
        _unknown_logged = False
