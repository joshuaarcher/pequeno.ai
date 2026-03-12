#!/usr/bin/env python3
"""
sb_paths.py — shared resolver for SB canonical paths.

Conventions:
- SB_BASE env var overrides base.
- SB_PATHS_JSON overrides contract location.
- keys are dotted: "canonical.bin", "manifests.latest", etc.

Category: library

Usage:
    python3 bin/sb_paths.py
"""

from __future__ import annotations
import json
import os
import socket
from pathlib import Path
from typing import Any


def _default_base() -> Path:
    return Path(os.environ.get("SB_BASE", str(Path.home() / "AI-Second-Brain"))).expanduser().resolve()


def _default_contract(base: Path) -> Path:
    return Path(os.environ.get("SB_PATHS_JSON", str(base / "Governance" / "Config" / "sb_paths.json"))).expanduser().resolve()


def load_contract(base: Path | None = None) -> dict[str, Any]:
    base = base or _default_base()
    p = _default_contract(base)
    return json.loads(p.read_text(encoding="utf-8"))


def resolve(key: str, base: Path | None = None) -> Path:
    base = base or _default_base()
    cfg = load_contract(base)
    v: Any = cfg
    for part in key.split("."):
        if not isinstance(v, dict) or part not in v:
            raise KeyError(f"sb_paths.resolve: key not found: {key}")
        v = v[part]
    if not isinstance(v, str):
        raise TypeError(f"sb_paths.resolve: key did not resolve to string path: {key}")
    return (base / v).resolve()


def identify_node(base: Path | None = None) -> tuple[str, str]:
    """Return (node_name, role) for the current machine.

    1. Check .state/node_identity.json (authoritative, local-only)
    2. Fallback: match socket.gethostname() against hosts.json
    3. Last resort: ("unknown", "unknown")
    """
    base = base or _default_base()

    # 1. Local identity file
    id_file = base / ".state" / "node_identity.json"
    if id_file.exists():
        try:
            data = json.loads(id_file.read_text(encoding="utf-8"))
            return data.get("node", "unknown"), data.get("role", "unknown")
        except (json.JSONDecodeError, OSError):
            pass

    # 2. Hostname match against hosts.json
    hosts_file = base / "Governance" / "Config" / "hosts.json"
    if hosts_file.exists():
        try:
            hosts = json.loads(hosts_file.read_text(encoding="utf-8")).get("hosts", {})
            hostname = socket.gethostname().lower().split(".")[0]
            for name, info in hosts.items():
                if name.lower() == hostname:
                    return name, info.get("role", "unknown")
        except (json.JSONDecodeError, OSError):
            pass

    return "unknown", "unknown"


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 2:
        print(resolve(sys.argv[1]))
    elif len(sys.argv) == 1:
        node, role = identify_node()
        print(f"{node} ({role})")
    else:
        raise SystemExit("usage: sb_paths.py [<dotted.key>]")
