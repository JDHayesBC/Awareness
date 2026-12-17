#!/usr/bin/env python3
"""The one place Home Assistant credentials are read from.

    from ha_token import HA_URL, HA_TOKEN

HA_TOKEN comes from the environment, else from pps/docker/.env (gitignored). It is never
written in a tracked file: this repo is public and HA is reachable from the internet.
A missing token is an empty string, so callers fail with a 401 and not at import.

Two readers cannot import this and parse pps/docker/.env themselves: the ambient hook
(.claude/hooks/inject_context.py, which must not depend on scripts/) and the PowerShell
boot scripts.
"""

import os
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / "pps" / "docker" / ".env"
HA_URL = os.environ.get("HA_URL") or "http://10.0.0.50:8123"


def load_ha_token(env_file: Path = ENV_FILE) -> str:
    """Return the HA token, or '' when it is not configured or not readable."""
    token = os.environ.get("HA_TOKEN", "").strip()
    if token:
        return token
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("HA_TOKEN="):
                return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return ""


HA_TOKEN = load_ha_token()
