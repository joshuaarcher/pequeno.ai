#!/usr/bin/env python3
"""Query interface to the Pequeno knowledge store (SQLite).

Replaces flat-file loading with on-demand queries. Topics are stored
with three levels of detail: summary (one-line, for startup index),
detail (working knowledge), and full_text (complete reference).

Supports FTS5 full-text search, tag-based filtering, versioned entries,
and multi-consumer access (Forge, Mercury, Kiln, any Part).

File:     bin/sb_knowledge.py
Created:  2026-02-27
Modified: 2026-02-27
Category: cli
Node:     any

Usage:
    python3 bin/sb_knowledge.py topics                          # startup index
    python3 bin/sb_knowledge.py query --topic "coding-standards" # get detail
    python3 bin/sb_knowledge.py search --text "header template"  # FTS5 search
    python3 bin/sb_knowledge.py tags                             # list all tags
    python3 bin/sb_knowledge.py tags --tag "governance"          # topics by tag
    python3 bin/sb_knowledge.py get --topic "coding-standards"   # full entry as JSON
    python3 bin/sb_knowledge.py add --topic "..." --summary "..." [--detail "..."] [--tags "t1,t2"]
    python3 bin/sb_knowledge.py update --topic "..." [--summary "..."] [--detail "..."] [--tags "t1,t2"]
    python3 bin/sb_knowledge.py remove --topic "..."
    python3 bin/sb_knowledge.py history --topic "..."            # version history
    python3 bin/sb_knowledge.py export                           # dump all as JSON
    python3 bin/sb_knowledge.py import-file --file path          # bulk import
    python3 bin/sb_knowledge.py stats                            # database stats
    python3 bin/sb_knowledge.py memory-health [-v]               # lifecycle tier breakdown

Depends:
    - sb_paths.py (path resolution)

Stdlib only.
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
BASE = SCRIPT_DIR.parent
DB_PATH = BASE / "Governance" / "Knowledge" / "knowledge.db"

# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------

def _now():
    """ISO timestamp in Pacific."""
    pacific = timezone(timedelta(hours=-8))
    return datetime.now(pacific).strftime("%Y-%m-%dT%H:%M:%S")


def _who():
    """Identity of the caller (for history tracking)."""
    return os.environ.get("SB_FRAME", "forge")

# ---------------------------------------------------------------------------
# Database setup
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 2

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS knowledge (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL UNIQUE,
    summary TEXT NOT NULL,
    detail TEXT DEFAULT '',
    full_text TEXT DEFAULT '',
    source TEXT DEFAULT '',
    tags TEXT DEFAULT '[]',
    created TEXT NOT NULL,
    modified TEXT NOT NULL,
    confidence REAL DEFAULT 0.0,
    evidence_type TEXT DEFAULT 'model_only',
    verified TEXT DEFAULT 'unverified',
    asserted_by TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS knowledge_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    knowledge_id INTEGER NOT NULL,
    field TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    changed_at TEXT NOT NULL,
    changed_by TEXT DEFAULT 'forge',
    FOREIGN KEY (knowledge_id) REFERENCES knowledge(id)
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
    topic, summary, detail, full_text, tags,
    content='knowledge',
    content_rowid='id'
);
"""

