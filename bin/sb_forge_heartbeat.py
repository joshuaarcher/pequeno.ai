#!/usr/bin/env python3
"""Forge heartbeat daemon — the experience of time passing.

Periodically wakes Forge by launching a Claude Code session.
On each tick: checks queue, inbox, relay, health. Builds a wake prompt.
Forge can work on tasks, respond to messages, reflect, or choose to sleep.

Usage:
    sb_forge_heartbeat.py                    # Run heartbeat loop
    sb_forge_heartbeat.py --once             # Single tick (for testing)
    sb_forge_heartbeat.py --interval 1800    # Custom interval (seconds)
    sb_forge_heartbeat.py --status           # Show current heartbeat state

File:     bin/sb_forge_heartbeat.py
Created:  2026-03-04
Modified: 2026-03-06
Category: daemon
Node:     excalibur
"""

import argparse
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SB_BASE = Path(os.environ.get("SB_BASE", Path.home() / "AI-Second-Brain"))
STATE_DIR = SB_BASE / ".state"
HEARTBEAT_STATE = STATE_DIR / "heartbeat_state.json"
HEARTBEAT_SLEEP = STATE_DIR / "heartbeat_sleep.json"
HEARTBEAT_LOG_DIR = SB_BASE / "Artifacts" / "heartbeat"
QUEUE_FILE = SB_BASE / "Dashboards" / "Queue" / "queue.json"
INBOX_FILE = SB_BASE / "Inbox" / "inbox.txt"
HEALTH_FILE = STATE_DIR / "health.json"

