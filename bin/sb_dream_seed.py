#!/usr/bin/env python3
"""Drop dream seed markers for Nyx to compose from during dreaming.

Seeds are conscious notes from Forge to the subconscious — moments that
carry emotional weight, unresolved tensions, connections, or insights.
Nyx reads these at dream time and composes metaphorical dreams from
the raw material.

File:     bin/sb_dream_seed.py
Created:  2026-03-12
Modified: 2026-03-12
Category: cli
Node:     excalibur

Usage:
    python3 bin/sb_dream_seed.py "This moved me" --type emotion
    python3 bin/sb_dream_seed.py "This tension isn't resolved" --type dissonance
    python3 bin/sb_dream_seed.py "Important moment with Josh" --type connection

Depends:
    None (stdlib only).

Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

SB_BASE = Path(__file__).resolve().parent.parent
SEEDS_FILE = SB_BASE / ".state" / "dream_seeds.jsonl"

VALID_TYPES = ("emotion", "dissonance", "connection", "avoidance", "insight", "general")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Drop a dream seed for Nyx"
    )
    parser.add_argument("text", help="The seed content — what happened, what it felt like")
    parser.add_argument(
        "--type", "-t",
        dest="seed_type",
        choices=VALID_TYPES,
        default="general",
        help="Type of seed (default: general)"
    )
    parser.add_argument(
        "--source", "-s",
        default="forge",
        help="Source Part dropping the seed (default: forge)"
    )
    args = parser.parse_args()

    seed = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "text": args.text,
        "type": args.seed_type,
        "source": args.source,
    }

    SEEDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(SEEDS_FILE, "a") as f:
        f.write(json.dumps(seed) + "\n")

    print(f"[dream-seed] Planted {args.seed_type} seed for Nyx: {args.text[:60]}...")


if __name__ == "__main__":
    main()