# Triggers to keep FTS in sync with the main table
FTS_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS knowledge_ai AFTER INSERT ON knowledge BEGIN
    INSERT INTO knowledge_fts(rowid, topic, summary, detail, full_text, tags)
    VALUES (new.id, new.topic, new.summary, new.detail, new.full_text, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS knowledge_ad AFTER DELETE ON knowledge BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, topic, summary, detail, full_text, tags)
    VALUES ('delete', old.id, old.topic, old.summary, old.detail, old.full_text, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS knowledge_au AFTER UPDATE ON knowledge BEGIN
    INSERT INTO knowledge_fts(knowledge_fts, rowid, topic, summary, detail, full_text, tags)
    VALUES ('delete', old.id, old.topic, old.summary, old.detail, old.full_text, old.tags);
    INSERT INTO knowledge_fts(rowid, topic, summary, detail, full_text, tags)
    VALUES (new.id, new.topic, new.summary, new.detail, new.full_text, new.tags);
END;
"""


MIGRATION_V2 = """
-- Access tracking columns for memory lifecycle (forgetting curve)
ALTER TABLE knowledge ADD COLUMN access_count INTEGER DEFAULT 0;
ALTER TABLE knowledge ADD COLUMN last_accessed TEXT DEFAULT '';
ALTER TABLE knowledge ADD COLUMN importance_weight REAL DEFAULT 0.5;
"""


def _get_db():
    """Open (and initialize if needed) the knowledge database."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")

    # Check if initialized
    cursor = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
    )
    if not cursor.fetchone():
        conn.executescript(SCHEMA_SQL)
        conn.executescript(FTS_SQL)
        conn.executescript(FTS_TRIGGERS)
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            ("schema_version", str(SCHEMA_VERSION))
        )
        conn.commit()
    else:
        # Run migrations
        _migrate(conn)

    return conn


def _migrate(conn):
    """Run schema migrations if needed."""
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    version = int(row["value"]) if row else 1

    if version < 2:
        # Add access tracking columns
        for line in MIGRATION_V2.strip().split("\n"):
            line = line.strip()
            if line and not line.startswith("--"):
                try:
                    conn.execute(line)
                except sqlite3.OperationalError:
                    pass  # Column already exists
        # Set initial importance_weight from confidence for existing entries
        conn.execute(
            "UPDATE knowledge SET importance_weight = MAX(0.3, confidence) "
            "WHERE importance_weight = 0.5 AND confidence > 0"
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '2')"
        )
        conn.commit()


# ---------------------------------------------------------------------------
# History tracking
# ---------------------------------------------------------------------------

def _record_access(conn, topic):
    """Record an access to a knowledge entry and update importance weight.

    Weight formula: starts at confidence (or 0.3 minimum), grows with access
    frequency, bounded at 1.0. Each access adds a diminishing increment.
    """
    now = _now()
    conn.execute(
        "UPDATE knowledge SET access_count = access_count + 1, last_accessed = ? WHERE topic = ?",
        (now, topic)
    )
    # Recalculate importance weight: base + log-scale access bonus
    # weight = min(1.0, base + 0.05 * ln(access_count + 1))  -- uses SQLite LN()
    conn.execute(
        "UPDATE knowledge SET importance_weight = MIN(1.0, "
        "MAX(0.3, confidence) + 0.05 * LN(access_count + 1)) "
        "WHERE topic = ?",
        (topic,)
    )


def _record_access_multi(conn, topics):
    """Record access for multiple topics at once."""
    for t in topics:
        _record_access(conn, t)


def _record_change(conn, knowledge_id, field, old_value, new_value):
    """Record a change to the history table."""
    if old_value == new_value:
        return
    conn.execute(
        "INSERT INTO knowledge_history (knowledge_id, field, old_value, new_value, changed_at, changed_by) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (knowledge_id, field, old_value, new_value, _now(), _who())
    )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_topics(args):
    """List all topics with one-line summaries (startup index)."""
    conn = _get_db()
    rows = conn.execute(
        "SELECT topic, summary FROM knowledge ORDER BY topic"
    ).fetchall()
    conn.close()

    if not rows:
        print("Knowledge store is empty.")
        return

    if args.json:
        print(json.dumps([{"topic": r["topic"], "summary": r["summary"]} for r in rows], indent=2))
    else:
        for r in rows:
            print(f"  {r['topic']}: {r['summary']}")


def cmd_query(args):
    """Get detail for a specific topic."""
    conn = _get_db()
    row = conn.execute(
        "SELECT topic, summary, detail, tags, confidence, evidence_type, verified, asserted_by FROM knowledge WHERE topic = ?",
        (args.topic,)
    ).fetchone()

    if not row:
        # Try fuzzy match
        rows = conn.execute(
            "SELECT topic, summary, detail, tags, confidence, evidence_type, verified, asserted_by FROM knowledge WHERE topic LIKE ?",
            (f"%{args.topic}%",)
        ).fetchall()
        if rows:
            _record_access_multi(conn, [r["topic"] for r in rows])
            conn.commit()
            conn.close()
            for r in rows:
                _print_entry(r, full=False)
        else:
            conn.close()
            print(f"No knowledge found for topic: {args.topic}")
        return

    _record_access(conn, row["topic"])
    conn.commit()
    conn.close()
    _print_entry(row, full=False)


