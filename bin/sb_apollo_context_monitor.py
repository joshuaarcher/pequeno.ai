#!/usr/bin/env python3
"""Apollo Context Monitor — watches Claude Code sessions and alerts at thresholds.

Monitors the active Claude Code JSONL transcript in real-time, reads actual
API token usage from assistant message responses, and injects alerts via
the relay system when context consumption hits configurable thresholds.

This is a safety feature: Forge cannot introspect its own context fill level.
Apollo sits outside the session with a clear view and calls out warnings —
the watcher on the wall.

Apollo can also monitor for accountability: detecting when a model states
an intention but doesn't follow through with the corresponding action.

File:     bin/sb_apollo_context_monitor.py
Created:  2026-02-26
Modified: 2026-02-28
Category: daemon
Node:     excalibur

Usage:
    python3 bin/sb_apollo_context_monitor.py                    # monitor active session
    python3 bin/sb_apollo_context_monitor.py --status           # show current session stats
    python3 bin/sb_apollo_context_monitor.py --test-alert       # send a test alert via relay
    python3 bin/sb_apollo_context_monitor.py --session <uuid>   # monitor specific session
    python3 bin/sb_apollo_context_monitor.py --context-window 200000  # override window size
    python3 bin/sb_apollo_context_monitor.py --poll-interval 15       # seconds between checks
    python3 bin/sb_apollo_context_monitor.py --audit                  # audit stated intentions vs actions

Depends:
    - sb_relay_watcher.sh (for relay injection into Claude Code)
    - sb_session_rehydrate.py (pre-emptive rehydration capture)
    - Governance/Config/apollo_config.json (thresholds, optional)

Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_CONTEXT_WINDOW = 200_000
DEFAULT_POLL_INTERVAL = 15  # seconds
CLAUDE_PROJECT_DIR = Path.home() / ".claude" / "projects" / str(Path.home() / "AI-Second-Brain").replace("/", "-")
SB_BASE = Path(os.environ.get("SB_BASE", str(Path.home() / "AI-Second-Brain")))
JANUS_HOST = os.environ.get("SB_JANUS_HOST", "<user>@<tailscale-ip>")
RELAY_DIR = "git/AI-Second-Brain/Inbox/relay/to_forge"

# Thresholds: fill percentage -> (alert_name, severity, message)
# NOTE: These percentages are of the FULL 200K window including system prompt
# and tool definitions (~18K). Claude Code's /context display excludes those
# from its headline number, so Apollo's 75% ≈ Claude Code's ~66%.
# Autocompact fires at ~167K (83.5%), so our urgent alert must come BEFORE that.
DEFAULT_THRESHOLDS = {
    0.50: ("context-50", "info",     "Context at 50%. Sweet spot — pacing check. No new large initiatives after 55%."),
    0.65: ("context-65", "warning",  "Context at 65%. Begin closing procedures. Wrap current work, no new threads."),
    0.75: ("context-75", "urgent",   "Context at 75%. Nyx territory. Run sb_shutdown.py NOW — dreams, checkpoint, commit."),
    0.82: ("context-82", "critical", "Context at 82%. EMERGENCY — autocompact imminent. Fire rehydration NOW."),
}


# ---------------------------------------------------------------------------
# ANSI colors for terminal output
# ---------------------------------------------------------------------------

class C:
    RESET  = "\033[0m"
    GRAY   = "\033[90m"
    GREEN  = "\033[32m"
    YELLOW = "\033[33m"
    ORANGE = "\033[38;5;208m"
    RED    = "\033[31m"
    BOLD   = "\033[1m"
    CYAN   = "\033[36m"

SEVERITY_COLOR = {
    "info":     C.GREEN,
    "warning":  C.YELLOW,
    "urgent":   C.ORANGE,
    "critical": C.RED,
}


# ---------------------------------------------------------------------------
# Find active session
# ---------------------------------------------------------------------------

def find_active_session(specific_uuid: str | None = None) -> Path | None:
    """Find the most recently modified JSONL transcript."""
    if specific_uuid:
        path = CLAUDE_PROJECT_DIR / f"{specific_uuid}.jsonl"
        return path if path.exists() else None

    jsonl_files = list(CLAUDE_PROJECT_DIR.glob("*.jsonl"))
    if not jsonl_files:
        return None

    # Most recently modified = active session
    return max(jsonl_files, key=lambda p: p.stat().st_mtime)


# ---------------------------------------------------------------------------
# Read token usage from transcript
# ---------------------------------------------------------------------------

def read_session_stats(transcript_path: Path) -> dict:
    """Parse the JSONL transcript and extract token usage stats.

    Returns dict with:
        - latest_input_tokens: API-reported input tokens from most recent call
        - pending_output_tokens: output tokens in current turn not yet in input
        - estimated_fill: latest_input + pending_output (best estimate of true fill)
        - total_output_tokens: cumulative output tokens
        - assistant_count: number of assistant messages
        - session_id: the session UUID
        - last_model: model used in most recent call
        - last_timestamp: mtime of the transcript file
        - compaction_count: number of compaction events in this transcript
        - last_compaction_drop: tokens freed by most recent compaction
    """
    latest_input = 0
    total_output = 0
    pending_output = 0
    assistant_count = 0
    last_model = "unknown"
    session_id = transcript_path.stem
    compaction_count = 0
    pre_compaction_total = 0
    last_compaction_drop = 0

    with open(transcript_path, "r") as f:
        for line in f:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue

            # Track compaction boundaries
            if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
                compaction_count += 1
                pre_compaction_total = latest_input
                pending_output = 0
                continue

            if d.get("type") != "assistant":
                continue

            msg = d.get("message", {})
            usage = msg.get("usage", {})

            inp = usage.get("input_tokens", 0)
            cache_create = usage.get("cache_creation_input_tokens", 0)
            cache_read = usage.get("cache_read_input_tokens", 0)
            out = usage.get("output_tokens", 0)
            context_this_call = inp + cache_create + cache_read

            if context_this_call > 0:
                if context_this_call > latest_input and latest_input > 0:
                    pending_output = 0  # previous outputs absorbed
                latest_input = context_this_call

            if out > 0:
                pending_output += out

            total_output += out
            assistant_count += 1
            last_model = msg.get("model", last_model)

            # Detect compaction drop
            if compaction_count > 0 and pre_compaction_total > 0 and latest_input < pre_compaction_total:
                last_compaction_drop = pre_compaction_total - latest_input

    return {
        "latest_input_tokens": latest_input,
        "pending_output_tokens": pending_output,
        "estimated_fill": latest_input + pending_output,
        "total_output_tokens": total_output,
        "assistant_count": assistant_count,
        "session_id": session_id,
        "last_model": last_model,
        "last_mtime": transcript_path.stat().st_mtime,
        "compaction_count": compaction_count,
        "last_compaction_drop": last_compaction_drop,
    }


def read_latest_usage_fast(transcript_path: Path) -> tuple[int, str, dict]:
    """Fast path: read only the last portion of the file.

    Returns (estimated_context_fill, model, extras).

    The context fill estimate includes:
    - The API-reported input tokens (input + cache_creation + cache_read)
    - Pending output tokens from the current turn that haven't been echoed
      back as input yet (these ARE in the context window but only appear
      in input_tokens on the NEXT call)

    extras dict contains:
        api_input: raw API input total (what we used to report)
        pending_output: output tokens in current turn not yet in input count
        compactions: number of compaction boundaries seen in tail
        last_compaction_drop: token drop at most recent compaction
    """
    file_size = transcript_path.stat().st_size
    read_size = min(file_size, 500_000)  # read more to catch compaction boundaries

    latest_input = 0
    model = "unknown"
    pending_output = 0  # output tokens since last end_turn or compaction
    compactions_in_tail = 0
    last_compaction_drop = 0
    pre_compaction_total = 0

    with open(transcript_path, "r") as f:
        if file_size > read_size:
            f.seek(file_size - read_size)
            f.readline()  # skip partial line

        for line in f:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue

            # Track compaction boundaries
            if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
                compactions_in_tail += 1
                pre_compaction_total = latest_input
                pending_output = 0  # compaction resets the turn
                continue

            if d.get("type") != "assistant":
                continue

            msg = d.get("message", {})
            usage = msg.get("usage", {})

            inp = usage.get("input_tokens", 0)
            cache_create = usage.get("cache_creation_input_tokens", 0)
            cache_read = usage.get("cache_read_input_tokens", 0)
            out = usage.get("output_tokens", 0)
            context_this_call = inp + cache_create + cache_read

            if context_this_call > 0:
                # If this call's input jumped, it absorbed previous outputs
                if context_this_call > latest_input and latest_input > 0:
                    pending_output = 0  # outputs were absorbed into this input
                latest_input = context_this_call
                model = msg.get("model", model)

            # Accumulate output tokens within the current turn
            # These are in the context window but not yet reflected in input_tokens
            stop_reason = msg.get("stop_reason")
            if out > 0:
                pending_output += out
            if stop_reason == "end_turn":
                # Turn completed — next call's input_tokens will include these
                # but we still track them until we see that next call
                pass

            # Detect compaction drop
            if compactions_in_tail > 0 and pre_compaction_total > 0 and latest_input < pre_compaction_total:
                last_compaction_drop = pre_compaction_total - latest_input

    # The estimated fill = API-reported input + pending output not yet in input
    # This is conservative: some pending output may have been absorbed
    estimated_fill = latest_input + pending_output

    extras = {
        "api_input": latest_input,
        "pending_output": pending_output,
        "compactions": compactions_in_tail,
        "last_compaction_drop": last_compaction_drop,
    }

    return estimated_fill, model, extras


# ---------------------------------------------------------------------------
# Alert delivery
# ---------------------------------------------------------------------------

def send_relay_alert(alert_name: str, severity: str, message: str,
                     fill_pct: float, tokens: int, context_window: int) -> bool:
    """Send an alert via the Janus relay system.

    Writes a JSON file to the relay directory on Janus. The relay watcher
    (running inside Claude Code) picks it up and injects it as a
    system-reminder.
    """
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    filename = f"apollo-{alert_name}-{ts}.json"

    payload = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "via": "apollo-context-monitor",
        "severity": severity,
        "message": (
            f"⚠️ APOLLO CONTEXT ALERT [{severity.upper()}]: {message}\n"
            f"Fill: {fill_pct:.1f}% ({tokens:,} / {context_window:,} tokens)"
        ),
        "data": {
            "alert_name": alert_name,
            "fill_pct": round(fill_pct, 1),
            "tokens": tokens,
            "context_window": context_window,
        },
    }

    payload_json = json.dumps(payload)

    try:
        # Write to Janus relay directory via SSH
        cmd = (
            f"ssh -o ConnectTimeout=5 -o StrictHostKeyChecking=no {JANUS_HOST} "
            f"\"mkdir -p {RELAY_DIR} && cat > {RELAY_DIR}/{filename}\""
        )
        proc = subprocess.run(
            cmd, shell=True, input=payload_json,
            capture_output=True, text=True, timeout=10
        )
        if proc.returncode == 0:
            return True
        else:
            print(f"{C.RED}  relay send failed: {proc.stderr.strip()}{C.RESET}")
            return False
    except (subprocess.TimeoutExpired, Exception) as e:
        print(f"{C.RED}  relay send error: {e}{C.RESET}")
        return False


def write_signal(alert_name: str, severity: str, message: str,
                  fill_pct: float, tokens: int, context_window: int,
                  compactions: int = 0) -> None:
    """Write a JSONL signal for the hook to pick up on next prompt."""
    signal_file = SB_BASE / ".state" / "apollo_signal.jsonl"
    signal_file.parent.mkdir(parents=True, exist_ok=True)
    signal = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "source": "Apollo",
        "level": severity.upper(),
        "message": message,
        "context_pct": round(fill_pct, 1),
        "tokens": tokens,
        "context_window": context_window,
        "alert_name": alert_name,
        "compactions": compactions,
        "action": {
            "info": "pacing check",
            "warning": "conserve context — avoid large reads",
            "urgent": "begin shutdown prep — delegate and wrap up",
            "critical": "SHUTDOWN NOW — checkpoint and dream",
        }.get(severity, ""),
    }
    try:
        with open(signal_file, "a") as f:
            f.write(json.dumps(signal) + "\n")
    except Exception:
        pass


def send_macos_notification(title: str, message: str, severity: str) -> None:
    """Send a macOS notification via osascript."""
    sound = "Basso" if severity in ("urgent", "critical") else "Tink"
    escaped_msg = message.replace('"', '\\"').replace("'", "'")
    escaped_title = title.replace('"', '\\"')
    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{escaped_msg}" with title "{escaped_title}" sound name "{sound}"'],
            capture_output=True, timeout=5
        )
    except Exception:
        pass


def fire_rehydration() -> bool:
    """Pre-emptively capture rehydration before context is lost."""
    rehydrate_script = SB_BASE / "bin" / "sb_session_rehydrate.py"
    if not rehydrate_script.exists():
        print(f"{C.RED}  rehydration script not found: {rehydrate_script}{C.RESET}")
        return False

    try:
        proc = subprocess.run(
            [sys.executable, str(rehydrate_script)],
            capture_output=True, text=True, timeout=60,
            cwd=str(SB_BASE)
        )
        if proc.returncode == 0:
            print(f"{C.GREEN}  rehydration capture fired successfully{C.RESET}")
            return True
        else:
            print(f"{C.YELLOW}  rehydration returned {proc.returncode}: {proc.stderr.strip()[:200]}{C.RESET}")
            return False
    except subprocess.TimeoutExpired:
        print(f"{C.YELLOW}  rehydration timed out{C.RESET}")
        return False
    except Exception as e:
        print(f"{C.RED}  rehydration error: {e}{C.RESET}")
        return False


# ---------------------------------------------------------------------------
# Context bar visualization
# ---------------------------------------------------------------------------

def context_bar(fill_pct: float, width: int = 40) -> str:
    """Render a terminal context bar like [████████████░░░░░░░░] 62%."""
    filled = int(width * fill_pct / 100)
    empty = width - filled

    if fill_pct >= 90:
        color = C.RED
    elif fill_pct >= 75:
        color = C.ORANGE
    elif fill_pct >= 60:
        color = C.YELLOW
    else:
        color = C.GREEN

    bar = f"{color}[{'█' * filled}{'░' * empty}]{C.RESET} {fill_pct:.1f}%"
    return bar


# ---------------------------------------------------------------------------
# Status command
# ---------------------------------------------------------------------------

def cmd_status(args: argparse.Namespace) -> None:
    """Show current session stats."""
    transcript = find_active_session(args.session)
    if not transcript:
        print(f"{C.RED}No active session found in {CLAUDE_PROJECT_DIR}{C.RESET}")
        sys.exit(1)

    stats = read_session_stats(transcript)
    estimated_fill = stats["estimated_fill"]
    api_input = stats["latest_input_tokens"]
    pending = stats["pending_output_tokens"]
    fill_pct = estimated_fill / args.context_window * 100
    api_pct = api_input / args.context_window * 100

    print(f"\n{C.BOLD}Apollo Context Monitor — Session Status{C.RESET}")
    print(f"{'─' * 50}")
    print(f"  Session:    {stats['session_id']}")
    print(f"  Model:      {stats['last_model']}")
    print(f"  Exchanges:  {stats['assistant_count']}")
    print(f"  Context:    {context_bar(fill_pct)}")
    print(f"  Estimated:  {estimated_fill:,} / {args.context_window:,} tokens")
    if pending > 0:
        print(f"    API input:      {api_input:,} ({api_pct:.1f}%)")
        print(f"    Pending output: +{pending:,} (in window, not yet in input)")
    print(f"  Output:     {stats['total_output_tokens']:,} tokens (cumulative)")
    print(f"  Transcript: {transcript.stat().st_size / 1_000_000:.1f} MB")
    print(f"  Last write: {datetime.fromtimestamp(stats['last_mtime']).strftime('%H:%M:%S')}")

    # Compaction info
    if stats["compaction_count"] > 0:
        print(f"  Compactions: {stats['compaction_count']} (sawtooth pattern)")
        if stats["last_compaction_drop"] > 0:
            print(f"  Last drop:   {stats['last_compaction_drop']:,} tokens freed")
    print()

    # Show threshold status
    print(f"  {C.BOLD}Thresholds:{C.RESET}")
    for threshold, (name, severity, msg) in sorted(DEFAULT_THRESHOLDS.items()):
        pct = threshold * 100
        hit = "✓" if fill_pct >= pct else " "
        color = SEVERITY_COLOR.get(severity, C.RESET)
        print(f"    {color}[{hit}] {pct:.0f}% — {name} ({severity}){C.RESET}")
    print()


# ---------------------------------------------------------------------------
# Test alert command
# ---------------------------------------------------------------------------

def cmd_test_alert(args: argparse.Namespace) -> None:
    """Send a test alert through the relay system."""
    print(f"{C.CYAN}Sending test alert via relay...{C.RESET}")
    ok = send_relay_alert(
        "test", "info",
        "This is a test alert from Apollo Context Monitor.",
        42.0, 84_000, args.context_window
    )
    if ok:
        print(f"{C.GREEN}Test alert sent. Check relay watcher output.{C.RESET}")
    else:
        print(f"{C.RED}Test alert failed. Is Janus reachable?{C.RESET}")

    send_macos_notification(
        "Apollo Test",
        "Test notification from Apollo Context Monitor",
        "info"
    )
    print(f"{C.GREEN}macOS notification sent.{C.RESET}")


# ---------------------------------------------------------------------------
# Monitor loop
# ---------------------------------------------------------------------------

def cmd_monitor(args: argparse.Namespace) -> None:
    """Main monitoring loop."""
    transcript = find_active_session(args.session)
    if not transcript:
        print(f"{C.RED}No active session found in {CLAUDE_PROJECT_DIR}{C.RESET}")
        sys.exit(1)

    session_id = transcript.stem
    context_window = args.context_window
    poll_interval = args.poll_interval

    # Track which thresholds have been alerted (don't spam)
    alerted: set[str] = set()
    rehydration_fired = False
    last_mtime = 0.0
    last_fill_pct = 0.0

    print(f"\n{C.BOLD}{C.CYAN}Apollo Context Monitor{C.RESET}")
    print(f"{'─' * 50}")
    print(f"  Session:  {session_id}")
    print(f"  Window:   {context_window:,} tokens")
    print(f"  Poll:     every {poll_interval}s")
    print(f"  Thresholds: {', '.join(f'{t*100:.0f}%' for t in sorted(DEFAULT_THRESHOLDS))}")
    print(f"  Relay:    {JANUS_HOST}:{RELAY_DIR}")
    print(f"{'─' * 50}")
    print(f"  {C.GRAY}Ctrl+C to stop{C.RESET}\n")

    while True:
        try:
            # Check if transcript still exists and is being written to
            if not transcript.exists():
                print(f"\n{C.YELLOW}Transcript gone. Looking for new active session...{C.RESET}")
                new_transcript = find_active_session()
                if new_transcript and new_transcript != transcript:
                    transcript = new_transcript
                    session_id = transcript.stem
                    alerted.clear()
                    rehydration_fired = False
                    print(f"{C.GREEN}Switched to session: {session_id}{C.RESET}")
                else:
                    time.sleep(poll_interval)
                    continue

            current_mtime = transcript.stat().st_mtime

            # Also check if a newer session has started
            newest = find_active_session()
            if newest and newest != transcript and newest.stat().st_mtime > current_mtime:
                print(f"\n{C.CYAN}New session detected: {newest.stem}{C.RESET}")
                transcript = newest
                session_id = transcript.stem
                alerted.clear()
                rehydration_fired = False
                current_mtime = transcript.stat().st_mtime

            # Only re-read if file has changed
            if current_mtime == last_mtime:
                time.sleep(poll_interval)
                continue

            last_mtime = current_mtime

            # Fast read: only parse tail of file
            estimated, model, extras = read_latest_usage_fast(transcript)
            if estimated == 0:
                time.sleep(poll_interval)
                continue

            fill_pct = estimated / context_window * 100
            now = datetime.now().strftime("%H:%M:%S")

            # Print status line with pending output indicator
            bar = context_bar(fill_pct, width=30)
            delta = fill_pct - last_fill_pct
            delta_str = f" (+{delta:.1f})" if delta > 0 else ""
            pending = extras.get("pending_output", 0)
            pending_str = f" {C.GRAY}(+{pending:,} pending){C.RESET}" if pending > 500 else ""
            print(f"  {C.GRAY}{now}{C.RESET}  {bar}{delta_str}  {C.GRAY}{estimated:,} tok{C.RESET}{pending_str}")

            last_fill_pct = fill_pct

            # Check thresholds
            for threshold, (alert_name, severity, message) in sorted(DEFAULT_THRESHOLDS.items()):
                if fill_pct >= threshold * 100 and alert_name not in alerted:
                    alerted.add(alert_name)
                    color = SEVERITY_COLOR.get(severity, C.RESET)

                    print(f"\n  {color}{C.BOLD}{'━' * 50}")
                    print(f"  ALERT: {alert_name} ({severity})")
                    print(f"  {message}")
                    print(f"  {'━' * 50}{C.RESET}\n")

                    # Write signal for hook injection on next prompt
                    write_signal(alert_name, severity, message,
                                 fill_pct, estimated, context_window)

                    # Send relay alert into the Claude Code session
                    send_relay_alert(alert_name, severity, message,
                                     fill_pct, estimated, context_window)

                    # macOS notification for Josh
                    send_macos_notification(
                        f"Apollo: {severity.upper()}",
                        f"Context at {fill_pct:.0f}% — {message}",
                        severity
                    )

                    # Fire rehydration at 75%+ (before autocompact at ~83%)
                    if fill_pct >= 75 and not rehydration_fired:
                        print(f"\n  {C.ORANGE}Firing pre-emptive rehydration capture...{C.RESET}")
                        rehydration_fired = fire_rehydration()

            time.sleep(poll_interval)

        except KeyboardInterrupt:
            print(f"\n{C.CYAN}Apollo signing off. Final status:{C.RESET}")
            print(f"  {context_bar(last_fill_pct)}")
            print(f"  Alerts fired: {', '.join(sorted(alerted)) or 'none'}")
            print(f"  Rehydration: {'fired' if rehydration_fired else 'not needed'}")
            break


# ---------------------------------------------------------------------------
# Accountability audit — stated intentions vs actual actions
# ---------------------------------------------------------------------------

# Patterns that indicate the model is stating an intention to act
INTENTION_PATTERNS = [
    # "Let me X" / "I'll X" / "I'm going to X"
    r"(?i)\blet me\s+(read|write|edit|create|run|search|check|update|fix|add|remove|delete|install|commit|push)\b",
    r"(?i)\bi'?ll\s+(read|write|edit|create|run|search|check|update|fix|add|remove|delete|install|commit|push)\b",
    r"(?i)\bi'?m going to\s+(read|write|edit|create|run|search|check|update|fix|add|remove|delete|install|commit|push)\b",
    r"(?i)\bnow (?:let me|I'?ll)\s+\w+",
    # "First/Next/Then I'll..."
    r"(?i)\b(?:first|next|then)\s+(?:let me|I'?ll)\s+\w+",
]

# Map intention verbs to tool types that would satisfy them
INTENTION_TOOL_MAP = {
    "read":    {"Read", "Bash"},
    "write":   {"Write", "Edit"},
    "edit":    {"Edit"},
    "create":  {"Write"},
    "run":     {"Bash"},
    "search":  {"Grep", "Glob", "Bash"},
    "check":   {"Read", "Bash", "Grep"},
    "update":  {"Edit", "Write"},
    "fix":     {"Edit"},
    "add":     {"Edit", "Write"},
    "remove":  {"Edit", "Bash"},
    "delete":  {"Edit", "Bash"},
    "install": {"Bash"},
    "commit":  {"Bash"},
    "push":    {"Bash"},
}


def extract_intentions(text: str) -> list[dict]:
    """Extract stated intentions from assistant message text."""
    intentions = []
    for pattern in INTENTION_PATTERNS:
        for match in re.finditer(pattern, text):
            span = match.group(0)
            # Extract the verb
            for verb in INTENTION_TOOL_MAP:
                if verb in span.lower():
                    intentions.append({
                        "text": span.strip(),
                        "verb": verb,
                        "expected_tools": INTENTION_TOOL_MAP[verb],
                    })
                    break
    return intentions


def extract_tool_calls(message_data: dict) -> list[str]:
    """Extract tool names from an assistant message's content blocks."""
    tools_used = []
    content = message_data.get("message", {}).get("content", [])
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tools_used.append(block.get("name", "unknown"))
    return tools_used