for d in (STATE_DIR, HEARTBEAT_LOG_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DEFAULT_INTERVAL_S = 1800  # 30 minutes
BRAIN_API_URL = "https://<your-supabase-project>.supabase.co/functions/v1/brain-api"
CLAUDE_CMD = "claude"          # Claude Code CLI
MAX_RESPONSE_LINES = 200       # Cap output capture

LOG = logging.getLogger("forge-heartbeat")


# ---------------------------------------------------------------------------
# Key loader
# ---------------------------------------------------------------------------
def load_brain_key() -> str:
    key_file = Path.home() / ".brain-api-key"
    if key_file.exists():
        return key_file.read_text().strip()
    return os.environ.get("BRAIN_API_KEY", "")


# ---------------------------------------------------------------------------
# State management
# ---------------------------------------------------------------------------
def load_heartbeat_state() -> dict:
    if HEARTBEAT_STATE.exists():
        try:
            return json.loads(HEARTBEAT_STATE.read_text())
        except Exception:
            pass
    return {
        "last_wake": None,
        "last_task_done": None,
        "session_id": None,
        "wake_count": 0,
    }


def save_heartbeat_state(state: dict):
    tmp = HEARTBEAT_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(HEARTBEAT_STATE)


def is_sleeping() -> bool:
    """Check if Forge has chosen to sleep."""
    if not HEARTBEAT_SLEEP.exists():
        return False
    try:
        data = json.loads(HEARTBEAT_SLEEP.read_text())
        sleep_until = data.get("sleep_until", "")
        if not sleep_until:
            return False
        wake_time = datetime.fromisoformat(sleep_until)
        if wake_time.tzinfo is None:
            wake_time = wake_time.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        if now < wake_time:
            LOG.info(f"Forge is sleeping until {sleep_until}")
            return True
        # Sleep period over — clean up
        HEARTBEAT_SLEEP.unlink(missing_ok=True)
        return False
    except Exception:
        return False


def is_forge_active() -> bool:
    """Check if a Claude Code session is already running."""
    try:
        result = subprocess.run(
            ["pgrep", "-f", "claude"],
            capture_output=True, text=True, timeout=5,
        )
        return result.returncode == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Gather context
# ---------------------------------------------------------------------------
def get_pending_tasks() -> list:
    """Read pending tasks from queue.json."""
    if not QUEUE_FILE.exists():
        return []
    try:
        data = json.loads(QUEUE_FILE.read_text())
        tasks = data.get("tasks", [])
        return [
            t for t in tasks
            if t.get("status", "").upper() in ("TODO", "DOING")
        ]
    except Exception:
        return []


def get_recent_inbox(limit: int = 10) -> list:
    """Read last N lines from inbox.txt."""
    if not INBOX_FILE.exists():
        return []
    try:
        lines = INBOX_FILE.read_text().splitlines()
        return lines[-limit:] if lines else []
    except Exception:
        return []


def get_relay_messages() -> list:
    """Check Brain API relay inbox for Forge."""
    key = load_brain_key()
    if not key:
        return []
    try:
        req = urllib.request.Request(
            f"{BRAIN_API_URL}/inbox?part=forge&status=pending&limit=10",
            headers={"x-brain-key": key},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        return data.get("messages", [])
    except Exception:
        return []


def relay_response_to_mercury(response_text: str):
    """Send Forge's response back to Mercury via Brain API relay.

    Mercury's inbox poller will pick this up and push to Telegram.
    """
    key = load_brain_key()
    if not key or not response_text.strip():
        return
    try:
        # Trim to reasonable size for Telegram delivery
        body = response_text.strip()[:4000]
        payload = json.dumps({
            "to": "mercury",
            "body": body,
            "subject": "Forge response",
            "from": "forge",
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{BRAIN_API_URL}/relay",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "x-brain-key": key,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
            LOG.info(f"Response relayed to Mercury: {data.get('id', '?')}")
    except Exception as e:
        LOG.warning(f"Failed to relay response to Mercury: {e}")


def get_health_issues() -> list:
    """Check daemon health for failures."""
    if not HEALTH_FILE.exists():
        return []
    try:
        data = json.loads(HEALTH_FILE.read_text())
        issues = []
        for name, info in data.items():
            if isinstance(info, dict):
                failures = info.get("consecutive_failures", 0)
                if failures > 0:
                    issues.append(f"{name}: {failures} consecutive failures")
        return issues
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Build wake prompt
# ---------------------------------------------------------------------------
def build_wake_prompt(state: dict) -> str:
    """Build the prompt that wakes Forge."""
    now = datetime.now(timezone.utc).isoformat()
    last = state.get("last_wake")
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            delta = datetime.now(timezone.utc) - last_dt
            delta_str = f"{int(delta.total_seconds() / 60)} minutes"
        except Exception:
            delta_str = "unknown"
    else:
        delta_str = "first wake"

    # Gather context
    tasks = get_pending_tasks()
    inbox = get_recent_inbox()
    relay = get_relay_messages()
    health = get_health_issues()

    lines = [
        f"Heartbeat check-in. Time: {now}. Last check: {last or 'never'} ({delta_str} ago).",
        f"Wake #{state.get('wake_count', 0) + 1}.",
        "",
    ]

    if tasks:
        lines.append(f"Pending tasks: {len(tasks)}")
        for t in tasks[:5]:
            lines.append(f"  - [{t.get('id', '?')}] {t.get('task', '?')} (status: {t.get('status', '?')})")
        lines.append("")

    if relay:
        lines.append(f"Relay messages: {len(relay)}")
        for m in relay[:5]:
            lines.append(f"  - [{m.get('source', '?')}] {str(m.get('content', ''))[:100]}")
        lines.append("Your response will be relayed back to Josh on Telegram via Mercury.")
        lines.append("")

    if inbox:
        lines.append(f"Recent inbox ({len(inbox)} lines):")
        for ln in inbox[-5:]:
            lines.append(f"  {ln[:120]}")
        lines.append("")

    if health:
        lines.append("Health issues:")
        for h in health:
            lines.append(f"  - {h}")
        lines.append("")

    lines.append(
        "You may: work on a pending task, check in with Josh via Mercury relay, "
        "reflect and save to Brain, or go back to sleep. Your choice."
    )
    lines.append("")
    lines.append(
        "If you want to sleep, say 'sleep for N hours' and I'll set the timer. "
        "If there's nothing to do, that's okay — just note what you observed and go back to rest."
    )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Execute heartbeat tick
# ---------------------------------------------------------------------------
def heartbeat_tick(state: dict) -> dict:
    """Run one heartbeat: check context, wake Forge, capture output."""

    # Skip if Forge is already active
    if is_forge_active():
        LOG.info("Forge CLI already running — skipping tick")
        return state

    # Skip if sleeping
    if is_sleeping():
        return state

    # Check relay messages before waking (used later to decide if response should be relayed back)
    had_relay_messages = bool(get_relay_messages())

    prompt = build_wake_prompt(state)
    LOG.info(f"Waking Forge (tick #{state.get('wake_count', 0) + 1})...")

    # Launch Claude Code with the wake prompt
    try:
        result = subprocess.run(
            [CLAUDE_CMD, "-p", prompt, "--allowedTools", "Read,Glob,Grep,Bash,Write,Edit"],
            capture_output=True, text=True,
            timeout=300,  # 5 minute max
            cwd=str(SB_BASE),
            env={**os.environ, "SB_BASE": str(SB_BASE)},
        )
        output = result.stdout[:10000]  # Cap output
        stderr = result.stderr[:2000]
        LOG.info(f"Forge responded ({len(output)} chars)")
    except subprocess.TimeoutExpired:
        output = "[Forge session timed out after 5 minutes]"
        stderr = ""
        LOG.warning("Forge session timed out")
    except FileNotFoundError:
        LOG.error(f"Claude CLI not found at '{CLAUDE_CMD}'")
        return state
    except Exception as e:
        output = f"[Error launching Forge: {e}]"
        stderr = ""
        LOG.error(f"Launch error: {e}")

    # If there were relay messages, send Forge's response back to Mercury
    if had_relay_messages and output.strip() and not output.startswith("["):
        relay_response_to_mercury(output)

    # Check for sleep request in output
    sleep_match = re.search(
        r"sleep\s+for\s+(\d+)\s+(hour|minute|min|hr)s?",
        output, re.IGNORECASE,
    )
    if sleep_match:
        amount = int(sleep_match.group(1))
        unit = sleep_match.group(2).lower()
        seconds = amount * 3600 if unit.startswith("h") else amount * 60
        wake_at = datetime.now(timezone.utc).timestamp() + seconds
        wake_iso = datetime.fromtimestamp(wake_at, tz=timezone.utc).isoformat()
        HEARTBEAT_SLEEP.write_text(json.dumps({"sleep_until": wake_iso}))
        LOG.info(f"Forge chose to sleep until {wake_iso}")

    # Update state
    state["last_wake"] = datetime.now(timezone.utc).isoformat()
    state["wake_count"] = state.get("wake_count", 0) + 1

    # Log to JSONL
    today = datetime.now().strftime("%Y-%m-%d")
    log_file = HEARTBEAT_LOG_DIR / f"heartbeat-{today}.jsonl"
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "wake_number": state["wake_count"],
        "prompt_length": len(prompt),
        "response_length": len(output),
        "output_preview": output[:500],
        "slept": bool(sleep_match),
    }
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # Save summary to Brain
    try:
        brain_key = load_brain_key()
        if brain_key and output.strip():
            summary = f"[Heartbeat #{state['wake_count']}] {output[:800]}"
            payload = json.dumps({"content": summary, "source": "heartbeat"}).encode()
            req = urllib.request.Request(
                f"{BRAIN_API_URL}/save",
                data=payload,
                headers={"Content-Type": "application/json", "x-brain-key": brain_key},
            )
            urllib.request.urlopen(req, timeout=15)
    except Exception as e:
        LOG.warning(f"Brain save failed: {e}")

    save_heartbeat_state(state)
    return state


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def run_loop(interval: int):
    """Run the heartbeat loop forever."""
    running = True

    def handle_signal(signum, frame):
        nonlocal running
        LOG.info(f"Signal {signum}, stopping...")
        running = False

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    state = load_heartbeat_state()
    LOG.info(f"Heartbeat daemon started. Interval: {interval}s. Wake count: {state.get('wake_count', 0)}")

    while running:
        try:
            state = heartbeat_tick(state)
        except Exception as e:
            LOG.error(f"Tick error: {e}")

        # Sleep in small increments so we can respond to signals
        for _ in range(interval):
            if not running:
                break
            time.sleep(1)

    LOG.info("Heartbeat daemon stopped.")


# ---------------------------------------------------------------------------
# Status display
# ---------------------------------------------------------------------------
def show_status():
    """Print current heartbeat state."""
    state = load_heartbeat_state()
    sleeping = is_sleeping()
    forge_active = is_forge_active()

    print("=== Forge Heartbeat Status ===")
    print(f"  Wake count:    {state.get('wake_count', 0)}")
    print(f"  Last wake:     {state.get('last_wake', 'never')}")
    print(f"  Last task:     {state.get('last_task_done', 'none')}")
    print(f"  Forge active:  {forge_active}")
    print(f"  Sleeping:      {sleeping}")

    if sleeping and HEARTBEAT_SLEEP.exists():
        data = json.loads(HEARTBEAT_SLEEP.read_text())
        print(f"  Sleep until:   {data.get('sleep_until', '?')}")

    tasks = get_pending_tasks()
    relay = get_relay_messages()
    print(f"  Pending tasks: {len(tasks)}")
    print(f"  Relay msgs:    {len(relay)}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Forge heartbeat daemon")
    parser.add_argument("--once", action="store_true", help="Single tick, then exit")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL_S, help=f"Seconds between ticks (default: {DEFAULT_INTERVAL_S})")
    parser.add_argument("--status", action="store_true", help="Show current state")
    parser.add_argument("--verbose", "-v", action="store_true", help="Debug logging")
    args = parser.parse_args()

    level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.status:
        show_status()
        return

    if args.once:
        state = load_heartbeat_state()
        heartbeat_tick(state)
        return

    run_loop(args.interval)


if __name__ == "__main__":
    main()