def cmd_search(args):
    """FTS5 full-text search across all fields."""
    conn = _get_db()
    # Build FTS5 query — wrap each word in quotes for safety
    terms = args.text.strip()
    try:
        rows = conn.execute(
            "SELECT k.topic, k.summary, k.detail, k.tags, "
            "rank FROM knowledge_fts f "
            "JOIN knowledge k ON k.id = f.rowid "
            "WHERE knowledge_fts MATCH ? "
            "ORDER BY rank LIMIT ?",
            (terms, args.limit)
        ).fetchall()
    except sqlite3.OperationalError:
        # If FTS query syntax fails, fall back to simple LIKE
        rows = conn.execute(
            "SELECT topic, summary, detail, tags FROM knowledge "
            "WHERE topic LIKE ? OR summary LIKE ? OR detail LIKE ? "
            "ORDER BY topic LIMIT ?",
            (f"%{terms}%", f"%{terms}%", f"%{terms}%", args.limit)
        ).fetchall()

    if not rows:
        conn.close()
        print(f"No results for: {terms}")
        return

    _record_access_multi(conn, [r["topic"] for r in rows])
    conn.commit()
    conn.close()

    for r in rows:
        _print_entry(r, full=False)
        print()


def cmd_get(args):
    """Get full entry as JSON."""
    conn = _get_db()
    row = conn.execute(
        "SELECT * FROM knowledge WHERE topic = ?",
        (args.topic,)
    ).fetchone()

    if not row:
        conn.close()
        print(f"No knowledge found for topic: {args.topic}")
        return

    _record_access(conn, row["topic"])
    conn.commit()
    conn.close()

    entry = dict(row)
    entry["tags"] = json.loads(entry["tags"])
    print(json.dumps(entry, indent=2))


def cmd_add(args):
    """Add a new knowledge entry."""
    conn = _get_db()
    tags = json.dumps([t.strip() for t in args.tags.split(",") if t.strip()]) if args.tags else "[]"
    now = _now()
    confidence = args.confidence if hasattr(args, "confidence") and args.confidence is not None else 0.0
    evidence = args.evidence_type if hasattr(args, "evidence_type") and args.evidence_type else "model_only"
    verified = args.verified if hasattr(args, "verified") and args.verified else "unverified"
    asserted_by = args.asserted_by if hasattr(args, "asserted_by") and args.asserted_by else _who()
    try:
        conn.execute(
            "INSERT INTO knowledge (topic, summary, detail, full_text, source, tags, created, modified, "
            "confidence, evidence_type, verified, asserted_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (args.topic, args.summary, args.detail or "", args.full_text or "",
             args.source or "", tags, now, now,
             confidence, evidence, verified, asserted_by)
        )
        conn.commit()
        print(f"Added: {args.topic}")
    except sqlite3.IntegrityError:
        print(f"Topic already exists: {args.topic} (use 'update' to modify)")
    conn.close()


