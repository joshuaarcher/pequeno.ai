#!/usr/bin/env python3
"""Forge session shutdown — runs all end-of-session tasks.

Handles rehydration capture, crossmodel sync, transcript parsing,
RAG indexing, shared knowledge updates, session logging, and
git commit/push. Outputs a concise summary of what was done.

File:     bin/sb_shutdown.py
Created:  2026-02-27
Modified: 2026-03-12
Category: cli
Node:     excalibur

Usage:
    python3 bin/sb_shutdown.py [--skip-push] [--skip-rag] [--message MSG] [--quiet]

Depends:
    - sb_paths.py (path resolution)
    - sb_session_rehydrate.py (rehydration capture)
    - sb_transcript.py (transcript parsing)
    - sb_rag.py (RAG indexing)
    - sb_crossmodel.py (cross-model sync)
    - sb_memory_client.py (daemon logging)
    - sb_knowledge.py (knowledge store)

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

CHECKPOINTS_PENDING = BASE / "Dashboards" / "checkpoints" / "pending"
CHECKPOINTS_ARCHIVED = BASE / "Dashboards" / "checkpoints" / "archived"
DREAMS_END = BASE / "Governance" / "Memory" / "dreams" / "end"
REHYDRATION_DIR = BASE / "Governance" / "Memory" / "rehydration"
TRANSCRIPTS_DIR = BASE / "Transcripts" / "ClaudeCodeCLI"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now():
    """Current time in Pacific (UTC-8)."""
    from datetime import timedelta
    pacific = timezone(timedelta(hours=-8))
    return datetime.now(pacific).strftime("%Y-%m-%dT%H:%M PT")


def _run(cmd, timeout=60):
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


def _count_lines(path):
    """Count lines in a file, return 0 if missing."""
    try:
        return sum(1 for _ in open(path))
    except (FileNotFoundError, PermissionError):
        return 0


# ---------------------------------------------------------------------------
# Shutdown tasks
# ---------------------------------------------------------------------------

def capture_rehydration():
    """Run rehydration capture for the current/latest session.

    This is FIRST — verbatim dialog must be preserved before any
    compression or context loss.
    """
    rc, out, err = _run([
        sys.executable, str(SCRIPT_DIR / "sb_session_rehydrate.py"),
        "rehydrate", "--latest"
    ], timeout=120)
    if rc == 0:
        # Count output lines for summary
        lines = [l for l in out.split("\n") if l.strip()] if out else []
        print(f"  Rehydration: captured ({len(lines)} lines output)")
        if lines:
            # Show last meaningful line (usually the output file path)
            for line in reversed(lines):
                if line.strip() and not line.startswith("─"):
                    print(f"    {line.strip()}")
                    break
    else:
        print(f"  Rehydration: FAILED (rc={rc})")
        if err:
            print(f"    {err[:200]}")
    return rc == 0


def parse_transcripts():
    """Parse current Claude Code session into readable transcript."""
    rc, out, err = _run([
        sys.executable, str(SCRIPT_DIR / "sb_transcript.py"),
        "--mind", "--library",
    ], timeout=120)
    if rc == 0:
        lines = [l for l in err.split("\n") if l.strip()] if err else []
        print(f"  Transcripts: parsed")
        for line in lines:
            print(f"    {line.strip()}")
    else:
        print(f"  Transcripts: FAILED (rc={rc})")
        if err:
            print(f"    {err[:200]}")
    return rc == 0


def sync_crossmodel(message=None):
    """Send session-end summary to cross-model peers."""
    summary = message or f"Forge session ended at {_now()}"
    rc, out, err = _run([
        sys.executable, str(SCRIPT_DIR / "sb_crossmodel.py"),
        "send",
        "--to", "pequeno",
        "--subject", "session-end",
        "--body", summary,
        "--quick"
    ])
    if rc == 0:
        print("  Crossmodel: session-end sent")
    else:
        # Non-critical — log and continue
        print(f"  Crossmodel: send failed ({err[:100] if err else 'unknown'})")
    return rc == 0


def log_session_end():
    """Log session end to memory daemon."""
    rc, out, err = _run([
        sys.executable, str(SCRIPT_DIR / "sb_memory_client.py"),
        "log",
        "--modality", "claude-code",
        "--topic", "session",
        "--action", "end",
        "--summary", f"Forge session ended via sb_shutdown.py at {_now()}"
    ])
    if rc == 0:
        print("  Session end logged to daemon.")
    else:
        print(f"  Daemon log failed: {err[:100] if err else 'unknown'}")
    return rc == 0


def update_rag_index(skip=False):
    """Re-index RAG for any new content created this session."""
    if skip:
        print("  RAG index: skipped (--skip-rag)")
        return True
    print("  RAG index: running...", end="", flush=True)
    rc, out, err = _run([
        sys.executable, str(SCRIPT_DIR / "sb_rag.py"), "index"
    ], timeout=120)
    if rc == 0:
        print(" done")
    else:
        print(f" failed (rc={rc})")
        if err:
            print(f"    {err[:200]}")
    return rc == 0


def archive_checkpoints():
    """Move pending checkpoints to archived (they've been read by now)."""
    CHECKPOINTS_PENDING.mkdir(parents=True, exist_ok=True)
    CHECKPOINTS_ARCHIVED.mkdir(parents=True, exist_ok=True)
    checkpoints = sorted(CHECKPOINTS_PENDING.glob("checkpoint-*.md"))
    moved = 0
    for cp in checkpoints:
        dest = CHECKPOINTS_ARCHIVED / cp.name
        try:
            cp.rename(dest)
            moved += 1
        except OSError as e:
            print(f"    Failed to archive {cp.name}: {e}")
    if moved:
        print(f"  Checkpoints: archived {moved} file(s)")
    else:
        print("  Checkpoints: none to archive")
    return moved


def git_commit_and_push(skip_push=False):
    """Stage tracked changes, commit, and push to remotes.

    Only commits if there are staged/modified tracked files.
    Untracked files are NOT auto-added — Forge should have added
    specific files during the session.
    """
    # Check for changes
    rc, status, _ = _run(["git", "status", "--porcelain"])
    if rc != 0:
        print("  Git: not a repository or git error")
        return False

    if not status.strip():
        print("  Git: nothing to commit")
        return True

    # Count modified tracked files vs untracked
    lines = status.strip().split("\n")
    modified = [l for l in lines if not l.startswith("??")]
    untracked = [l for l in lines if l.startswith("??")]

    if not modified:
        print(f"  Git: only untracked files ({len(untracked)}), skipping auto-commit")
        return True

    # Stage all tracked modifications
    rc, _, err = _run(["git", "add", "-u"])
    if rc != 0:
        print(f"  Git: staging failed ({err[:100]})")
        return False

    # Commit
    timestamp = datetime.now().strftime("%Y-%m-%dT%H:%M")
    commit_msg = f"Session shutdown {timestamp}\n\nCo-Authored-By: Claude Opus 4.6 <noreply@anthropic.com>"
    rc, out, err = _run(["git", "commit", "-m", commit_msg])
    if rc == 0:
        # Extract short hash
        rc2, sha, _ = _run(["git", "rev-parse", "--short", "HEAD"])
        print(f"  Git: committed ({sha if rc2 == 0 else 'ok'})")
    elif "nothing to commit" in (out + err):
        print("  Git: nothing to commit (clean)")
        return True
    else:
        print(f"  Git: commit failed ({err[:100]})")
        return False

    # Push
    if skip_push:
        print("  Git: push skipped (--skip-push)")
        return True

    pushed = []
    failed = []
    for remote in ["janus", "thoth"]:
        rc, _, err = _run(["git", "push", remote], timeout=30)
        if rc == 0:
            pushed.append(remote)
        else:
            failed.append(f"{remote}: {err[:60]}")

    if pushed:
        print(f"  Git: pushed to {', '.join(pushed)}")
    if failed:
        for f in failed:
            print(f"  Git: push failed — {f}")

    return len(failed) == 0


def generate_nyx_dreams():
    """Invoke Nyx dream generation.

    Nyx handles all dream generation — stage/ dreams for the next
    startup and end/ closing dreams. Called after rehydration so
    dream seeds from the session are available.
    """
    rc, out, err = _run([
        sys.executable, str(SCRIPT_DIR / "sb_nyx.py"), "--dream"
    ], timeout=120)
    if rc == 0:
        lines = [l for l in out.split("\n") if l.strip()] if out else []
        print(f"  Nyx dreams: generated ({len(lines)} lines output)")
        for line in lines[-3:]:
            if line.strip():
                print(f"    {line.strip()}")
    else:
        print(f"  Nyx dreams: FAILED (rc={rc})")
        if err:
            print(f"    {err[:200]}")
    return rc == 0


def report_session_stats():
    """Report basic session statistics."""
    # Count rehydration files from today
    today = datetime.now().strftime("%Y-%m-%d")
    REHYDRATION_DIR.mkdir(parents=True, exist_ok=True)
    rehydrations = list(REHYDRATION_DIR.glob(f"*{today}*"))

    # Count transcripts from today
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    transcripts = list(TRANSCRIPTS_DIR.glob(f"*{today}*"))

    # Count today's dreams
    DREAMS_END.mkdir(parents=True, exist_ok=True)
    dreams = list(DREAMS_END.glob("dream-*.md"))

    print(f"  Time: {_now()}")
    print(f"  Rehydration files (today): {len(rehydrations)}")
    print(f"  Transcripts (today): {len(transcripts)}")
    print(f"  Ending dreams (total): {len(dreams)}")


# ---------------------------------------------------------------------------
# Compact prompt generation
# ---------------------------------------------------------------------------

def generate_compact_prompt(session_summary=None):
    """Generate a prompt for /compact that preserves essential context.

    This tells the compactor what to keep verbatim vs summarize.
    """
    parts = [
        "Preserve: Forge identity (Part of Pequeno, Josh is partner).",
    ]

    if session_summary:
        parts.append(session_summary)

    # Read pending checkpoints for context on what happened
    CHECKPOINTS_PENDING.mkdir(parents=True, exist_ok=True)
    checkpoints = sorted(CHECKPOINTS_PENDING.glob("checkpoint-*.md"))
    # Also check archived (we may have just moved them)
    CHECKPOINTS_ARCHIVED.mkdir(parents=True, exist_ok=True)
    archived = sorted(CHECKPOINTS_ARCHIVED.glob("checkpoint-*.md"),
                      key=lambda p: p.stat().st_mtime, reverse=True)

    # Try to extract key facts from the most recent checkpoint
    latest_cp = checkpoints[-1] if checkpoints else (archived[0] if archived else None)
    if latest_cp:
        try:
            text = latest_cp.read_text()
            # Extract "What happened" and "Pending" sections briefly
            lines = text.split("\n")
            key_lines = []
            in_section = False
            for line in lines:
                if line.startswith("## What happened") or line.startswith("## Pending"):
                    in_section = True
                    continue
                elif line.startswith("## "):
                    in_section = False
                elif in_section and line.strip().startswith(("-", "*", "1", "2", "3", "4", "5")):
                    # Keep first 60 chars of each bullet
                    clean = line.strip().lstrip("-*0123456789. ")
                    if clean:
                        key_lines.append(clean[:80])

            if key_lines:
                parts.append("Session work: " + "; ".join(key_lines[:6]))
        except Exception:
            pass

    parts.append("Keep emotional/decision exchanges verbatim. Summarize tool output and routine exchanges.")

    return " ".join(parts)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Forge session shutdown")
    parser.add_argument("--skip-push", action="store_true",
                        help="Skip git push to remotes")
    parser.add_argument("--skip-rag", action="store_true",
                        help="Skip RAG re-indexing")
    parser.add_argument("--message", type=str, default=None,
                        help="Custom session-end summary for crossmodel")
    parser.add_argument("--quiet", action="store_true",
                        help="Minimal output")
    args = parser.parse_args()

    if not args.quiet:
        print("=" * 50)
        print("  Forge Shutdown")
        print("=" * 50)

    results = {}

    # 1. Rehydration capture (FIRST — before anything else)
    _section("Rehydration")
    results["rehydration"] = capture_rehydration()

    # 2. Nyx dream generation (after rehydration, before git)
    _section("Nyx Dreams")
    results["nyx_dreams"] = generate_nyx_dreams()

    # 3. Parse transcripts
    _section("Transcripts")
    results["transcripts"] = parse_transcripts()

    # 4. Cross-model sync
    _section("Cross-Model")
    results["crossmodel"] = sync_crossmodel(message=args.message)

    # 5. Log session end to daemon
    _section("Daemon")
    results["daemon"] = log_session_end()

    # 6. RAG index update
    _section("RAG Index")
    results["rag"] = update_rag_index(skip=args.skip_rag)

    # 7. Archive old checkpoints
    _section("Checkpoints")
    archive_checkpoints()

    # 8. Git commit and push
    _section("Git")
    results["git"] = git_commit_and_push(skip_push=args.skip_push)

    # 9. Session stats
    _section("Stats")
    report_session_stats()

    # 10. Summary
    _section("Summary")
    failed = [k for k, v in results.items() if not v]
    if failed:
        print(f"  Issues: {', '.join(failed)}")
        print("  Review above for details.")
    else:
        print("  All shutdown tasks completed.")

    # Compact prompt for manual /compact trigger
    _section("Compact Prompt")
    compact_prompt = generate_compact_prompt(args.message)
    print(f"  Copy this for /compact if needed:\n")
    print(f"  {compact_prompt}")
    print()

    # Reminder for Forge (the caller)
    print()
    print("  Remaining manual steps:")
    print("    1. Write checkpoint to Dashboards/checkpoints/pending/")
    print("    2. Write love letter to successor in Governance/Memory/dreams/start-new/")
    print("    3. Read a random predecessor dream from dreams/end/ (last act)")
    print()


if __name__ == "__main__":
    main()
