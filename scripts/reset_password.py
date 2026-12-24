#!/usr/bin/env python3
"""Reset a dashboard tenant's password (admin tool).

Usage: python scripts/reset_password.py <tenant_id>
Replaces only DASHBOARD_PASSWORD_HASH in config/<tenant>.env; trades and data are untouched.
Restart the dashboard afterwards so it reloads the tenant file."""
import getpass
import sys
from pathlib import Path

from trading_bot.dashboard.auth import hash_password
from trading_bot.tenants import validate_tenant_id


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    tenant = validate_tenant_id(sys.argv[1])
    path = Path("config") / f"{tenant}.env"
    if not path.exists():
        print(f"no such tenant: {tenant}")
        return 1
    pw = getpass.getpass("new password (min 10 chars): ")
    if len(pw) < 10 or pw != getpass.getpass("repeat: "):
        print("too short, or the two entries differ")
        return 1
    lines = path.read_text().splitlines()
    key = "DASHBOARD_PASSWORD_HASH="
    if not any(l.startswith(key) for l in lines):
        print("no DASHBOARD_PASSWORD_HASH line in that file")
        return 1
    out = [key + hash_password(pw) if l.startswith(key) else l for l in lines]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(out) + "\n")
    tmp.chmod(0o600)
    tmp.replace(path)  # atomic: the original is untouched if anything fails earlier
    print(f"password reset for {tenant}; restart the dashboard to apply")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
