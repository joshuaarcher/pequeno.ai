#!/usr/bin/env python3
"""Client library for the Continuity Daemon.

Import and use from any Second Brain tool:

    from sb_memory_client import memory_log, memory_context, memory_close

All functions return None on failure (daemon down, network error, etc.)
so callers never crash due to the daemon being unavailable.

Also usable as CLI:
    python3 bin/sb_memory_client.py health
    python3 bin/sb_memory_client.py context
    python3 bin/sb_memory_client.py log --modality telegram --topic foo --action update --summary "..."
    python3 bin/sb_memory_client.py close --topic foo
    python3 bin/sb_memory_client.py history --days 7

Stdlib only.
Category: library
"""

import json
import os
import sys
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


_DEFAULT_PORT = 7437
_TIMEOUT = 5  # seconds
_BASE = Path(os.environ.get("SB_BASE", Path.home() / "AI-Second-Brain"))
_STATE_DIR = _BASE / ".state"


# ---------------------------------------------------------------------------
# Watchdog config + runtime state helpers
# ---------------------------------------------------------------------------

def _load_watchdog_config():
    """Load watchdog_config.json. Returns dict or defaults."""
    cfg_path = _BASE / "Governance" / "Config" / "watchdog_config.json"
    try:
        if cfg_path.exists():
            with open(cfg_path, "r", encoding="utf-8") as f:
                return json.load(f)
    except (json.JSONDecodeError, OSError):
        pass
    return {"version": "1.0", "resources": {}}


def _resource_config(resource_name):
    """Get policy config for a specific resource. Returns dict with defaults."""
    cfg = _load_watchdog_config()
    defaults = {
        "enabled": True,
        "buffer_max": 500,
        "buffer_ttl_hours": 48,
    }
    res = cfg.get("resources", {}).get(resource_name, {})
    for k, v in defaults.items():
        res.setdefault(k, v)
    return res


_state_lock = threading.Lock()


def _load_runtime_state():
    """Load runtime state from .state/watchdog.json."""
    state_path = _STATE_DIR / "watchdog.json"
    try:
        if state_path.exists():
            with open(state_path, "r", encoding="utf-8") as f:
                return json.load(f)
    except (json.JSONDecodeError, OSError):
        pass
    return {"resources": {}}


def _save_runtime_state(state):
    """Atomically write runtime state."""
    _STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_path = _STATE_DIR / "watchdog.json"
    tmp = state_path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write("\n")
    tmp.replace(state_path)


def _get_mode(resource_name):
    """Get current runtime mode for a resource ('live' or 'buffer')."""
    state = _load_runtime_state()
    return state.get("resources", {}).get(resource_name, {}).get("mode", "live")


def _set_mode(resource_name, mode, **extra):
    """Update runtime mode for a resource. Thread-safe."""
    with _state_lock:
        state = _load_runtime_state()
        resources = state.setdefault("resources", {})
        res = resources.setdefault(resource_name, {})
        old_mode = res.get("mode", "live")
        res["mode"] = mode
        if mode == "buffer" and old_mode != "buffer":
            res["buffered_since"] = datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        elif mode == "live" and old_mode == "buffer":
            res["buffered_since"] = None
            res["last_healthy"] = datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        for k, v in extra.items():
            res[k] = v
        state["last_check"] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        _save_runtime_state(state)


# ---------------------------------------------------------------------------
# MemoryBuffer — disk-persistent FIFO for failed requests
# ---------------------------------------------------------------------------