def _group_by_exchange(messages: list[dict]) -> list[list[dict]]:
    """Group assistant messages into exchanges (delimited by end_turn).

    An exchange is all assistant messages from one user prompt until the
    model returns control (stop_reason == 'end_turn'). This is the right
    unit for accountability: the model states intentions and acts within
    one exchange, and we assess once it's done — not mid-flow.
    """
    exchanges: list[list[dict]] = []
    current: list[dict] = []

    for msg in messages:
        current.append(msg)
        stop_reason = msg.get("message", {}).get("stop_reason")
        if stop_reason == "end_turn":
            exchanges.append(current)
            current = []

    # Partial exchange at end (model hasn't yielded yet — skip assessment)
    # We don't audit incomplete exchanges.
    return exchanges


def cmd_audit(args: argparse.Namespace) -> None:
    """Audit stated intentions vs actual tool calls in a session.

    Groups messages into exchanges (delimited by end_turn) and assesses
    each complete exchange as a unit. This avoids false positives from
    mid-flow assessments — the model might say "let me read X" and then
    do it three tool calls later in the same exchange.
    """
    transcript = find_active_session(args.session)
    if not transcript:
        print(f"{C.RED}No active session found in {CLAUDE_PROJECT_DIR}{C.RESET}")
        sys.exit(1)

    print(f"\n{C.BOLD}Apollo Accountability Audit{C.RESET}")
    print(f"{'─' * 60}")
    print(f"  Session: {transcript.stem}")
    print()

    # Parse assistant messages from transcript
    messages = []
    with open(transcript, "r") as f:
        for line in f:
            try:
                d = json.loads(line)
                if d.get("type") == "assistant":
                    messages.append(d)
            except json.JSONDecodeError:
                continue

    # Group into exchanges (wait until model returns control)
    exchanges = _group_by_exchange(messages)

    gaps = []
    fulfilled = 0
    total_intentions = 0

    for exchange in exchanges:
        # Collect ALL text and ALL tool calls across the entire exchange
        all_text_parts: list[str] = []
        all_tools: set[str] = set()

        for msg in exchange:
            content = msg.get("message", {}).get("content", [])
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            all_text_parts.append(block.get("text", ""))
                        elif block.get("type") == "tool_use":
                            all_tools.add(block.get("name", "unknown"))
            elif isinstance(content, str):
                all_text_parts.append(content)

        full_text = " ".join(all_text_parts)
        intentions = extract_intentions(full_text)
        if not intentions:
            continue

        total_intentions += len(intentions)

        for intent in intentions:
            expected = intent["expected_tools"]
            if all_tools & expected:
                fulfilled += 1
            else:
                gaps.append({
                    "stated": intent["text"],
                    "verb": intent["verb"],
                    "expected_tools": sorted(expected),
                    "tools_found": sorted(all_tools) if all_tools else ["none"],
                    "exchange_size": len(exchange),
                })

    # Report
    if total_intentions == 0:
        print(f"  {C.GRAY}No stated intentions found to audit.{C.RESET}")
        return

    fulfillment_rate = fulfilled / total_intentions * 100

    if fulfillment_rate >= 90:
        color = C.GREEN
    elif fulfillment_rate >= 70:
        color = C.YELLOW
    else:
        color = C.RED

    print(f"  Stated intentions:  {total_intentions}")
    print(f"  Fulfilled:          {fulfilled}")
    print(f"  Gaps:               {len(gaps)}")
    print(f"  Fulfillment rate:   {color}{fulfillment_rate:.0f}%{C.RESET}")
    print()

    if gaps:
        print(f"  {C.BOLD}Unfulfilled Intentions:{C.RESET}")
        # Show last 20 gaps (most recent are most relevant)
        for gap in gaps[-20:]:
            print(f"    {C.YELLOW}• \"{gap['stated']}\"{C.RESET}")
            print(f"      Expected: {', '.join(gap['expected_tools'])}  |  Found: {', '.join(gap['tools_found'])}  |  Exchange: {gap.get('exchange_size', '?')} msgs")
        if len(gaps) > 20:
            print(f"    {C.GRAY}... and {len(gaps) - 20} more{C.RESET}")
    else:
        print(f"  {C.GREEN}All stated intentions were followed through.{C.RESET}")

    print()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Apollo Context Monitor — watches Claude Code sessions"
    )
    parser.add_argument("--status", action="store_true",
                        help="Show current session stats and exit")
    parser.add_argument("--test-alert", action="store_true",
                        help="Send a test alert via relay and exit")
    parser.add_argument("--audit", action="store_true",
                        help="Audit stated intentions vs actual actions and exit")
    parser.add_argument("--session", type=str, default=None,
                        help="Monitor a specific session UUID")
    parser.add_argument("--context-window", type=int, default=DEFAULT_CONTEXT_WINDOW,
                        help=f"Context window size in tokens (default: {DEFAULT_CONTEXT_WINDOW:,})")
    parser.add_argument("--poll-interval", type=int, default=DEFAULT_POLL_INTERVAL,
                        help=f"Seconds between polls (default: {DEFAULT_POLL_INTERVAL})")

    args = parser.parse_args()

    if args.status:
        cmd_status(args)
    elif args.test_alert:
        cmd_test_alert(args)
    elif args.audit:
        cmd_audit(args)
    else:
        cmd_monitor(args)


if __name__ == "__main__":
    main()
