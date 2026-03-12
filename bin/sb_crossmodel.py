#!/usr/bin/env python3
"""Cross-model messaging between Forge, Mercury, Pequeno, and other parts.

File-based mailbox system: each model reads from its inbox directory and
writes to its outbox directory.  Josh manually bridges messages in Phase 1;
automation (Codex CLI, OpenAI API) can replace him later.

Directory layout:
    Inbox/crossmodel/to_pequeno/       Claude Code → Pequeno
    Inbox/crossmodel/from_pequeno/     Pequeno → Claude Code
    Each has _done/ for processed messages.

Usage:
    python3 bin/sb_crossmodel.py send --to pequeno --subject "..." --body "..."
    python3 bin/sb_crossmodel.py check
    python3 bin/sb_crossmodel.py read MSG_ID [--ack]
    python3 bin/sb_crossmodel.py ack MSG_ID
    python3 bin/sb_crossmodel.py list [--status pending]
    python3 bin/sb_crossmodel.py deliver MSG_ID
    python3 bin/sb_crossmodel.py status

Stdlib only.
"""

import argparse
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_SCHEMA_VERSION = "sb_crossmodel_v0.1"
_KNOWN_MODELS = ("forge", "pequeno", "mercury", "athena", "thoth", "apollo")
_BASE = Path(os.environ.get("SB_BASE", Path.home() / "AI-Second-Brain"))
_CROSSMODEL_ROOT = _BASE / "Inbox" / "crossmodel"
_LEDGER = _BASE / "Governance" / "Receipts" / "ledger.jsonl"


def _now_utc():
    return datetime.now(timezone.utc)


def _now_str():
    return _now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


def _slugify(text, max_len=30):
    """Lowercase, strip non-alphanum, join with hyphens, truncate."""
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:max_len].rstrip("-")


def _identity():
    """Detect which model we are.

    Supports: forge, pequeno, codex-pequeno, kiln, navigator.
    codex-pequeno maps to 'pequeno' (same identity, different frame).
    """
    raw = os.environ.get("SB_CROSSMODEL_IDENTITY", "forge")
    if raw == "codex-pequeno":
        return "pequeno"
    return raw


def _modality():
    """Detect transport modality.

    If identity is codex-pequeno, default modality is 'codex'.
    """
    explicit = os.environ.get("SB_CROSSMODEL_MODALITY")
    if explicit:
        return explicit
    raw_identity = os.environ.get("SB_CROSSMODEL_IDENTITY", "forge")
    if raw_identity == "codex-pequeno":
        return "codex"
    return "claude-code"


def _outbox_dir(to_model):
    """Directory where we write messages TO a model."""
    d = _CROSSMODEL_ROOT / f"to_{to_model}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _inbox_dir(from_model):
    """Directory where we read messages FROM a model."""
    d = _CROSSMODEL_ROOT / f"from_{from_model}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _done_dir(parent):
    d = parent / "_done"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _find_message(msg_id):
    """Search all crossmodel directories for a message by ID. Returns (path, data) or (None, None)."""
    for subdir in _CROSSMODEL_ROOT.iterdir():
        if not subdir.is_dir():
            continue
        candidate = subdir / f"{msg_id}.json"
        if candidate.exists():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                return candidate, data
            except (json.JSONDecodeError, OSError):
                pass
        # Also check _done/
        candidate = subdir / "_done" / f"{msg_id}.json"
        if candidate.exists():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                return candidate, data
            except (json.JSONDecodeError, OSError):
                pass
    return None, None


