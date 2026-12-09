"""Shared runtime configuration: data directory and credentials from the environment / .env.

Secrets are never printed. Values already set in the process environment win over the .env file.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"

_TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def data_dir() -> Path:
    """Where state, inbox files and run output live. Outside OneDrive by default; override with AP_DATA_DIR."""
    return Path(os.environ.get("AP_DATA_DIR", Path.home() / ".cache" / "ap_automation")).expanduser()


def tenant_dir(tenant: str, root: Path = ROOT) -> Path:
    """Where a tenant's policy.json and facts.json live. A real client's configuration is confidential, so it
    lives in the data directory (<data dir>/tenants/<id>/, outside the repo and OneDrive) and wins when it
    exists; the repo's tenants/<id>/ holds the fictional test clients."""
    private = data_dir() / "tenants" / check_tenant(tenant)
    return private if private.exists() else Path(root) / "tenants" / tenant


def client_data_dir(tenant: str) -> Path:
    """A real client's vendor master, POs and bill history (CSV), outside the repo and OneDrive."""
    return data_dir() / "clients" / check_tenant(tenant)


def check_tenant(tenant: str) -> str:
    """Tenant ids become path components, so allow only a safe slug."""
    if not _TENANT_RE.match(tenant or ""):
        raise ValueError(f"invalid tenant id {tenant!r} (use lowercase letters, digits and dashes)")
    return tenant


def load_env(path: Path = ENV_FILE) -> dict[str, str]:
    """Parse a simple KEY=VALUE .env file. Returns {} if it does not exist."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def get_setting(name: str, env_file: Path = ENV_FILE) -> str:
    return os.environ.get(name) or load_env(env_file).get(name, "")


def gmail_credentials(env_file: Path = ENV_FILE) -> tuple[str, str]:
    """(address, app password) from AP_GMAIL_ADDRESS / AP_GMAIL_APP_PASSWORD. Raises if missing."""
    addr = get_setting("AP_GMAIL_ADDRESS", env_file)
    pw = get_setting("AP_GMAIL_APP_PASSWORD", env_file).replace(" ", "")
    if not addr:
        raise RuntimeError("AP_GMAIL_ADDRESS is not set (environment or .env).")
    if not pw:
        raise RuntimeError("AP_GMAIL_APP_PASSWORD is not set (environment or .env).")
    return addr, pw