class MemoryBuffer:
    """Disk-persistent FIFO buffer for failed daemon requests.

    Thread-safe. One instance per resource. Buffer file is JSONL.
    Each line: {"method": "...", "path": "...", "data": {...},
               "buffered_at": "..."}
    """

    def __init__(self, resource_name, buffer_path=None):
        self._resource = resource_name
        self._lock = threading.Lock()
        if buffer_path:
            self._path = Path(buffer_path)
        else:
            self._path = _STATE_DIR / f"{resource_name}_buffer.jsonl"

    def enqueue(self, method, path, data=None):
        """Add a failed request to the buffer. Returns True if buffered."""
        cfg = _resource_config(self._resource)
        entry = {
            "method": method,
            "path": path,
            "data": data,
            "buffered_at": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        }
        with self._lock:
            count = self._count()
            max_entries = cfg.get("buffer_max", 500)
            if count >= max_entries:
                self._evict_oldest(count - max_entries + 1)
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        print(
            f"[{self._resource}] buffered {method} {path} "
            f"({self._count()} in queue)",
            file=sys.stderr,
        )
        return True

    def drain(self, request_fn):
        """Replay buffered entries via request_fn(method, path, data).

        Stops on first failure. Returns (sent_count, remaining_count).
        """
        if not self._path.exists():
            return 0, 0
        with self._lock:
            entries = self._load_all()
            if not entries:
                return 0, 0
            # Prune expired
            cfg = _resource_config(self._resource)
            ttl_hours = cfg.get("buffer_ttl_hours", 48)
            cutoff = datetime.now(timezone.utc) - timedelta(hours=ttl_hours)
            valid = []
            pruned = 0
            for e in entries:
                try:
                    ts = datetime.fromisoformat(
                        e["buffered_at"].replace("Z", "+00:00")
                    )
                    if ts < cutoff:
                        pruned += 1
                        continue
                except (KeyError, ValueError):
                    pruned += 1
                    continue
                valid.append(e)
            if pruned:
                print(
                    f"[{self._resource}] pruned {pruned} expired entries",
                    file=sys.stderr,
                )
            # Replay in order
            sent = 0
            remaining = []
            for i, e in enumerate(valid):
                result = request_fn(e["method"], e["path"], e.get("data"))
                if result is not None:
                    sent += 1
                else:
                    remaining = valid[i:]
                    break
            self._write_all(remaining)
            if sent:
                print(
                    f"[{self._resource}] drained {sent}, "
                    f"{len(remaining)} remaining",
                    file=sys.stderr,
                )
            return sent, len(remaining)

    def pending_count(self):
        """Return number of entries in buffer."""
        if not self._path.exists():
            return 0
        with self._lock:
            return self._count()

    def status(self):
        """Return buffer status dict."""
        with self._lock:
            entries = self._load_all()
        cfg = _resource_config(self._resource)
        return {
            "resource": self._resource,
            "mode": _get_mode(self._resource),
            "enabled": cfg.get("enabled", True),
            "pending": len(entries),
            "max": cfg.get("buffer_max", 500),
            "ttl_hours": cfg.get("buffer_ttl_hours", 48),
            "oldest": entries[0]["buffered_at"] if entries else None,
            "newest": entries[-1]["buffered_at"] if entries else None,
            "buffer_file": str(self._path),
        }

    # --- internal helpers ---

    def _count(self):
        if not self._path.exists():
            return 0
        count = 0
        with open(self._path, "r", encoding="utf-8") as f:
            for _ in f:
                count += 1
        return count

    def _load_all(self):
        if not self._path.exists():
            return []
        entries = []
        with open(self._path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        return entries

    def _write_all(self, entries):
        """Atomically rewrite buffer file."""
        tmp = self._path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        tmp.replace(self._path)

    def _evict_oldest(self, n):
        entries = self._load_all()
        if n >= len(entries):
            entries = []
        else:
            entries = entries[n:]
        self._write_all(entries)


# Lazy singletons
_memory_buffer = None
_outbound_buffer = None


def _get_memory_buffer():
    global _memory_buffer
    if _memory_buffer is None:
        _memory_buffer = MemoryBuffer("memory_daemon")
    return _memory_buffer


def _get_outbound_buffer():
    global _outbound_buffer
    if _outbound_buffer is None:
        _outbound_buffer = MemoryBuffer("outbound_scheduler")
    return _outbound_buffer


def _daemon_url():
    """Resolve daemon URL from SB_MEMORY_HOST env, sb_paths.json, or default."""
    # Environment override (useful for remote nodes like Janus)
    env_host = os.environ.get("SB_MEMORY_HOST")
    if env_host:
        return env_host if env_host.startswith("http") else f"http://{env_host}"
    base = Path(os.environ.get("SB_BASE", Path.home() / "AI-Second-Brain"))
    paths_file = base / "Governance" / "Config" / "sb_paths.json"
    host = "127.0.0.1"
    port = _DEFAULT_PORT
    try:
        if paths_file.exists():
            with open(paths_file, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            mem = cfg.get("memory", {})
            h = mem.get("daemon_host")
            if h:
                host = h
            p = mem.get("daemon_port")
            if p:
                port = int(p)
    except (json.JSONDecodeError, OSError, ValueError):
        pass
    return f"http://{host}:{port}"


def _request_raw(method, path, data=None):
    """Raw HTTP request to daemon — no buffer logic. Used by drain."""
    url = _daemon_url() + path
    body = None
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=body, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        resp = urlopen(req, timeout=_TIMEOUT)
        return json.loads(resp.read().decode("utf-8"))
    except (URLError, OSError, json.JSONDecodeError, ValueError):
        return None


def _request(method, path, data=None):
    """Make an HTTP request to the daemon. Returns parsed JSON or None.

    Auto-detects failures and flips to buffer mode. On recovery, flips
    back to live and drains buffered entries.
    """
    # Hard off: buffer immediately, never connect
    cfg = _resource_config("memory_daemon")
    if not cfg.get("enabled", True):
        if method == "POST" and data is not None:
            _get_memory_buffer().enqueue(method, path, data)
        return None

    url = _daemon_url() + path
    body = None
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=body, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        resp = urlopen(req, timeout=_TIMEOUT)
        result = json.loads(resp.read().decode("utf-8"))
        # Success — recover from buffer mode and/or drain pending entries
        if _get_mode("memory_daemon") == "buffer":
            _set_mode("memory_daemon", "live")
            print(
                "[memory_daemon] -> live (recovered)",
                file=sys.stderr,
            )
        buf = _get_memory_buffer()
        if buf.pending_count() > 0:
            print(
                f"[memory_daemon] draining {buf.pending_count()} buffered",
                file=sys.stderr,
            )
            buf.drain(_request_raw)
        return result
    except (URLError, OSError, json.JSONDecodeError, ValueError) as e:
        print(f"[memory-client] {method} {path}: {e}", file=sys.stderr)
        # Flip to buffer mode and enqueue POSTs
        if _get_mode("memory_daemon") != "buffer":
            _set_mode("memory_daemon", "buffer")
            print(
                f"[memory_daemon] -> buffer (daemon unreachable)",
                file=sys.stderr,
            )
        if method == "POST" and data is not None:
            _get_memory_buffer().enqueue(method, path, data)
        return None


def memory_log(modality, topic, action, summary, details=None, session_id=None):
    """Log an event to the continuity daemon.

    Returns response dict on success, None on failure. Never raises.
    Summaries exceeding 1000 chars overflow into the details field
    to preserve all content without hitting the daemon's validation limit.
    """
    # Daemon enforces 1000-char limit on summary. Rather than truncating
    # (lossy) or chunking (complex), overflow the excess into the details
    # field. The full text is preserved; summary stays scannable.
    # Root cause fix for 5-day logging gap (2026-02-23).
    _SUMMARY_MAX = 1000
    if len(summary) > _SUMMARY_MAX:
        # Find a sentence boundary near the limit for a clean break
        cut = summary[:_SUMMARY_MAX].rfind(". ")
        if cut < _SUMMARY_MAX // 2:
            cut = _SUMMARY_MAX - 3  # no good boundary; hard cut
        else:
            cut += 1  # include the period
        overflow = summary[cut:].strip()
        summary = summary[:cut].rstrip()
        if not summary.endswith("."):
            summary += "..."
        # Merge overflow with any existing details
        if details:
            details = f"{overflow}\n\n{details}"
        else:
            details = overflow
    payload = {
        "modality": modality,
        "topic": topic,
        "action": action,
        "summary": summary,
    }
    if details:
        payload["details"] = details
    if session_id:
        payload["session_id"] = session_id
    return _request("POST", "/event", payload)


def memory_context():
    """Get current context from the daemon.

    Returns context dict on success, None on failure. Never raises.
    """
    return _request("GET", "/context")


def memory_history(days=7):
    """Get historical events from the daemon.

    Returns history dict on success, None on failure. Never raises.
    """
    return _request("GET", f"/history?days={days}")


def memory_close(topic):
    """Close a thread by topic slug.

    Returns response dict on success, None on failure. Never raises.
    """
    return _request("POST", "/thread/close", {"topic": topic})


def memory_health():
    """Check daemon health.

    Returns health dict on success, None on failure. Never raises.
    """
    return _request("GET", "/health")


def is_daemon_running():
    """Quick check if the daemon is responsive."""
    result = memory_health()
    return result is not None and result.get("status") == "ok"


# ---------------------------------------------------------------------------
# Outbound scheduler client
# ---------------------------------------------------------------------------

_DEFAULT_OUTBOUND_PORT = 7438


def _outbound_url():
    """Resolve outbound scheduler URL."""
    env_host = os.environ.get("SB_OUTBOUND_HOST")
    if env_host:
        return env_host if env_host.startswith("http") else f"http://{env_host}"
    base = Path(os.environ.get("SB_BASE", Path.home() / "AI-Second-Brain"))
    paths_file = base / "Governance" / "Config" / "sb_paths.json"
    host = "127.0.0.1"
    port = _DEFAULT_OUTBOUND_PORT
    try:
        if paths_file.exists():
            with open(paths_file, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            out = cfg.get("outbound", {})
            h = out.get("scheduler_host")
            if h:
                host = h
            p = out.get("scheduler_port")
            if p:
                port = int(p)
    except (json.JSONDecodeError, OSError, ValueError):
        pass
    return f"http://{host}:{port}"


def _outbound_request_raw(method, path, data=None):
    """Raw HTTP request to outbound scheduler — no buffer logic. Used by drain."""
    url = _outbound_url() + path
    body = None
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=body, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        resp = urlopen(req, timeout=_TIMEOUT)
        return json.loads(resp.read().decode("utf-8"))
    except (URLError, OSError, json.JSONDecodeError, ValueError):
        return None


def _outbound_request(method, path, data=None):
    """Make an HTTP request to the outbound scheduler.

    Auto-detects failures and flips to buffer mode. On recovery, flips
    back to live and drains buffered entries.
    """
    # Hard off: buffer immediately, never connect
    cfg = _resource_config("outbound_scheduler")
    if not cfg.get("enabled", True):
        if method == "POST" and data is not None:
            _get_outbound_buffer().enqueue(method, path, data)
        return None

    url = _outbound_url() + path
    body = None
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=body, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        resp = urlopen(req, timeout=_TIMEOUT)
        result = json.loads(resp.read().decode("utf-8"))
        # Success — recover from buffer mode and/or drain pending entries
        if _get_mode("outbound_scheduler") == "buffer":
            _set_mode("outbound_scheduler", "live")
            print(
                "[outbound_scheduler] -> live (recovered)",
                file=sys.stderr,
            )
        buf = _get_outbound_buffer()
        if buf.pending_count() > 0:
            print(
                f"[outbound_scheduler] draining {buf.pending_count()} buffered",
                file=sys.stderr,
            )
            buf.drain(_outbound_request_raw)
        return result
    except (URLError, OSError, json.JSONDecodeError, ValueError) as e:
        print(f"[outbound-client] {method} {path}: {e}", file=sys.stderr)
        # Flip to buffer mode and enqueue POSTs
        if _get_mode("outbound_scheduler") != "buffer":
            _set_mode("outbound_scheduler", "buffer")
            print(
                f"[outbound_scheduler] -> buffer (scheduler unreachable)",
                file=sys.stderr,
            )
        if method == "POST" and data is not None:
            _get_outbound_buffer().enqueue(method, path, data)
        return None


def schedule_message(message, send_at, source="api", topic=None, recurring=None):
    """Schedule a Telegram message for future delivery.

    send_at: ISO 8601 UTC timestamp (e.g. "2026-02-14T05:00:00Z")
    recurring: None, "daily", or "weekly"
    Returns entry dict on success, None on failure.
    """
    payload = {"message": message, "send_at": send_at, "source": source}
    if topic:
        payload["topic"] = topic
    if recurring:
        payload["recurring"] = recurring
    return _outbound_request("POST", "/schedule", payload)


def send_now(message):
    """Send a Telegram message immediately. Returns dict or None."""
    return _outbound_request("POST", "/send-now", {"message": message})


def schedule_pending():
    """Get pending scheduled messages. Returns dict or None."""
    return _outbound_request("GET", "/pending")


def schedule_cancel(sched_id):
    """Cancel a pending scheduled message. Returns dict or None."""
    return _outbound_request("POST", "/cancel", {"id": sched_id})


def outbound_health():
    """Check outbound scheduler health. Returns dict or None."""
    return _outbound_request("GET", "/health")


# ---------------------------------------------------------------------------
# CLI interface for shell scripts
# ---------------------------------------------------------------------------

def _cli():
    import argparse
    ap = argparse.ArgumentParser(
        description="Continuity Daemon client",
        prog="sb_memory_client.py",
    )
    sub = ap.add_subparsers(dest="cmd")

    # health
    sub.add_parser("health", help="Check daemon health")

    # context
    sub.add_parser("context", help="Get current context")

    # history
    hist_p = sub.add_parser("history", help="Get event history")
    hist_p.add_argument("--days", type=int, default=7, help="Days of history (default 7)")

    # log
    log_p = sub.add_parser("log", help="Log an event")
    log_p.add_argument("--modality", required=True, help="Source modality")
    log_p.add_argument("--topic", required=True, help="Topic slug")
    log_p.add_argument("--action", required=True, help="Action type")
    log_p.add_argument("--summary", required=True, help="Event summary")
    log_p.add_argument("--session-id", default=None, help="Optional session ID")

    # close
    close_p = sub.add_parser("close", help="Close a thread")
    close_p.add_argument("--topic", required=True, help="Topic slug to close")

    # schedule
    sched_p = sub.add_parser("schedule", help="Schedule a Telegram message")
    sched_p.add_argument("--message", required=True, help="Message text")
    sched_p.add_argument("--at", required=True, help="Send time (ISO 8601 UTC, e.g. 2026-02-14T05:00:00Z)")
    sched_p.add_argument("--source", default="cli", help="Source identifier")
    sched_p.add_argument("--topic", default=None, help="Optional topic")
    sched_p.add_argument("--recurring", default=None, choices=["daily", "weekly"], help="Recurring schedule")

    # send-now
    send_p = sub.add_parser("send", help="Send a Telegram message immediately")
    send_p.add_argument("--message", required=True, help="Message text")

    # pending
    sub.add_parser("pending", help="Show pending scheduled messages")

    # cancel
    cancel_p = sub.add_parser("cancel-schedule", help="Cancel a scheduled message")
    cancel_p.add_argument("--id", required=True, help="Schedule entry ID")

    # outbound-health
    sub.add_parser("outbound-health", help="Check outbound scheduler health")

    # buffer-status
    sub.add_parser("buffer-status", help="Show buffer status for all resources")

    args = ap.parse_args()

    if not args.cmd:
        ap.print_help()
        sys.exit(1)

    result = None
    if args.cmd == "health":
        result = memory_health()
    elif args.cmd == "context":
        result = memory_context()
    elif args.cmd == "history":
        result = memory_history(days=args.days)
    elif args.cmd == "log":
        result = memory_log(
            args.modality, args.topic, args.action, args.summary,
            session_id=args.session_id,
        )
    elif args.cmd == "close":
        result = memory_close(args.topic)
    elif args.cmd == "schedule":
        result = schedule_message(
            args.message, args.at, source=args.source,
            topic=args.topic, recurring=args.recurring,
        )
    elif args.cmd == "send":
        result = send_now(args.message)
    elif args.cmd == "pending":
        result = schedule_pending()
    elif args.cmd == "cancel-schedule":
        result = schedule_cancel(args.id)
    elif args.cmd == "outbound-health":
        result = outbound_health()
    elif args.cmd == "buffer-status":
        mem_buf = _get_memory_buffer().status()
        out_buf = _get_outbound_buffer().status()
        result = {"memory_daemon": mem_buf, "outbound_scheduler": out_buf}

    if result is not None:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print("Error: daemon unreachable or request failed", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    _cli()
