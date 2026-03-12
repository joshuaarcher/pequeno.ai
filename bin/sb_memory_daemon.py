#!/usr/bin/env python3
"""Continuity memory daemon for the Second Brain.

Provides a localhost HTTP API that all conversation modalities can
write to (log events) and read from (get context for session start).

Runs as a KeepAlive launchd daemon. Stdlib only.

Usage:
    python3 bin/sb_memory_daemon.py
    python3 bin/sb_memory_daemon.py --port 7437
    python3 bin/sb_memory_daemon.py --bind 0.0.0.0
"""

import json
import os
import signal
import sys
import threading
import time
from datetime import datetime, timezone, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

BASE = Path(os.environ.get("SB_BASE", Path(__file__).resolve().parent.parent))
STATE = BASE / ".state"

MEMORY_ROOT = BASE / "Governance" / "Memory"
EVENT_LOG = MEMORY_ROOT / "continuity.jsonl"
ACTIVE_THREADS = MEMORY_ROOT / "active_threads.json"
SUMMARIES_DIR = MEMORY_ROOT / "summaries"
ARCHIVE_DIR = MEMORY_ROOT / "archive"

HEALTH_FILE = STATE / "memory_daemon_health.json"
PID_FILE = STATE / "memory_daemon.pid"

DEFAULT_PORT = 7437
MAX_EVENTS_ACTIVE = 1000
OVERLAP_ON_ROTATE = 100
DORMANT_THRESHOLD_HOURS = 48
CLOSED_RETAIN_DAYS = 7
CONTEXT_RECENT_EVENTS = 10
CONTEXT_ACTIVE_THREADS = 5
DECAY_INTERVAL_SECONDS = 900  # 15 minutes
EVENT_MAX_AGE_DAYS = 3  # Prune events older than this from active log

# Defaults — overridden by Governance/Config/sb_paths.json memory section
_DEFAULT_MODALITIES = {
    "claude-code", "forge-client", "telegram", "mercury",
    "orchestrator", "navigator", "forge", "manual",
    "camera", "bridge", "text", "system",
}
_DEFAULT_ACTIONS = {
    "start", "end", "update", "close", "decision", "question", "checkpoint",
    "crossmodel_ack", "crossmodel_send",
    "completed", "error", "capture", "ingest", "log",
}


def _load_validation_sets():
    """Load valid modalities/actions from config, with hardcoded fallback."""
    config_path = BASE / "Governance" / "Config" / "sb_paths.json"
    try:
        with open(config_path) as f:
            cfg = json.load(f).get("memory", {})
        modalities = set(cfg.get("valid_modalities", _DEFAULT_MODALITIES))
        actions = set(cfg.get("valid_actions", _DEFAULT_ACTIONS))
        return modalities, actions
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        return _DEFAULT_MODALITIES, _DEFAULT_ACTIONS


VALID_MODALITIES, VALID_ACTIONS = _load_validation_sets()

_start_time = time.time()
_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Directory and file initialization
# ---------------------------------------------------------------------------

def _ensure_dirs():
    """Create Governance/Memory/ directory structure if missing."""
    for d in (MEMORY_ROOT, SUMMARIES_DIR, ARCHIVE_DIR):
        d.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True)
    if not EVENT_LOG.exists():
        EVENT_LOG.touch()
    if not ACTIVE_THREADS.exists():
        _save_threads({"threads": [], "last_updated": _now_iso()})


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s):
    """Parse ISO 8601 timestamp to datetime (UTC)."""
    s = s.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Event storage
# ---------------------------------------------------------------------------

