#!/usr/bin/env python3
"""Parse Claude Code session JSONL into readable chat transcripts.
# File: bin/sb_transcript.py
# Created: 2026-03-06
# Modified: 2026-03-06
# Category: utility
# Node: forge
# Usage: sb_transcript.py [session.jsonl] [--output PATH] [--mind] [--library]
# Depends: Brain API (optional, for --mind flag), sb_library.py (optional)

Reads a Claude Code session JSONL and produces a clean, timestamped
transcript with speaker labels. Filters out tool calls, system reminders,
and internal machinery — keeps only the human conversation.

    sb_transcript.py                           # latest session → transcripts/
    sb_transcript.py session.jsonl             # specific file
    sb_transcript.py --output transcript.md    # write to specific path
    sb_transcript.py --mind                    # also save to Joshua's Mind
    sb_transcript.py --library                 # also copy to Thoth library

Stdlib only (except optional Brain API + library integration).
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path


def find_latest_session():
    """Find the most recently modified session JSONL."""
    session_dir = Path.home() / ".claude" / "projects" / "<claude-project-dir>"
    if not session_dir.exists():
        return None
    jsonls = list(session_dir.glob("*.jsonl"))
    if not jsonls:
        return None
    return max(jsonls, key=lambda p: p.stat().st_mtime)


def parse_timestamp(ts_str):
    """Parse ISO timestamp to local time string."""
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        local = dt.astimezone()
        return local.strftime("%Y-%m-%d %H:%M:%S %Z")
    except (ValueError, TypeError):
        return ts_str or "?"


def extract_text_from_content(content):
    """Extract human-readable text from assistant message content blocks."""
    if isinstance(content, str):
        return content.strip()

    texts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text = block.get("text", "").strip()
            if text and not text.startswith("<system-reminder>"):
                texts.append(text)
    return "\n\n".join(texts)


def clean_user_content(content):
    """Clean user message content — remove system reminders and hook noise."""
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        content = "\n".join(parts)

    # Remove system-reminder tags
    content = re.sub(r"<system-reminder>.*?</system-reminder>", "", content, flags=re.DOTALL)
    content = re.sub(r"<user-prompt-submit-hook>.*?</user-prompt-submit-hook>", "", content, flags=re.DOTALL)
    content = re.sub(r"<task-notification>.*?</task-notification>", "", content, flags=re.DOTALL)
    content = re.sub(r"<available-deferred-tools>.*?</available-deferred-tools>", "", content, flags=re.DOTALL)
    return content.strip()


def parse_session(jsonl_path):
    """Parse a session JSONL into a list of (speaker, timestamp, text) tuples."""
    entries = []

    with open(jsonl_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue

            msg_type = d.get("type")
            timestamp = d.get("timestamp", "")
            message = d.get("message", {})

            if msg_type == "summary":
                # Context compaction summary — note it but don't include full text
                entries.append(("System", parse_timestamp(timestamp),
                                "[Context compacted — conversation continues]"))

            elif msg_type == "user":
                content = message.get("content", "")
                text = clean_user_content(content)
                if text:
                    entries.append(("Josh", parse_timestamp(timestamp), text))

            elif msg_type == "assistant":
                content = message.get("content", [])
                text = extract_text_from_content(content)
                if text:
                    entries.append(("Forge", parse_timestamp(timestamp), text))

    return entries


def format_transcript(entries, session_path=None):
    """Format entries into a readable transcript."""
    lines = []

    if session_path:
        session_id = Path(session_path).stem
        lines.append(f"# Session Transcript: {session_id}")
    else:
        lines.append("# Session Transcript")

    if entries:
        lines.append(f"# Started: {entries[0][1]}")
        lines.append(f"# Ended: {entries[-1][1]}")
    lines.append(f"# Speakers: Josh (human), Forge (Claude Opus)")
    lines.append("")
    lines.append("---")
    lines.append("")

    for speaker, timestamp, text in entries:
        lines.append(f"[{timestamp}] **{speaker}**:")
        lines.append(text)
        lines.append("")

    return "\n".join(lines)


def save_to_mind(transcript_text, session_id):
    """Save transcript to Joshua's Mind via Brain API."""
    try:
        from urllib.request import Request, urlopen

        key_path = Path(os.environ.get("BRAIN_KEY_FILE", str(Path.home() / ".brain-api-key")))
        if not key_path.exists():
            key_path = Path.home() / ".brain-api-key"
        key = key_path.read_text().strip()

        # Truncate for embedding (keep first ~6000 chars)
        content = transcript_text[:6000]
        if len(transcript_text) > 6000:
            content += f"\n\n[... truncated, full transcript is {len(transcript_text)} chars]"

        body = {
            "content": content,
            "source": "transcript",
            "media_type": "text",
            "type": "conversation",
        }

        data = json.dumps(body).encode()
        req = Request(
            "https://<your-supabase-project>.supabase.co/functions/v1/brain-api/mind/save",
            data=data,
            headers={"x-brain-key": key, "Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode())
        if result.get("saved"):
            print(f"  Saved to Joshua's Mind: {result['id']}", file=sys.stderr)
        else:
            print(f"  Mind save error: {result.get('error', '?')}", file=sys.stderr)
    except Exception as e:
        print(f"  Mind save error: {e}", file=sys.stderr)


def save_to_library(transcript_path):
    """Copy transcript to Thoth library."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from sb_library import file_to_library
        entry = file_to_library(
            transcript_path,
            collection="conversations",
            category="text",
            source="forge-session",
        )
        if entry:
            print(f"  Filed to library: {entry['path']}", file=sys.stderr)
    except Exception as e:
        print(f"  Library filing error: {e}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="Parse Claude Code session into readable transcript")
    parser.add_argument("session", nargs="?", help="Path to session JSONL (default: latest)")
    parser.add_argument("--output", "-o", help="Write to specific file path")
    parser.add_argument("--mind", action="store_true", help="Also save to Joshua's Mind")
    parser.add_argument("--library", action="store_true", help="Also copy to Thoth library")
    args = parser.parse_args()

    if args.session:
        session_path = Path(args.session)
    else:
        session_path = find_latest_session()

    if not session_path or not session_path.exists():
        print("Error: no session file found", file=sys.stderr)
        sys.exit(1)

    entries = parse_session(session_path)
    if not entries:
        print("No conversation entries found.", file=sys.stderr)
        sys.exit(0)

    print(f"Parsed {len(entries)} exchanges from {session_path.name}", file=sys.stderr)

    transcript = format_transcript(entries, session_path)

    # Write transcript
    if args.output:
        out_path = Path(args.output)
    else:
        transcript_dir = Path.home() / "Library" / "Logs" / "Pequeno" / "transcripts"
        transcript_dir.mkdir(parents=True, exist_ok=True)
        date_str = datetime.now().strftime("%Y%m%d-%H%M%S")
        session_id = session_path.stem[:8]
        out_path = transcript_dir / f"transcript-{date_str}-{session_id}.md"

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(transcript, encoding="utf-8")
    print(f"Written to {out_path}", file=sys.stderr)

    if args.mind:
        save_to_mind(transcript, session_path.stem)

    if args.library:
        save_to_library(out_path)


if __name__ == "__main__":
    main()
