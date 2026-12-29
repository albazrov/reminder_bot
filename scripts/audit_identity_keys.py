#!/usr/bin/env python3
"""Inspect a disposable registry before and after the identity bootstrap. No live DB input."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def describe_table(db, table):
    columns = db.execute("SELECT * FROM pragma_table_xinfo(?) ORDER BY cid", (table,)).fetchall()
    primary = [r["name"] for r in sorted(columns, key=lambda r: r["pk"]) if r["pk"]]
    indexes = []
    for row in db.execute("SELECT * FROM pragma_index_list(?) ORDER BY name", (table,)):
        fields = db.execute("SELECT name FROM pragma_index_xinfo(?) WHERE key=1 ORDER BY seqno", (row["name"],))
        indexes.append({
            "name": row["name"], "columns": [c[0] for c in fields], "origin": row["origin"],
            "unique": bool(row["unique"]), "partial": bool(row["partial"]),
        })
    # A rowid primary key may have no entry in pragma_index_list.
    prefixes = [primary] + [i["columns"] for i in indexes if not i["partial"]]
    references = {}
    for row in db.execute("SELECT * FROM pragma_foreign_key_list(?) ORDER BY id, seq", (table,)):
        fk = references.setdefault(row["id"], {
            "parent": row["table"], "from": [], "to": [],
            "delete": row["on_delete"], "update": row["on_update"],
        })
        fk["from"].append(row["from"])
        fk["to"].append(row["to"])
    for fk in references.values():
        length = len(fk["from"])
        fk["index_candidate"] = not any(set(cols[:length]) == set(fk["from"]) for cols in prefixes)
    return {
        "columns": [r["name"] for r in columns], "primary": primary,
        "indexes": indexes, "references": list(references.values()),
    }


def schema(db):
    if db.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("foreign_keys is disabled on the registry connection")
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError("SQLite integrity check failed")
    tables = db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name")
    return {name: describe_table(db, name) for name, in tables}


def inspect_keys(tables):
    # Syntax only. In particular, a label in a key can also identify an alias or a task.
    labels = {"name", "old_name", "peer_name", "new_name", "local_name", "display_name",
              "short_name", "task", "task_name", "person_key", "label"}
    keys, references = [], []
    for name, table in tables.items():
        unique = [("PRIMARY KEY", table["primary"])]
        unique.extend((i["name"], i["columns"]) for i in table["indexes"] if i["unique"] and i["origin"] != "pk")
        for key, columns in unique:
            if labels.intersection(columns):
                keys.append({"table": name, "key": key, "columns": columns})
        for fk in table["references"]:
            if labels.intersection(fk["from"] + fk["to"]):
                references.append({"table": name, **fk})
    return {"label_keys": keys, "label_references": references}


def identity_blockers(report):
    """Report person and task keys separately from aliases and migration names."""
    technical = {"catalog_migrations", "group_reminder_migrations", "service_reminder_migrations",
                 "runtime_counters", "membership_aliases"}
    blockers = [
        f"{key['table']}({', '.join(key['columns'])})"
        for key in report["label_keys"] if key["table"] not in technical
    ]
    for ref in report["label_references"]:
        blockers.append(f"{ref['table']} -> {ref['parent']} ({', '.join(ref['from'])})")
    probe = report["roster_probe"]
    if not probe["inactive_after_removal"]:
        blockers.append("removed membership still active")
    if not probe["new_owner_after_unlinked_rejoin"]:
        blockers.append("unverified rejoin reused former identity")
    if not (probe["duplicate_rejected"] and probe["duplicate_unchanged"]):
        blockers.append("unresolved duplicate changed the roster")
    if report["distinct_namesake_users"] != 2:
        blockers.append("namesakes merged")
    roster = report["roster"]
    # One deliberately unbound Excel participant exists on both sides.
    if roster["different"] or roster["unlinked_legacy"] != roster["unlinked_catalog"]:
        blockers.append("unmatched roster records")
    return blockers


def roster_probe(registry):
    """Observe the public roster writer. A newer writer may reject ambiguous input."""
    from bot.excel_parser import RosterMember

    def unlinked():
        return [r for r in registry.list_service_members("sound") if r["name"] == "B" and r["in_list"]]

    def owners():
        with closing(registry._connect()) as db:
            return {r[0] for r in db.execute(
                "SELECT user_id FROM memberships WHERE service_id='sound' AND local_name='B' AND state='active'"
            )}

    before = owners()
    registry.sync_service_rosters({"sound": []})
    inactive = not owners()
    first = RosterMember("B", ("звук",))
    registry.sync_service_rosters({"sound": [first]})
    after = owners()
    prior = registry.list_service_members("sound")
    try:
        registry.sync_service_rosters({"sound": [first, RosterMember("B", ("сборка",))]})
    except ValueError:
        rejected = True
    else:
        rejected = False
    rows = unlinked()
    return {
        "inactive_after_removal": inactive,
        "new_owner_after_unlinked_rejoin": bool(before and after and before.isdisjoint(after)),
        "duplicate_rejected": rejected, "duplicate_rows_in_list": len(rows),
        "duplicate_unchanged": prior == registry.list_service_members("sound") and after == owners(),
        "only_last_tasks": len(rows) == 1 and rows[0]["tasks"] == ["сборка"],
    }


def audit(directory, revision, full):
    from bot.excel_parser import RosterMember
    from bot.identity_rehearsal import prepare_test_catalog
    from bot.service_registry import ServiceRegistry

    registry = ServiceRegistry(directory / "registry.sqlite3")
    registry.initialize(1001, -10001)
    with closing(registry._connect()) as db:
        initial = schema(db)

    # Two unrelated namesakes in different services and an unlinked Excel entry.
    registry.sync_service_rosters({"sound": [RosterMember("B", ("звук",))]})
    registry.bind_service_member(1001, "sound", "A", 111, tasks=["звук"])
    registry.bind_service_member(1001, "kitchen", "A", 222)
    comparison = prepare_test_catalog(registry, revision=revision)
    with closing(registry._connect()) as db:
        current = schema(db)
        owners = db.execute("SELECT count(DISTINCT user_id) FROM memberships WHERE local_name='A'").fetchone()[0]
        if (owners != 2 or comparison["different"] or comparison["matched"] != 2
                or comparison["unlinked_catalog"] != 1 or comparison["unlinked_legacy"] != 1):
            raise RuntimeError("Synthetic roster mismatch")
        plans = {}
        for table, columns in (
            ("service_members", ["service_id", "name"]),
            ("responsible_contacts", ["service_id", "task", "name"]),
            ("member_together", ["peer_service_id", "peer_name"]),
            ("memberships", ["service_id", "membership_id"]),
            ("service_members_by_id", ["service_id", "membership_id"]),
            ("responsible_contacts_by_id", ["service_id", "issue_id", "telegram_id"]),
            ("group_reminder_issues", ["service_id", "issue_id"]),
            ("user_reminder_texts", ["service_id", "issue_id"]),
            ("service_confirmations", ["service_id", "issue_id"]),
            ("service_replacements", ["service_id", "issue_id"]),
            ("username_bindings", ["service_id", "membership_id"]),
            ("issue_dependencies", ["service_id", "issue_id"]),
            ("membership_issues", ["service_id", "membership_id"]),
        ):
            label = table
            table = table.removesuffix("_by_id")
            if table in current and set(columns) <= set(current[table]["columns"]):
                predicate = " AND ".join(f"{column}=?" for column in columns)
                plans[label] = [row["detail"] for row in db.execute(
                    f"EXPLAIN QUERY PLAN SELECT * FROM {table} WHERE {predicate}", [None] * len(columns),
                )]
        ids = set(map(tuple, db.execute("SELECT service_id,membership_id,user_id FROM memberships")))
    registry.initialize(1001, -10001)
    if prepare_test_catalog(registry, revision=revision) != comparison:
        raise RuntimeError("Roster comparison changed on restart")
    with closing(registry._connect()) as db:
        if schema(db) != current or set(map(tuple, db.execute(
            "SELECT service_id,membership_id,user_id FROM memberships"
        ))) != ids:
            raise RuntimeError("Schema or membership identifiers changed on restart")
    probe = roster_probe(registry)
    with closing(registry._connect()) as db:
        if schema(db) != current:
            raise RuntimeError("Schema changed during the roster probe")
    report = {
        "head": revision, "sqlite": sqlite3.sqlite_version, "initial_tables": len(initial),
        "projected_tables": len(current), "foreign_keys": True, "integrity_check": "ok",
        "foreign_key_violations": 0, "restart_stable": True, "roster": comparison,
        "distinct_namesake_users": owners, "roster_probe": probe, "query_plans": plans, **inspect_keys(current),
    }
    if full:
        report.update(initial=initial, projected=current)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="include all table, index and foreign key metadata")
    parser.add_argument("--require-id-keys", action="store_true",
                        help="exit 2 on remaining person/task labels or unresolved roster records")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT))
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    scratch = ROOT / ".tmp" / "tests"
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as temporary:
        report = audit(Path(temporary), revision, args.full)
    report["identity_blockers"] = identity_blockers(report)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.require_id_keys and report["identity_blockers"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