def _load_events(limit=0):
    """Read events from continuity.jsonl. If limit > 0, return last N."""
    events = []
    if not EVENT_LOG.exists():
        return events
    with open(EVENT_LOG, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    if limit > 0:
        events = events[-limit:]
    return events


def _event_count():
    """Count lines in continuity.jsonl without loading all into memory."""
    if not EVENT_LOG.exists():
        return 0
    count = 0
    with open(EVENT_LOG, "r", encoding="utf-8") as f:
        for _ in f:
            count += 1
    return count


def _append_event(event):
    """Append a single event to continuity.jsonl."""
    with _lock:
        with open(EVENT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
        _rotate_events_if_needed()


def _rotate_events_if_needed():
    """If continuity.jsonl exceeds MAX_EVENTS_ACTIVE, rotate to archive."""
    count = _event_count()
    if count <= MAX_EVENTS_ACTIVE:
        return
    events = _load_events()
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    archive_path = ARCHIVE_DIR / f"continuity-{ts}.jsonl"
    # Write all but overlap to archive
    with open(archive_path, "w", encoding="utf-8") as f:
        for evt in events[:-OVERLAP_ON_ROTATE]:
            f.write(json.dumps(evt, ensure_ascii=False) + "\n")
    # Keep only overlap in active file
    with open(EVENT_LOG, "w", encoding="utf-8") as f:
        for evt in events[-OVERLAP_ON_ROTATE:]:
            f.write(json.dumps(evt, ensure_ascii=False) + "\n")
    print(f"[memory] Rotated {len(events) - OVERLAP_ON_ROTATE} events to {archive_path.name}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Thread management
# ---------------------------------------------------------------------------

def _load_threads():
    """Load active_threads.json."""
    if not ACTIVE_THREADS.exists():
        return {"threads": [], "last_updated": _now_iso()}
    try:
        with open(ACTIVE_THREADS, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {"threads": [], "last_updated": _now_iso()}


def _save_threads(data):
    """Atomically write active_threads.json via tmp+rename."""
    data["last_updated"] = _now_iso()
    tmp = ACTIVE_THREADS.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    tmp.rename(ACTIVE_THREADS)


def _update_thread_from_event(event):
    """Update or create thread state from a new event."""
    with _lock:
        data = _load_threads()
        topic = event["topic"]
        action = event["action"]
        ts = event["ts"]
        modality = event["modality"]
        summary = event.get("summary", "")

        existing = None
        for t in data["threads"]:
            if t["topic"] == topic:
                existing = t
                break

        if action == "close":
            if existing:
                existing["status"] = "closed"
                existing["last_touched"] = ts
                existing["last_modality"] = modality
                existing["touch_count"] = existing.get("touch_count", 0) + 1
                if summary:
                    existing["summary"] = summary
        elif existing:
            existing["last_touched"] = ts
            existing["last_modality"] = modality
            existing["touch_count"] = existing.get("touch_count", 0) + 1
            if summary:
                existing["summary"] = summary
            if existing["status"] == "dormant":
                existing["status"] = "active"
            # Merge open_questions and related_files from event details
            details = event.get("details", {})
            if details.get("open_questions"):
                existing.setdefault("open_questions", []).extend(details["open_questions"])
            if details.get("related_files"):
                existing.setdefault("related_files", [])
                for f in details["related_files"]:
                    if f not in existing["related_files"]:
                        existing["related_files"].append(f)
        else:
            new_thread = {
                "topic": topic,
                "status": "active",
                "first_seen": ts,
                "last_touched": ts,
                "last_modality": modality,
                "touch_count": 1,
                "summary": summary,
                "open_questions": event.get("details", {}).get("open_questions", []),
                "related_files": event.get("details", {}).get("related_files", []),
            }
            data["threads"].append(new_thread)

        _save_threads(data)


def _decay_threads():
    """Transition active threads to dormant after threshold, prune old closed."""
    with _lock:
        data = _load_threads()
        now = datetime.now(timezone.utc)
        changed = False

        dormant_cutoff = now - timedelta(hours=DORMANT_THRESHOLD_HOURS)
        prune_cutoff = now - timedelta(days=CLOSED_RETAIN_DAYS)

        remaining = []
        for t in data["threads"]:
            lt = _parse_iso(t["last_touched"])
            if t["status"] == "active" and lt < dormant_cutoff:
                t["status"] = "dormant"
                changed = True
            if t["status"] == "closed" and lt < prune_cutoff:
                changed = True
                continue  # drop it
            remaining.append(t)

        if changed:
            data["threads"] = remaining
            _save_threads(data)


def _prune_old_events():
    """Move events older than EVENT_MAX_AGE_DAYS from active log to archive."""
    with _lock:
        if not EVENT_LOG.exists():
            return
        events = _load_events()
        if not events:
            return
        cutoff = datetime.now(timezone.utc) - timedelta(days=EVENT_MAX_AGE_DAYS)
        keep = []
        old = []
        for evt in events:
            evt_ts = _parse_iso(evt.get("ts", ""))
            if evt_ts < cutoff:
                old.append(evt)
            else:
                keep.append(evt)
        if not old:
            return
        # Archive old events
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        archive_path = ARCHIVE_DIR / f"continuity-aged-{ts}.jsonl"
        with open(archive_path, "w", encoding="utf-8") as f:
            for evt in old:
                f.write(json.dumps(evt, ensure_ascii=False) + "\n")
        # Rewrite active log with only recent events
        with open(EVENT_LOG, "w", encoding="utf-8") as f:
            for evt in keep:
                f.write(json.dumps(evt, ensure_ascii=False) + "\n")
        print(f"[memory] Pruned {len(old)} events older than {EVENT_MAX_AGE_DAYS}d to {archive_path.name}", file=sys.stderr)


def _close_thread(topic):
    """Explicitly close a thread by topic slug. Returns True if found."""
    with _lock:
        data = _load_threads()
        for t in data["threads"]:
            if t["topic"] == topic:
                t["status"] = "closed"
                t["last_touched"] = _now_iso()
                _save_threads(data)
                return True
        return False


# ---------------------------------------------------------------------------
# Context assembly
# ---------------------------------------------------------------------------

def _format_gap(seconds):
    """Human-readable gap string."""
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    mins = minutes % 60
    if hours < 24:
        return f"{hours}h {mins}m"
    days = hours // 24
    hrs = hours % 24
    return f"{days}d {hrs}h"


def _build_context():
    """Build the GET /context response."""
    events = _load_events()
    data = _load_threads()
    now = datetime.now(timezone.utc)

    # Last contact
    last_contact = None
    if events:
        last_evt = events[-1]
        last_ts = _parse_iso(last_evt["ts"])
        gap = (now - last_ts).total_seconds()
        # Collect topics from the most recent burst (same modality, within 1h)
        recent_topics = []
        for evt in reversed(events[-20:]):
            evt_ts = _parse_iso(evt["ts"])
            if (now - evt_ts).total_seconds() > 3600:
                break
            if evt["topic"] not in recent_topics:
                recent_topics.append(evt["topic"])
        if not recent_topics and events:
            recent_topics = [events[-1]["topic"]]
        last_contact = {
            "when": last_evt["ts"],
            "modality": last_evt["modality"],
            "gap_seconds": int(gap),
            "gap_human": _format_gap(gap),
            "topics": recent_topics,
        }

    # Active threads (top N by last_touched)
    active = [t for t in data["threads"] if t["status"] == "active"]
    active.sort(key=lambda t: t["last_touched"], reverse=True)
    active = active[:CONTEXT_ACTIVE_THREADS]

    # Dormant threads (touched in past 7 days)
    week_ago = now - timedelta(days=7)
    dormant = [
        t for t in data["threads"]
        if t["status"] == "dormant" and _parse_iso(t["last_touched"]) > week_ago
    ]
    dormant.sort(key=lambda t: t["last_touched"], reverse=True)

    # Recent events
    recent = events[-CONTEXT_RECENT_EVENTS:] if events else []

    return {
        "last_contact": last_contact,
        "active_threads": active,
        "recent_events": recent,
        "dormant_threads": dormant,
    }


def _build_history(days=7):
    """Build the GET /history response from active + archived event logs."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    all_events = []

    # Load archived files
    if ARCHIVE_DIR.exists():
        for path in sorted(ARCHIVE_DIR.glob("continuity-*.jsonl")):
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        evt = json.loads(line)
                        if _parse_iso(evt.get("ts", "")) >= cutoff:
                            all_events.append(evt)
                    except json.JSONDecodeError:
                        continue

    # Load active file
    for evt in _load_events():
        if _parse_iso(evt.get("ts", "")) >= cutoff:
            all_events.append(evt)

    # Deduplicate by ts+topic (overlap from rotation)
    seen = set()
    deduped = []
    for evt in all_events:
        key = (evt.get("ts", ""), evt.get("topic", ""))
        if key not in seen:
            seen.add(key)
            deduped.append(evt)

    deduped.sort(key=lambda e: e.get("ts", ""))

    # Thread activity summary
    thread_activity = {}
    for evt in deduped:
        topic = evt.get("topic", "unknown")
        thread_activity.setdefault(topic, 0)
        thread_activity[topic] += 1

    return {
        "days_requested": days,
        "event_count": len(deduped),
        "events": deduped,
        "thread_activity": thread_activity,
    }


# ---------------------------------------------------------------------------
# Event validation
# ---------------------------------------------------------------------------

def _validate_event(data):
    """Validate event data. Returns (valid, error_message)."""
    if not isinstance(data, dict):
        return False, "Request body must be a JSON object"
    missing = []
    for field in ("modality", "topic", "action", "summary"):
        if field not in data:
            missing.append(field)
    if missing:
        return False, f"Missing required fields: {', '.join(missing)}"
    if data["modality"] not in VALID_MODALITIES:
        print(f"[memory] WARN: unknown modality '{data['modality']}' (accepted)", file=sys.stderr)
    if data["action"] not in VALID_ACTIONS:
        print(f"[memory] WARN: unknown action '{data['action']}' (accepted)", file=sys.stderr)
    if not isinstance(data.get("topic", ""), str) or not data["topic"]:
        return False, "topic must be a non-empty string"
    if len(data.get("summary", "")) > 1000:
        return False, "summary must be <= 1000 characters"
    return True, ""


def _make_event_id():
    """Generate a simple event ID."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"evt-{ts}-{int(time.time() * 1000) % 1000:03d}"


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------

class MemoryHandler(BaseHTTPRequestHandler):

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            self._handle_health()
        elif path == "/context":
            self._handle_context()
        elif path == "/history":
            self._handle_history()
        else:
            self._send_json(404, {"error": f"Not found: {path}"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/event":
            self._handle_post_event()
        elif path == "/thread/close":
            self._handle_thread_close()
        else:
            self._send_json(404, {"error": f"Not found: {path}"})

    def _handle_health(self):
        uptime = time.time() - _start_time
        count = _event_count()
        data = _load_threads()
        active_count = sum(1 for t in data["threads"] if t["status"] == "active")
        events = _load_events(limit=1)
        last_ts = events[-1]["ts"] if events else None
        self._send_json(200, {
            "status": "ok",
            "uptime_seconds": int(uptime),
            "event_count": count,
            "active_threads": active_count,
            "last_event_ts": last_ts,
            "pid": os.getpid(),
        })

    def _handle_context(self):
        ctx = _build_context()
        self._send_json(200, ctx)

    def _handle_history(self):
        # Parse query params
        days = 7
        if "?" in self.path:
            qs = self.path.split("?", 1)[1]
            for param in qs.split("&"):
                if param.startswith("days="):
                    try:
                        days = int(param.split("=", 1)[1])
                        days = max(1, min(30, days))
                    except ValueError:
                        pass
        history = _build_history(days)
        self._send_json(200, history)

    def _handle_post_event(self):
        body = self._read_body()
        if body is None:
            return
        valid, err = _validate_event(body)
        if not valid:
            self._send_json(400, {"error": err})
            return
        # Auto-set timestamp if missing
        if "ts" not in body:
            body["ts"] = _now_iso()
        event_id = _make_event_id()
        body["event_id"] = event_id
        _append_event(body)
        _update_thread_from_event(body)
        self._send_json(201, {"status": "ok", "event_id": event_id})

    def _handle_thread_close(self):
        body = self._read_body()
        if body is None:
            return
        topic = body.get("topic")
        if not topic:
            self._send_json(400, {"error": "Missing required field: topic"})
            return
        found = _close_thread(topic)
        if found:
            # Also log a close event
            evt = {
                "ts": _now_iso(),
                "modality": "manual",
                "topic": topic,
                "action": "close",
                "summary": f"Thread closed: {topic}",
                "event_id": _make_event_id(),
            }
            _append_event(evt)
            self._send_json(200, {"status": "ok", "topic": topic, "closed": True})
        else:
            self._send_json(404, {"error": f"Thread not found: {topic}"})

    def _send_json(self, code, data):
        body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            self._send_json(400, {"error": "Empty request body"})
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            self._send_json(400, {"error": f"Invalid JSON: {e}"})
            return None

    def log_message(self, format, *args):
        # Suppress default access logs; print to stderr for launchd capture
        print(f"[memory] {args[0] if args else format}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Background decay thread
# ---------------------------------------------------------------------------

def _decay_loop(stop_event):
    """Run _decay_threads() periodically until stop_event is set."""
    while not stop_event.wait(DECAY_INTERVAL_SECONDS):
        try:
            _decay_threads()
            _prune_old_events()
        except Exception as e:
            print(f"[memory] Decay error: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

def _write_health():
    """Write health snapshot to .state/memory_daemon_health.json."""
    data = {
        "status": "ok",
        "pid": os.getpid(),
        "uptime_seconds": int(time.time() - _start_time),
        "last_check": _now_iso(),
    }
    tmp = HEALTH_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    tmp.rename(HEALTH_FILE)


def _write_pid():
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()))


def _remove_pid():
    try:
        PID_FILE.unlink()
    except OSError:
        pass


def _get_bind():
    """Resolve bind address from command line, sb_paths.json, or default."""
    if "--bind" in sys.argv:
        idx = sys.argv.index("--bind")
        if idx + 1 < len(sys.argv):
            return sys.argv[idx + 1]
    try:
        paths_file = BASE / "Governance" / "Config" / "sb_paths.json"
        if paths_file.exists():
            with open(paths_file, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            b = cfg.get("memory", {}).get("daemon_bind")
            if b:
                return b
    except (json.JSONDecodeError, OSError):
        pass
    return "0.0.0.0"


def _get_port():
    """Resolve port from sb_paths.json or command line or default."""
    # Command line
    if "--port" in sys.argv:
        idx = sys.argv.index("--port")
        if idx + 1 < len(sys.argv):
            try:
                return int(sys.argv[idx + 1])
            except ValueError:
                pass
    # sb_paths.json
    try:
        paths_file = BASE / "Governance" / "Config" / "sb_paths.json"
        if paths_file.exists():
            with open(paths_file, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            port = cfg.get("memory", {}).get("daemon_port")
            if port:
                return int(port)
    except (json.JSONDecodeError, OSError, ValueError):
        pass
    return DEFAULT_PORT


def main():
    global _start_time
    _start_time = time.time()

    port = _get_port()
    _ensure_dirs()
    _write_pid()

    # Graceful shutdown
    stop_event = threading.Event()
    server = [None]  # mutable container for signal handler

    def shutdown_handler(signum, frame):
        print(f"\n[memory] Received signal {signum}, shutting down...", file=sys.stderr)
        stop_event.set()
        if server[0]:
            server[0].shutdown()

    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)

    # Start decay background thread
    decay_thread = threading.Thread(target=_decay_loop, args=(stop_event,), daemon=True)
    decay_thread.start()

    # Start HTTP server
    bind_addr = _get_bind()
    HTTPServer.allow_reuse_address = True
    httpd = HTTPServer((bind_addr, port), MemoryHandler)
    server[0] = httpd
    print(f"[memory] Continuity daemon listening on {bind_addr}:{port}", file=sys.stderr)
    _write_health()

    try:
        httpd.serve_forever()
    except Exception as e:
        print(f"[memory] Server error: {e}", file=sys.stderr)
    finally:
        stop_event.set()
        _remove_pid()
        _write_health()
        print("[memory] Shutdown complete.", file=sys.stderr)


if __name__ == "__main__":
    main()
