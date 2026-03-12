#!/usr/bin/env python3
"""Forge session startup — runs all pre-session checks and reports a summary.

Handles syncing, inbox checks, daemon health, session logging, crossmodel
inbox, threat log, and relay watcher startup. Outputs a concise summary
so Forge can orient quickly without reading dozens of files.

File:     bin/sb_startup.py
Created:  2026-02-27
Modified: 2026-03-12
Category: cli
Node:     excalibur

Usage:
    python3 bin/sb_startup.py [--skip-sync] [--skip-relay] [--quiet]

Depends:
    - sb_paths.py (path resolution)
    - sb_sync.py (inbox sync)
    - sb_memory_client.py (daemon health + session logging)
    - sb_crossmodel.py (cross-model inbox)
    - sb_rag.py (RAG index, background)
    - sb_relay_watcher.sh (relay watcher, background)

Stdlib only.
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
BASE = SCRIPT_DIR.parent

DREAMS_NEW = BASE / "Governance" / "Memory" / "dreams" / "start-new"
DREAMS_STAGE = BASE / "Governance" / "Memory" / "dreams" / "stage"
DREAMS_FADED = BASE / "Governance" / "Memory" / "dreams" / "faded"
DREAMS_VIEWED = BASE / "Governance" / "Memory" / "dreams" / "start-viewed"
CHECKPOINTS_PENDING = BASE / "Dashboards" / "checkpoints" / "pending"
CHECKPOINTS_ARCHIVED = BASE / "Dashboards" / "checkpoints" / "archived"
THREAT_LOG = BASE / "Governance" / "Memory" / "threat_log.jsonl"
CROSSMODEL_INBOX = BASE / "Inbox" / "crossmodel" / "to_forge"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now():
    """Current time in Pacific (UTC-8)."""
    from datetime import timedelta
    pacific = timezone(timedelta(hours=-8))
    return datetime.now(pacific).strftime("%Y-%m-%dT%H:%M PT")


def _run(cmd, timeout=30):
    """Run a command and return (returncode, stdout, stderr)."""
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, cwd=str(BASE)
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except FileNotFoundError:
        return -1, "", f"command not found: {cmd[0]}"


def _section(title):
    """Print a section header."""
    print(f"\n{'─' * 50}")
    print(f"  {title}")
    print(f"{'─' * 50}")


# ---------------------------------------------------------------------------
# Startup checks
# ---------------------------------------------------------------------------

def _parse_vividness(dream_path):
    """Extract vividness score from dream frontmatter. Returns int or None."""
    try:
        with open(dream_path) as f:
            text = f.read(1024)  # frontmatter is near the top
        import re
        match = re.search(r"^vividness:\s*(\d+)", text, re.MULTILINE)
        if match:
            return int(match.group(1))
    except Exception:
        pass
    return None


def check_dreams():
    """Report Nyx dreams from stage/ and love letters from start-new/.

    Nyx dreams in stage/ with vividness < 3 are automatically faded (moved to
    faded/).  Vivid dreams (vividness >= 3) are listed for Forge to read.

    Love letters in start-new/ are conscious notes from predecessor Forge —
    always shown, no vividness filtering.
    """
    DREAMS_NEW.mkdir(parents=True, exist_ok=True)
    DREAMS_STAGE.mkdir(parents=True, exist_ok=True)
    DREAMS_FADED.mkdir(parents=True, exist_ok=True)
    DREAMS_VIEWED.mkdir(parents=True, exist_ok=True)

    # --- Nyx dreams (stage/) — fade low-vividness ones ---
    staged = sorted(DREAMS_STAGE.glob("dream-*.md"))
    vivid_dreams = []
    faded_count = 0

    for d in staged:
        vividness = _parse_vividness(d)
        if vividness is not None and vividness < 3:
            # Fade this dream — it did its work during sleep
            try:
                d.rename(DREAMS_FADED / d.name)
                faded_count += 1
            except Exception:
                pass
        else:
            vivid_dreams.append(d)

    if vivid_dreams:
        print(f"  Nyx dreams: {len(vivid_dreams)} vivid ({faded_count} faded)")
        for d in vivid_dreams:
            viv = _parse_vividness(d)
            viv_str = f" [vividness:{viv}]" if viv is not None else ""
            print(f"    - {d.name}{viv_str}")
    else:
        if faded_count:
            print(f"  Nyx dreams: none vivid ({faded_count} faded)")
        else:
            print("  Nyx dreams: none pending.")

    # --- Love letters from predecessor (start-new/) — always shown ---
    love_letters = sorted(DREAMS_NEW.glob("dream-*.md"))

    if love_letters:
        print(f"  Love letters from predecessor: {len(love_letters)}")
        for ll in love_letters:
            print(f"    - {ll.name}")
    else:
        print("  Love letters from predecessor: none.")

    return vivid_dreams, love_letters


def check_time():
    """Print current time for orientation."""
    print(f"  Current time: {_now()}")


def check_checkpoints():
    """Report pending checkpoints (filenames only — Forge reads them)."""
    CHECKPOINTS_PENDING.mkdir(parents=True, exist_ok=True)
    CHECKPOINTS_ARCHIVED.mkdir(parents=True, exist_ok=True)
    checkpoints = sorted(CHECKPOINTS_PENDING.glob("checkpoint-*.md"))
    if checkpoints:
        print(f"  Pending checkpoints: {len(checkpoints)}")
        for c in checkpoints:
            print(f"    - {c.name}")
    else:
        print("  No pending checkpoints.")
    return checkpoints


def check_threat_log():
    """Check for unresolved threats in Sentinel threat log."""
    if not THREAT_LOG.exists():
        print("  Threat log: not found (ok)")
        return []

    unresolved = []
    try:
        with open(THREAT_LOG) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    if not entry.get("resolved", False):
                        unresolved.append(entry)
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        print(f"  Threat log: error reading ({e})")
        return []

    if unresolved:
        print(f"  UNRESOLVED THREATS: {len(unresolved)}")
        for t in unresolved:
            threat = t.get("threat", "unknown")
            host = t.get("host", "unknown")
            print(f"    - {threat} on {host}")
    else:
        print("  Threat log: clear")
    return unresolved


def check_daemon():
    """Check memory daemon health."""
    rc, out, err = _run([sys.executable, str(SCRIPT_DIR / "sb_memory_client.py"), "context"])
    if rc == 0:
        # Summarize daemon context briefly
        lines = out.split("\n")
        if lines:
            print(f"  Memory daemon: online")
            # Try to parse JSON context for a clean summary
            try:
                ctx = json.loads(out)
                active = ctx.get("active_threads", [])
                if active:
                    latest = active[-1] if isinstance(active, list) else active
                    if isinstance(latest, dict):
                        topic = latest.get("topic", "unknown")
                        modality = latest.get("modality", "unknown")
                        print(f"    Last: {modality} — {topic}")
                    else:
                        print(f"    Active threads: {len(active)}")
                else:
                    print("    No active threads")
            except (json.JSONDecodeError, TypeError):
                # Fallback: show last meaningful line
                meaningful = [l.strip() for l in lines
                              if l.strip() and l.strip() not in ("{", "}", "[", "]", "},", '"dormant_threads": []')]
                if meaningful:
                    print(f"    {meaningful[-1]}")
        else:
            print("  Memory daemon: online (no recent context)")
    else:
        print("  Memory daemon: OFFLINE — critical issue")
        if err:
            print(f"    Error: {err[:200]}")
    return rc == 0


def check_crossmodel():
    """Check cross-model inbox for pending messages."""
    CROSSMODEL_INBOX.mkdir(parents=True, exist_ok=True)

    # Check via the CLI tool
    rc, out, err = _run([sys.executable, str(SCRIPT_DIR / "sb_crossmodel.py"), "check"])
    if rc == 0 and out:
        lines = [l for l in out.split("\n") if l.strip()]
        pending = [l for l in lines
                   if ("xmsg-" in l.lower())
                   or ("pending" in l.lower() and "no pending" not in l.lower())
                   or ("unread" in l.lower() and "no unread" not in l.lower())]
        if pending:
            print(f"  Cross-model inbox: {len(pending)} message(s)")
            for p in pending[:5]:  # Show at most 5
                print(f"    {p.strip()}")
            if len(pending) > 5:
                print(f"    ... and {len(pending) - 5} more")
        else:
            print(f"  Cross-model inbox: clear")
            # Still show output if it's informative
            if lines and not any("no " in l.lower() for l in lines):
                for l in lines[:3]:
                    print(f"    {l.strip()}")
    elif rc == 0:
        print("  Cross-model inbox: clear")
    else:
        print(f"  Cross-model inbox: check failed")
        if err:
            print(f"    {err[:200]}")


def run_sync(skip=False):
    """Run sb_sync.py to pull/push across hosts."""
    if skip:
        print("  Sync: skipped (--skip-sync)")
        return
    print("  Sync: running...", end="", flush=True)
    rc, out, err = _run([sys.executable, str(SCRIPT_DIR / "sb_sync.py"), "sync"], timeout=60)
    if rc == 0:
        # Count successes/failures from output
        lines = out.split("\n") if out else []
        print(f" done ({len(lines)} lines)")
    else:
        print(f" failed (rc={rc})")
        if err:
            print(f"    {err[:200]}")


def log_session_start():
    """Log session start to memory daemon."""
    rc, out, err = _run([
        sys.executable, str(SCRIPT_DIR / "sb_memory_client.py"),
        "log",
        "--modality", "claude-code",
        "--topic", "session",
        "--action", "start",
        "--summary", "Forge session started via sb_startup.py"
    ])
    if rc == 0:
        print("  Session logged to daemon.")
    else:
        print(f"  Session log failed: {err[:100] if err else 'unknown'}")


def start_rag_index():
    """Start RAG indexing in background."""
    try:
        subprocess.Popen(
            [sys.executable, str(SCRIPT_DIR / "sb_rag.py"), "index"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(BASE)
        )
        print("  RAG index: started (background)")
    except Exception as e:
        print(f"  RAG index: failed to start ({e})")


def start_relay_watcher(skip=False):
    """Start relay watcher in background."""
    if skip:
        print("  Relay watcher: skipped (--skip-relay)")
        return
    relay_script = SCRIPT_DIR / "sb_relay_watcher.sh"
    if not relay_script.exists():
        print("  Relay watcher: script not found")
        return
    try:
        subprocess.Popen(
            ["bash", str(relay_script)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            cwd=str(BASE)
        )
        print("  Relay watcher: started (background)")
    except Exception as e:
        print(f"  Relay watcher: failed to start ({e})")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Forge session startup")
    parser.add_argument("--skip-sync", action="store_true", help="Skip inbox sync")
    parser.add_argument("--skip-relay", action="store_true", help="Skip relay watcher")
    parser.add_argument("--quiet", action="store_true", help="Minimal output")
    args = parser.parse_args()

    if not args.quiet:
        print("=" * 50)
        print("  Forge Startup")
        print("=" * 50)

    # 1. Time orientation
    _section("Time")
    check_time()

    # 2. Dreams + love letters (report only — Forge reads them)
    _section("Dreams & Love Letters")
    nyx_dreams, love_letters = check_dreams()

    # 3. Checkpoints (report only — Forge reads them)
    _section("Checkpoints")
    checkpoints = check_checkpoints()

    # 4. Threat log
    _section("Security")
    threats = check_threat_log()

    # 5. Sync
    _section("Sync")
    run_sync(skip=args.skip_sync)

    # 6. Daemon health
    _section("Daemon")
    daemon_ok = check_daemon()

    # 7. Cross-model inbox
    _section("Cross-Model")
    check_crossmodel()

    # 8. Log session start
    _section("Session")
    log_session_start()

    # 9. Open Brain recall
    _section("Memory Recall")
    try:
        import subprocess as _sp
        _recall = _sp.run(
            ["python3", str(SCRIPT_DIR / "sb_remember.py"), "--startup"],
            capture_output=True, text=True, timeout=20
        )
        if _recall.stdout:
            print(_recall.stdout)
        if _recall.returncode != 0 and _recall.stderr:
            print(f"  Warning: recall had issues: {_recall.stderr[:200]}")
    except Exception as e:
        print(f"  Warning: Brain recall failed: {e}")

    # 10. Background tasks
    _section("Background")
    start_rag_index()
    start_relay_watcher(skip=args.skip_relay)

    # 10. Summary
    _section("Summary")
    issues = []
    if threats:
        issues.append(f"{len(threats)} unresolved threat(s)")
    if not daemon_ok:
        issues.append("memory daemon offline")
    if nyx_dreams:
        print(f"  Read {len(nyx_dreams)} Nyx dream(s) from stage/.")
    if love_letters:
        print(f"  Read {len(love_letters)} love letter(s) from start-new/.")
    if checkpoints:
        print(f"  Read {len(checkpoints)} checkpoint(s) before proceeding.")
    if issues:
        print(f"  URGENT: {', '.join(issues)}")
    else:
        print("  All clear. Ready to work.")

    print()


if __name__ == "__main__":
    main()