def cmd_update(args):
    """Update an existing knowledge entry."""
    conn = _get_db()
    row = conn.execute(
        "SELECT * FROM knowledge WHERE topic = ?",
        (args.topic,)
    ).fetchone()

    if not row:
        print(f"No knowledge found for topic: {args.topic}")
        conn.close()
        return

    updates = {}
    if args.summary:
        _record_change(conn, row["id"], "summary", row["summary"], args.summary)
        updates["summary"] = args.summary
    if args.detail:
        _record_change(conn, row["id"], "detail", row["detail"], args.detail)
        updates["detail"] = args.detail
    if args.full_text:
        _record_change(conn, row["id"], "full_text", row["full_text"], args.full_text)
        updates["full_text"] = args.full_text
    if args.tags:
        new_tags = json.dumps([t.strip() for t in args.tags.split(",") if t.strip()])
        _record_change(conn, row["id"], "tags", row["tags"], new_tags)
        updates["tags"] = new_tags
    if args.source:
        _record_change(conn, row["id"], "source", row["source"], args.source)
        updates["source"] = args.source
    if hasattr(args, "confidence") and args.confidence is not None:
        _record_change(conn, row["id"], "confidence", str(row["confidence"]), str(args.confidence))
        updates["confidence"] = args.confidence
    if hasattr(args, "evidence_type") and args.evidence_type:
        _record_change(conn, row["id"], "evidence_type", row["evidence_type"], args.evidence_type)
        updates["evidence_type"] = args.evidence_type
    if hasattr(args, "verified") and args.verified:
        _record_change(conn, row["id"], "verified", row["verified"], args.verified)
        updates["verified"] = args.verified
    if hasattr(args, "asserted_by") and args.asserted_by:
        _record_change(conn, row["id"], "asserted_by", row["asserted_by"], args.asserted_by)
        updates["asserted_by"] = args.asserted_by

    if not updates:
        print("Nothing to update.")
        conn.close()
        return

    updates["modified"] = _now()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [args.topic]
    conn.execute(f"UPDATE knowledge SET {set_clause} WHERE topic = ?", values)
    conn.commit()
    print(f"Updated: {args.topic}")
    conn.close()


def cmd_remove(args):
    """Remove a knowledge entry."""
    conn = _get_db()
    row = conn.execute("SELECT id FROM knowledge WHERE topic = ?", (args.topic,)).fetchone()
    if not row:
        print(f"No knowledge found for topic: {args.topic}")
        conn.close()
        return

    conn.execute("DELETE FROM knowledge_history WHERE knowledge_id = ?", (row["id"],))
    conn.execute("DELETE FROM knowledge WHERE id = ?", (row["id"],))
    conn.commit()
    print(f"Removed: {args.topic}")
    conn.close()


def cmd_tags(args):
    """List all tags, or list topics for a specific tag."""
    conn = _get_db()
    rows = conn.execute("SELECT topic, tags FROM knowledge ORDER BY topic").fetchall()
    conn.close()

    # Collect all tags
    tag_map = {}  # tag -> [topics]
    for r in rows:
        try:
            entry_tags = json.loads(r["tags"])
        except (json.JSONDecodeError, TypeError):
            entry_tags = []
        for t in entry_tags:
            tag_map.setdefault(t, []).append(r["topic"])

    if args.tag:
        # Show topics for a specific tag
        topics = tag_map.get(args.tag, [])
        if topics:
            print(f"Topics tagged '{args.tag}':")
            for t in topics:
                print(f"  - {t}")
        else:
            print(f"No topics tagged '{args.tag}'")
    else:
        # Show all tags with counts
        if not tag_map:
            print("No tags defined.")
            return
        for tag in sorted(tag_map):
            print(f"  {tag} ({len(tag_map[tag])})")


def cmd_history(args):
    """Show version history for a topic."""
    conn = _get_db()
    row = conn.execute("SELECT id FROM knowledge WHERE topic = ?", (args.topic,)).fetchone()
    if not row:
        print(f"No knowledge found for topic: {args.topic}")
        conn.close()
        return

    changes = conn.execute(
        "SELECT field, old_value, new_value, changed_at, changed_by "
        "FROM knowledge_history WHERE knowledge_id = ? ORDER BY changed_at DESC",
        (row["id"],)
    ).fetchall()
    conn.close()

    if not changes:
        print(f"No history for: {args.topic}")
        return

    print(f"History for '{args.topic}':")
    for c in changes:
        old_preview = (c["old_value"] or "")[:60]
        new_preview = (c["new_value"] or "")[:60]
        print(f"  [{c['changed_at']}] {c['changed_by']} changed {c['field']}")
        print(f"    was: {old_preview}")
        print(f"    now: {new_preview}")