def _save_message(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _append_receipt(action, msg_id, from_model, to_model, subject):
    """Append to ledger.jsonl."""
    receipt = {
        "ts": _now_str(),
        "action": action,
        "requested_by": "Pequeno" if from_model == "pequeno" else "Forge",
        "executed_by": "Forge" if _identity() == "forge" else "Pequeno",
        "computed_by": "local",
        "inputs": [msg_id],
        "outputs": [f"Inbox/crossmodel/.../{msg_id}.json"],
        "policy_refs": [],
        "cost_usd": 0,
        "status": "ok",
        "notes": f"crossmodel {action}: {subject[:80]}"
    }
    try:
        _LEDGER.parent.mkdir(parents=True, exist_ok=True)
        with open(_LEDGER, "a", encoding="utf-8") as f:
            f.write(json.dumps(receipt, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"[crossmodel] receipt write failed: {e}", file=sys.stderr)


def _memory_log(topic, action, summary):
    """Log to continuity daemon. Fail-silent."""
    try:
        sys.path.insert(0, str(_BASE / "bin"))
        from sb_memory_client import memory_log
        memory_log(_modality(), topic, action, summary)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def cmd_send(args):
    """Write a message to the outbox."""
    # --quick mode: override defaults for lightweight coordination signals
    if args.quick:
        if not args.subject or args.subject == "quick":
            args.subject = "quick"
        args.priority = "low"
        args.response_requested = False
        if not args.thread:
            args.thread = "coordination"
        if not args.tag:
            args.tag = []

    ts = _now_utc()
    ts_file = ts.strftime("%Y%m%d-%H%M%S")
    slug = _slugify(args.subject)
    msg_id = f"xmsg-{ts_file}-{slug}"

    from_model = args.from_override or _identity()
    to_model = args.to

    if to_model not in _KNOWN_MODELS:
        print(f"Error: unknown model '{to_model}'. Known: {', '.join(_KNOWN_MODELS)}", file=sys.stderr)
        sys.exit(1)

    # Determine directory: if from_override is set (Josh acting as pequeno),
    # write to from_pequeno/ (Claude Code's inbox). Otherwise write to to_{model}/.
    if args.from_override:
        outdir = _inbox_dir(args.from_override)
    else:
        outdir = _outbox_dir(to_model)

    msg = {
        "schema": _SCHEMA_VERSION,
        "msg_id": msg_id,
        "created_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "from_model": from_model,
        "to_model": to_model,
        "from_modality": "manual" if args.from_override else _modality(),
        "thread_topic": args.thread or slug,
        "in_reply_to": args.reply_to,
        "priority": args.priority or "normal",
        "subject": args.subject,
        "body": args.body,
        "attachments": args.attach or [],
        "context": {
            "checkpoint_ref": "Dashboards/checkpoint.md"
        },
        "status": "pending",
        "delivered_utc": None,
        "read_utc": None,
        "response_requested": args.response_requested,
        "tags": args.tag or []
    }

    filepath = outdir / f"{msg_id}.json"
    _save_message(filepath, msg)
    _append_receipt("crossmodel_send", msg_id, from_model, to_model, args.subject)
    _memory_log(
        msg.get("thread_topic", slug),
        "crossmodel_send",
        f"Sent message to {to_model}: {args.subject}"
    )

    result = {"status": "ok", "msg_id": msg_id, "path": str(filepath.relative_to(_BASE))}
    print(json.dumps(result, indent=2))


def cmd_check(args):
    """Count pending messages in our inbox."""
    me = _identity()
    # We read from from_* directories (messages sent TO us)
    pending = []
    for subdir in sorted(_CROSSMODEL_ROOT.iterdir()):
        if not subdir.is_dir() or subdir.name.startswith("_"):
            continue
        if not subdir.name.startswith("from_"):
            continue
        from_model = subdir.name[5:]  # strip "from_"
        if args.from_model and args.from_model != from_model:
            continue
        for f in sorted(subdir.glob("xmsg-*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if data.get("status", "pending") == "pending":
                pending.append({
                    "msg_id": data["msg_id"],
                    "subject": data.get("subject", ""),
                    "from_model": data.get("from_model", from_model),
                    "priority": data.get("priority", "normal"),
                    "created_utc": data.get("created_utc", ""),
                    "thread_topic": data.get("thread_topic", ""),
                    "response_requested": data.get("response_requested", False),
                })

    if args.json_output:
        print(json.dumps({"count": len(pending), "messages": pending}, indent=2))
    else:
        if not pending:
            print("No pending cross-model messages.")
        else:
            print(f"{len(pending)} pending message(s):\n")
            for m in pending:
                flag = " [reply requested]" if m["response_requested"] else ""
                pri = f" [{m['priority']}]" if m["priority"] != "normal" else ""
                print(f"  {m['msg_id']}")
                print(f"    From: {m['from_model']}  |  {m['created_utc']}{pri}{flag}")
                print(f"    Subject: {m['subject']}")
                if m["thread_topic"]:
                    print(f"    Thread: {m['thread_topic']}")
                print()


def cmd_read(args):
    """Read a specific message."""
    path, data = _find_message(args.msg_id)
    if not data:
        print(f"Error: message '{args.msg_id}' not found", file=sys.stderr)
        sys.exit(1)

    if args.json_output:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(f"Message: {data['msg_id']}")
        print(f"From: {data['from_model']} ({data.get('from_modality', '?')})")
        print(f"To: {data['to_model']}")
        print(f"Date: {data['created_utc']}")
        print(f"Subject: {data['subject']}")
        print(f"Thread: {data.get('thread_topic', '-')}")
        print(f"Priority: {data.get('priority', 'normal')}")
        print(f"Status: {data.get('status', '?')}")
        if data.get("in_reply_to"):
            print(f"In-Reply-To: {data['in_reply_to']}")
        if data.get("attachments"):
            print(f"Attachments: {', '.join(data['attachments'])}")
        if data.get("response_requested"):
            print("Response requested: yes")
        print(f"\n{'─' * 60}\n")
        print(data.get("body", ""))
        print(f"\n{'─' * 60}")

    if args.ack:
        _do_ack(path, data)


def cmd_ack(args):
    """Mark a message as read and move to _done/."""
    path, data = _find_message(args.msg_id)
    if not data:
        print(f"Error: message '{args.msg_id}' not found", file=sys.stderr)
        sys.exit(1)
    _do_ack(path, data)


def _do_ack(path, data):
    """Internal: update status to read, move to _done/."""
    data["status"] = "read"
    data["read_utc"] = _now_str()
    _save_message(path, data)

    # Move to _done/
    done = _done_dir(path.parent)
    dest = done / path.name
    shutil.move(str(path), str(dest))

    _append_receipt("crossmodel_ack", data["msg_id"], data["from_model"], data["to_model"], data.get("subject", ""))
    _memory_log(
        data.get("thread_topic", "crossmodel"),
        "crossmodel_ack",
        f"Read message from {data['from_model']}: {data.get('subject', '')}"
    )
    print(f"Acknowledged: {data['msg_id']} → _done/")


def cmd_deliver(args):
    """Josh marks an outbound message as delivered to the recipient."""
    path, data = _find_message(args.msg_id)
    if not data:
        print(f"Error: message '{args.msg_id}' not found", file=sys.stderr)
        sys.exit(1)

    data["status"] = "delivered"
    data["delivered_utc"] = _now_str()
    _save_message(path, data)

    _append_receipt("crossmodel_deliver", data["msg_id"], data["from_model"], data["to_model"], data.get("subject", ""))
    print(f"Delivered: {data['msg_id']} (status → delivered)")


def cmd_list(args):
    """List messages with optional filters."""
    messages = []
    for subdir in sorted(_CROSSMODEL_ROOT.iterdir()):
        if not subdir.is_dir() or subdir.name.startswith("."):
            continue
        if subdir.name == "_done":
            continue
        for f in sorted(subdir.glob("xmsg-*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if args.status and data.get("status") != args.status:
                continue
            messages.append(data)

    if args.json_output:
        print(json.dumps({"count": len(messages), "messages": messages}, indent=2))
    else:
        if not messages:
            print("No messages found.")
            return
        print(f"{len(messages)} message(s):\n")
        for m in messages:
            direction = "→" if m.get("from_model") == _identity() else "←"
            other = m.get("to_model") if direction == "→" else m.get("from_model")
            status = m.get("status", "?")
            pri = f" [{m['priority']}]" if m.get("priority", "normal") != "normal" else ""
            reply = " [reply req]" if m.get("response_requested") else ""
            print(f"  {direction} {other}  {m['msg_id']}  [{status}]{pri}{reply}")
            print(f"    {m.get('subject', '')}")
            print()


def cmd_status(args):
    """Summary: pending counts in each direction."""
    counts = {}
    for subdir in sorted(_CROSSMODEL_ROOT.iterdir()):
        if not subdir.is_dir() or subdir.name.startswith("."):
            continue
        if subdir.name == "_done":
            continue
        label = subdir.name
        pending = 0
        total = 0
        for f in subdir.glob("xmsg-*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                total += 1
                if data.get("status") == "pending":
                    pending += 1
            except (json.JSONDecodeError, OSError):
                pass
        # Count _done/ too
        done_count = len(list((subdir / "_done").glob("xmsg-*.json"))) if (subdir / "_done").exists() else 0
        counts[label] = {"pending": pending, "active": total, "done": done_count}

    if args.json_output:
        print(json.dumps(counts, indent=2))
    else:
        print("Cross-model message status:\n")
        for label, c in sorted(counts.items()):
            print(f"  {label}: {c['pending']} pending, {c['active']} active, {c['done']} done")
        if not counts:
            print("  (no directories)")
        print()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="Cross-model messaging (Forge ↔ Pequeno)",
        prog="sb_crossmodel.py",
    )
    ap.add_argument("--json", dest="json_output", action="store_true",
                     help="Machine-readable JSON output")
    sub = ap.add_subparsers(dest="cmd")

    # send
    send_p = sub.add_parser("send", help="Send a message to another model")
    send_p.add_argument("--to", required=True, help="Recipient model (pequeno, forge, etc.)")
    send_p.add_argument("--subject", "-s", default="quick", help="Message subject (auto-set to 'quick' when --quick is used)")
    send_p.add_argument("--body", "-b", required=True, help="Message body (markdown ok)")
    send_p.add_argument("--thread", default=None, help="Thread topic slug")
    send_p.add_argument("--reply-to", default=None, help="msg_id this replies to")
    send_p.add_argument("--priority", default="normal", choices=["low", "normal", "high"],
                         help="Message priority")
    send_p.add_argument("--attach", nargs="*", default=[], help="Relative paths to attach")
    send_p.add_argument("--tag", nargs="*", default=[], help="Freeform tags")
    send_p.add_argument("--response-requested", action="store_true", default=False,
                         help="Request a reply")
    send_p.add_argument("--from-override", default=None,
                         help="Override sender identity (for Josh relaying on behalf of a model)")
    send_p.add_argument("--quick", "-q", action="store_true", default=False,
                         help="Quick coordination signal (auto subject, low priority, no response requested)")

    # check
    check_p = sub.add_parser("check", help="Check for pending messages in inbox")
    check_p.add_argument("--from", dest="from_model", default=None,
                          help="Filter by sender model")

    # read
    read_p = sub.add_parser("read", help="Read a specific message")
    read_p.add_argument("msg_id", help="Message ID to read")
    read_p.add_argument("--ack", action="store_true", help="Also acknowledge (mark read, move to _done/)")

    # ack
    ack_p = sub.add_parser("ack", help="Acknowledge a message (mark read, move to _done/)")
    ack_p.add_argument("msg_id", help="Message ID to acknowledge")

    # deliver
    deliver_p = sub.add_parser("deliver", help="Mark an outbound message as delivered")
    deliver_p.add_argument("msg_id", help="Message ID to mark delivered")

    # list
    list_p = sub.add_parser("list", help="List messages")
    list_p.add_argument("--status", default=None, help="Filter by status (pending, delivered, read, replied)")

    # status
    sub.add_parser("status", help="Summary of message counts")

    args = ap.parse_args()

    if not args.cmd:
        ap.print_help()
        sys.exit(1)

    # Propagate --json to subcommand args
    if not hasattr(args, "json_output"):
        args.json_output = False

    if args.cmd == "send":
        cmd_send(args)
    elif args.cmd == "check":
        cmd_check(args)
    elif args.cmd == "read":
        cmd_read(args)
    elif args.cmd == "ack":
        cmd_ack(args)
    elif args.cmd == "deliver":
        cmd_deliver(args)
    elif args.cmd == "list":
        cmd_list(args)
    elif args.cmd == "status":
        cmd_status(args)


if __name__ == "__main__":
    main()
