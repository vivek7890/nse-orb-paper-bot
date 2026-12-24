"""Tenants: one bot per tenant, each with its own config and data directory.

    config/<tenant_id>.env    credentials and per-tenant keys (chmod 600; git-ignored)
    config/<tenant_id>.json   optional strategy / risk settings (same format as --config)
    data/<tenant_id>/         journal_dir: <date>/{bot.log,journal.jsonl,state.json}, cache/, KILL
    config/_admin.env         dashboard admin login (ADMIN_USERNAME, ADMIN_PASSWORD_HASH)

Per-tenant keys in the env file, besides the broker credentials (ANGEL_*,
FIVEPAISA_*), BROKER, PAPER_TRADE and TELEGRAM_*:

    WATCHLIST=RELIANCE,SBIN       optional; default watchlist otherwise
    MAX_TRADES=3                  optional
    DASHBOARD_USERNAME=alice      optional; defaults to the tenant id
    DASHBOARD_PASSWORD_HASH=...   python -m trading_bot.dashboard.auth hash

Isolation: a tenant run reads **only** its own env file, never the shell
environment, so one tenant can never trade with another's (or the
operator's) credentials by accident. Tenant ids are restricted to
``[a-z0-9][a-z0-9_-]{0,31}`` so they are safe as file and directory names.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG_DIR = "config"
DEFAULT_DATA_DIR = "data"
ADMIN_ENV = "_admin.env"
TENANT_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


class TenantError(ValueError):
    pass


def validate_tenant_id(tenant_id: object) -> str:
    if not isinstance(tenant_id, str) or not TENANT_ID_RE.fullmatch(tenant_id):
        raise TenantError(f"invalid tenant id {tenant_id!r}: use 1-32 of a-z 0-9 _ - (starting with a letter or digit)")
    return tenant_id


@dataclass(frozen=True)
class Tenant:
    tenant_id: str
    config_dir: Path
    data_root: Path

    @classmethod
    def at(cls, tenant_id: str, config_dir: str | Path = DEFAULT_CONFIG_DIR,
           data_dir: str | Path = DEFAULT_DATA_DIR) -> "Tenant":
        return cls(validate_tenant_id(tenant_id), Path(config_dir), Path(data_dir))

    @property
    def env_path(self) -> Path:
        return self.config_dir / f"{self.tenant_id}.env"

    @property
    def json_path(self) -> Path:
        return self.config_dir / f"{self.tenant_id}.json"

    @property
    def data_dir(self) -> Path:
        return self.data_root / self.tenant_id

    @property
    def kill_file(self) -> Path:
        return self.data_dir / "KILL"


def list_tenants(config_dir: str | Path = DEFAULT_CONFIG_DIR) -> list[str]:
    """Tenant ids with a config/<id>.env file, sorted. Files with invalid names are ignored."""
    d = Path(config_dir)
    if not d.is_dir():
        return []
    return sorted(p.stem for p in d.glob("*.env") if TENANT_ID_RE.fullmatch(p.stem))


__all__ = ["Tenant", "TenantError", "validate_tenant_id", "list_tenants", "DEFAULT_CONFIG_DIR", "DEFAULT_DATA_DIR",
           "ADMIN_ENV", "TENANT_ID_RE"]