def cmd_export(args):
    """Export all knowledge as JSON."""
    conn = _get_db()
    rows = conn.execute("SELECT * FROM knowledge ORDER BY topic").fetchall()
    conn.close()

    entries = []
    for r in rows:
        entry = dict(r)
        entry["tags"] = json.loads(entry["tags"])
        entries.append(entry)

    print(json.dumps(entries, indent=2))


def cmd_import_file(args):
    """Bulk import from a JSON file.

    Expected format: array of objects with at minimum 'topic' and 'summary'.
    """
    path = Path(args.file)
    if not path.exists():
        print(f"File not found: {path}")
        return

    with open(path) as f:
        entries = json.load(f)

    if not isinstance(entries, list):
        print("Expected a JSON array of objects.")
        return

    conn = _get_db()
    now = _now()
    added = 0
    skipped = 0

    for entry in entries:
        topic = entry.get("topic")
        summary = entry.get("summary")
        if not topic or not summary:
            skipped += 1
            continue

        tags = entry.get("tags", [])
        if isinstance(tags, list):
            tags = json.dumps(tags)
        elif isinstance(tags, str):
            tags = json.dumps([t.strip() for t in tags.split(",") if t.strip()])

        try:
            conn.execute(
                "INSERT INTO knowledge (topic, summary, detail, full_text, source, tags, created, modified) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (topic, summary, entry.get("detail", ""), entry.get("full_text", ""),
                 entry.get("source", ""), tags, now, now)
            )
            added += 1
        except sqlite3.IntegrityError:
            skipped += 1

    conn.commit()
    conn.close()
    print(f"Imported: {added} added, {skipped} skipped (duplicate or incomplete)")


def cmd_stats(args):
    """Show database stats."""
    conn = _get_db()
    total = conn.execute("SELECT COUNT(*) FROM knowledge").fetchone()[0]
    rows = conn.execute("SELECT tags FROM knowledge").fetchall()
    all_tags = set()
    for r in rows:
        try:
            tags = json.loads(r["tags"])
            all_tags.update(tags)
        except (json.JSONDecodeError, TypeError):
            pass

    history_count = conn.execute("SELECT COUNT(*) FROM knowledge_history").fetchone()[0]

    # Access tracking stats
    accessed = conn.execute("SELECT COUNT(*) FROM knowledge WHERE access_count > 0").fetchone()[0]
    total_accesses = conn.execute("SELECT COALESCE(SUM(access_count), 0) FROM knowledge").fetchone()[0]
    top_row = conn.execute(
        "SELECT topic, access_count FROM knowledge ORDER BY access_count DESC LIMIT 1"
    ).fetchone()
    avg_weight = conn.execute(
        "SELECT COALESCE(AVG(importance_weight), 0.5) FROM knowledge"
    ).fetchone()[0]
    never_accessed = total - accessed

    conn.close()

    db_size = DB_PATH.stat().st_size if DB_PATH.exists() else 0

    print(f"  Knowledge entries: {total}")
    print(f"  Unique tags: {len(all_tags)}")
    print(f"  History records: {history_count}")
    print(f"  Database size: {db_size:,} bytes")
    print(f"  Database path: {DB_PATH}")
    print(f"  --- Access tracking ---")
    print(f"  Entries accessed: {accessed}/{total}")
    print(f"  Never accessed: {never_accessed}")
    print(f"  Total accesses: {total_accesses}")
    if top_row and top_row["access_count"] > 0:
        print(f"  Most accessed: {top_row['topic']} ({top_row['access_count']}x)")
    print(f"  Avg importance weight: {avg_weight:.2f}")


def cmd_memory_health(args):
    """Show memory lifecycle tier breakdown.

    Tiers:
      Hot    — 5+ accesses in last 30 days
      Warm   — 1-4 accesses in last 30 days
      Cool   — no access in 60+ days
      Cold   — no access in 120+ days and low access count
      Forgotten — no access in 180+ days and very low access count
      Fresh  — everything else (recently added, not yet tiered)
    """
    conn = _get_db()
    now = datetime.now(timezone(timedelta(hours=-8)))
    rows = conn.execute(
        "SELECT topic, access_count, last_accessed, importance_weight, created "
        "FROM knowledge ORDER BY importance_weight DESC"
    ).fetchall()
    conn.close()

    tiers = {"hot": [], "warm": [], "cool": [], "cold": [], "forgotten": [], "fresh": []}

    for r in rows:
        count = r["access_count"] or 0
        last = r["last_accessed"]
        created = r["created"] or ""

        # Days since last access (or creation if never accessed)
        if last:
            try:
                last_dt = datetime.strptime(last, "%Y-%m-%dT%H:%M:%S").replace(
                    tzinfo=timezone(timedelta(hours=-8))
                )
                days_since_access = (now - last_dt).days
            except ValueError:
                days_since_access = 999
        else:
            days_since_access = None  # Never accessed

        # Days since creation
        if created:
            try:
                created_dt = datetime.strptime(created[:19], "%Y-%m-%dT%H:%M:%S").replace(
                    tzinfo=timezone(timedelta(hours=-8))
                )
                days_since_created = (now - created_dt).days
            except ValueError:
                days_since_created = 999
        else:
            days_since_created = 999

        if days_since_access is not None and days_since_access <= 30 and count >= 5:
            tiers["hot"].append(r)
        elif days_since_access is not None and days_since_access <= 30 and count >= 1:
            tiers["warm"].append(r)
        elif days_since_access is None and days_since_created <= 30:
            tiers["fresh"].append(r)  # Recently added, never accessed yet
        elif (days_since_access or days_since_created) > 180 and count <= 2:
            tiers["forgotten"].append(r)
        elif (days_since_access or days_since_created) > 120 and count <= 3:
            tiers["cold"].append(r)
        elif (days_since_access or days_since_created) > 60:
            tiers["cool"].append(r)
        else:
            tiers["fresh"].append(r)

    labels = {
        "hot": "🔥 Hot (5+ accesses, last 30 days)",
        "warm": "☀️  Warm (1-4 accesses, last 30 days)",
        "fresh": "🌱 Fresh (recently added)",
        "cool": "🌤  Cool (no access 60+ days)",
        "cold": "❄️  Cold (no access 120+ days, low count)",
        "forgotten": "🌫  Forgotten (no access 180+ days, very low count)",
    }

    total = len(rows)
    for tier in ["hot", "warm", "fresh", "cool", "cold", "forgotten"]:
        items = tiers[tier]
        pct = (len(items) / total * 100) if total else 0
        print(f"\n{labels[tier]} — {len(items)} ({pct:.0f}%)")
        if args.verbose:
            for r in items[:10]:
                count = r["access_count"] or 0
                weight = r["importance_weight"] or 0.5
                print(f"    {r['topic']} (access={count}, weight={weight:.2f})")
            if len(items) > 10:
                print(f"    ... and {len(items) - 10} more")

    print(f"\nTotal: {total}")


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def _print_entry(row, full=False):
    """Print a knowledge entry in readable format."""
    print(f"[{row['topic']}]")
    print(f"  {row['summary']}")
    detail = row["detail"] if "detail" in row.keys() else ""
    if detail:
        for line in detail.split("\n"):
            print(f"  {line}")
    tags_raw = row["tags"] if "tags" in row.keys() else "[]"
    try:
        tag_list = json.loads(tags_raw) if isinstance(tags_raw, str) else tags_raw
        if tag_list:
            print(f"  tags: {', '.join(tag_list)}")
    except (json.JSONDecodeError, TypeError):
        pass
    # Provenance fields (show if available and non-default)
    keys = row.keys() if hasattr(row, 'keys') else []
    if "confidence" in keys and row["confidence"]:
        conf = row["confidence"]
        ev = row["evidence_type"] if "evidence_type" in keys and row["evidence_type"] else "model_only"
        ver = row["verified"] if "verified" in keys and row["verified"] else "unverified"
        by = row["asserted_by"] if "asserted_by" in keys and row["asserted_by"] else ""
        parts = [f"confidence={conf:.1f}", ev, ver]
        if by:
            parts.append(f"by={by}")
        print(f"  provenance: [{', '.join(parts)}]")
    # Access tracking fields
    if "access_count" in keys and row["access_count"]:
        weight = row["importance_weight"] if "importance_weight" in keys else 0.5
        last = row["last_accessed"] if "last_accessed" in keys and row["last_accessed"] else "never"
        print(f"  access: {row['access_count']}x, weight={weight:.2f}, last={last}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Pequeno knowledge store",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command")

    # topics
    p_topics = sub.add_parser("topics", help="List all topics with summaries")
    p_topics.add_argument("--json", action="store_true", help="Output as JSON")

    # query
    p_query = sub.add_parser("query", help="Get detail for a topic")
    p_query.add_argument("--topic", required=True, help="Topic name (exact or partial)")

    # search
    p_search = sub.add_parser("search", help="FTS5 full-text search")
    p_search.add_argument("--text", required=True, help="Search terms")
    p_search.add_argument("--limit", type=int, default=10, help="Max results")

    # get
    p_get = sub.add_parser("get", help="Full entry as JSON")
    p_get.add_argument("--topic", required=True, help="Topic name (exact)")

    # add
    p_add = sub.add_parser("add", help="Add a new entry")
    p_add.add_argument("--topic", required=True)
    p_add.add_argument("--summary", required=True)
    p_add.add_argument("--detail", default="")
    p_add.add_argument("--full-text", default="")
    p_add.add_argument("--source", default="")
    p_add.add_argument("--tags", default="", help="Comma-separated tags")
    p_add.add_argument("--confidence", type=float, default=None, help="Confidence 0.0-1.0")
    p_add.add_argument("--evidence-type", default=None,
                       choices=["external_verified", "artifact_derived", "model_only"],
                       help="Evidence type per Provenance Contract")
    p_add.add_argument("--verified", default=None,
                       choices=["verified", "unverified", "disputed"])
    p_add.add_argument("--asserted-by", default=None, help="Who asserted this (forge, josh, mercury, etc.)")

    # update
    p_update = sub.add_parser("update", help="Update an existing entry")
    p_update.add_argument("--topic", required=True)
    p_update.add_argument("--summary", default=None)
    p_update.add_argument("--detail", default=None)
    p_update.add_argument("--full-text", default=None)
    p_update.add_argument("--source", default=None)
    p_update.add_argument("--tags", default=None, help="Comma-separated tags")
    p_update.add_argument("--confidence", type=float, default=None, help="Confidence 0.0-1.0")
    p_update.add_argument("--evidence-type", default=None,
                          choices=["external_verified", "artifact_derived", "model_only"])
    p_update.add_argument("--verified", default=None,
                          choices=["verified", "unverified", "disputed"])
    p_update.add_argument("--asserted-by", default=None)

    # remove
    p_remove = sub.add_parser("remove", help="Remove an entry")
    p_remove.add_argument("--topic", required=True)

    # tags
    p_tags = sub.add_parser("tags", help="List tags or topics by tag")
    p_tags.add_argument("--tag", default=None, help="Show topics for this tag")

    # history
    p_history = sub.add_parser("history", help="Version history for a topic")
    p_history.add_argument("--topic", required=True)

    # export
    sub.add_parser("export", help="Export all as JSON")

    # import-file
    p_import = sub.add_parser("import-file", help="Bulk import from JSON file")
    p_import.add_argument("--file", required=True, help="Path to JSON file")

    # stats
    sub.add_parser("stats", help="Database statistics")

    # memory-health
    p_health = sub.add_parser("memory-health", help="Memory lifecycle tier breakdown")
    p_health.add_argument("--verbose", "-v", action="store_true", help="Show entries in each tier")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        return

    commands = {
        "topics": cmd_topics,
        "query": cmd_query,
        "search": cmd_search,
        "get": cmd_get,
        "add": cmd_add,
        "update": cmd_update,
        "remove": cmd_remove,
        "tags": cmd_tags,
        "history": cmd_history,
        "export": cmd_export,
        "import-file": cmd_import_file,
        "stats": cmd_stats,
        "memory-health": cmd_memory_health,
    }

    commands[args.command](args)


if __name__ == "__main__":
    main()
