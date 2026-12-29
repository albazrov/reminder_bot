"""Transactional projection of legacy relationships onto the #198 catalog.

The legacy reader is still authoritative. Never use these records for access
control or delivery. The caller runs backfill_catalog first, owns the write
transaction and supplies its identity_operations row.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone

from .identity_catalog import _check_transaction, _json, legacy_task_keys

SOURCE_TABLES = frozenset({
    "service_members", "responsible_contacts", "service_tasks", "services", "service_display_names",
    "service_task_dependencies", "member_together", "service_member_exclusions", "readiness_settings",
    "readiness_runs", "readiness_answers", "replacement_polls", "replacement_poll_answers",
    "user_notification_prefs", "user_month_summaries", "user_reminder_texts", "user_reminder_schedules",
})


_MEMBER = "FOREIGN KEY(service_id,membership_id) REFERENCES memberships(service_id,membership_id)"
_ISSUE = "FOREIGN KEY(service_id,issue_id) REFERENCES issues(service_id,issue_id)"
_OWNER = """
    FOREIGN KEY(user_id,account_id) REFERENCES user_accounts(user_id,account_id),
    CHECK ((user_id IS NULL) = (account_id IS NULL))"""
_LOCAL_OWNER = f"""
    {_OWNER},
    FOREIGN KEY(service_id,membership_id,user_id) REFERENCES memberships(service_id,membership_id,user_id),
    CHECK ((membership_id IS NULL) = (user_id IS NULL))"""

# For periods the key identifies one open interval. Closing a period never
# overwrites its opening operation, even on leave/rejoin within the same second.
_PERIODS = {
    "membership_periods": (2, f"""
        service_id TEXT NOT NULL, membership_id INTEGER NOT NULL,
        {_MEMBER}"""),
    "membership_issue_periods": (4, f"""
        service_id TEXT NOT NULL, membership_id INTEGER NOT NULL, issue_id INTEGER NOT NULL,
        origin TEXT NOT NULL CHECK(origin IN ('roster','contact','same_week','implicit')),
        {_MEMBER}, {_ISSUE}"""),
    "together_links": (2, """
        service_id TEXT NOT NULL, membership_id INTEGER NOT NULL,
        peer_service_id TEXT NOT NULL, peer_membership_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL, peer_user_id INTEGER NOT NULL,
        created_by INTEGER NOT NULL, created_at TEXT NOT NULL,
        CHECK(membership_id < peer_membership_id AND user_id != peer_user_id),
        FOREIGN KEY(service_id,membership_id,user_id) REFERENCES memberships(service_id,membership_id,user_id),
        FOREIGN KEY(peer_service_id,peer_membership_id,peer_user_id)
            REFERENCES memberships(service_id,membership_id,user_id)"""),
    "identity_relation_review": (4, """
        service_id TEXT NOT NULL, source_table TEXT NOT NULL, source_key TEXT NOT NULL,
        reason TEXT NOT NULL, source_json TEXT NOT NULL"""),
}

# A row's first n fields form its key. All values are explicit projections,
# never SELECT * from a legacy table (notably no reminder bodies or templates).
_CURRENT = {
    "membership_aliases": (3, f"""
        service_id TEXT NOT NULL, membership_id INTEGER NOT NULL, name TEXT NOT NULL,
        short_name TEXT, source TEXT NOT NULL, in_list INTEGER NOT NULL,
        tasks_manual INTEGER NOT NULL, inherit_week_tasks INTEGER NOT NULL,
        day_offset INTEGER, month_min INTEGER, month_max INTEGER,
        PRIMARY KEY(service_id,membership_id,name), {_MEMBER}"""),
    "service_aliases": (2, """
        service_id TEXT NOT NULL REFERENCES services(id), position INTEGER NOT NULL, alias TEXT NOT NULL,
        PRIMARY KEY(service_id,position)"""),
    "issue_aliases": (3, f"""
        service_id TEXT NOT NULL, issue_id INTEGER NOT NULL, position INTEGER NOT NULL, alias TEXT NOT NULL,
        PRIMARY KEY(service_id,issue_id,position), {_ISSUE}"""),
    "identity_exclusions": (2, f"""
        service_id TEXT NOT NULL REFERENCES services(id), exclusion_id INTEGER NOT NULL,
        name TEXT NOT NULL, created_at TEXT NOT NULL, membership_id INTEGER,
        PRIMARY KEY(service_id,exclusion_id), {_MEMBER}"""),
    "issue_dependencies": (3, f"""
        service_id TEXT NOT NULL, issue_id INTEGER NOT NULL, anchor_issue_id INTEGER NOT NULL,
        position INTEGER NOT NULL, dependency_mode TEXT CHECK(dependency_mode IN ('preferred','required')),
        PRIMARY KEY(service_id,issue_id,anchor_issue_id), UNIQUE(service_id,issue_id,position),
        CHECK(issue_id != anchor_issue_id), {_ISSUE},
        FOREIGN KEY(service_id,anchor_issue_id) REFERENCES issues(service_id,issue_id)"""),
    "identity_readiness_settings": (1, """
        service_id TEXT PRIMARY KEY REFERENCES services(id), month_min INTEGER NOT NULL, month_max INTEGER,
        day_from INTEGER NOT NULL, day_to INTEGER NOT NULL, allocation_priority INTEGER NOT NULL,
        reverse_poll INTEGER NOT NULL, dates_only INTEGER NOT NULL, hide_poll_task_names INTEGER NOT NULL"""),
    "identity_polls": (3, f"""
        service_id TEXT NOT NULL REFERENCES services(id), kind TEXT NOT NULL, source_id TEXT NOT NULL,
        poll_id TEXT, status TEXT NOT NULL, month TEXT, event_date TEXT, issue_id INTEGER,
        dates_json TEXT, options_json TEXT, reverse_poll INTEGER, all_dates_option INTEGER,
        created_at TEXT NOT NULL, deadline TEXT, closed_at TEXT,
        chat_id INTEGER, message_id INTEGER, intro_message_id INTEGER, poll_stopped INTEGER,
        result_sent INTEGER, closed_announced INTEGER, old_name TEXT, old_telegram_id INTEGER,
        notice_message_id INTEGER, filled INTEGER,
        PRIMARY KEY(service_id,kind,source_id), CHECK(kind IN ('readiness','replacement')), {_ISSUE}"""),
    "identity_poll_issues": (5, f"""
        service_id TEXT NOT NULL, kind TEXT NOT NULL, source_id TEXT NOT NULL,
        option_position INTEGER NOT NULL, task_position INTEGER NOT NULL, issue_id INTEGER NOT NULL,
        PRIMARY KEY(service_id,kind,source_id,option_position,task_position),
        FOREIGN KEY(service_id,kind,source_id) REFERENCES identity_polls(service_id,kind,source_id)
            DEFERRABLE INITIALLY DEFERRED, {_ISSUE}"""),
    "identity_votes": (4, f"""
        service_id TEXT NOT NULL, kind TEXT NOT NULL, source_id TEXT NOT NULL, telegram_id INTEGER NOT NULL,
        dates_json TEXT, can INTEGER CHECK(can IN (0,1)), answered_at TEXT NOT NULL,
        user_id INTEGER, account_id INTEGER, membership_id INTEGER,
        PRIMARY KEY(service_id,kind,source_id,telegram_id),
        CHECK((kind='readiness' AND dates_json IS NOT NULL AND can IS NULL)
           OR (kind='replacement' AND dates_json IS NULL AND can IS NOT NULL)),
        FOREIGN KEY(service_id,kind,source_id) REFERENCES identity_polls(service_id,kind,source_id)
            DEFERRABLE INITIALLY DEFERRED, {_LOCAL_OWNER}"""),
    "identity_vote_choices": (5, f"""
        service_id TEXT NOT NULL, kind TEXT NOT NULL, source_id TEXT NOT NULL, telegram_id INTEGER NOT NULL,
        position INTEGER NOT NULL, choice TEXT NOT NULL, issue_id INTEGER,
        PRIMARY KEY(service_id,kind,source_id,telegram_id,position),
        FOREIGN KEY(service_id,kind,source_id,telegram_id)
            REFERENCES identity_votes(service_id,kind,source_id,telegram_id) DEFERRABLE INITIALLY DEFERRED,
        {_ISSUE}"""),
    "identity_notification_prefs": (2, f"""
        service_id TEXT NOT NULL REFERENCES services(id), telegram_id INTEGER NOT NULL,
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), user_id INTEGER, account_id INTEGER,
        membership_id INTEGER, PRIMARY KEY(service_id,telegram_id), {_LOCAL_OWNER}"""),
    "identity_month_summaries": (1, f"""
        telegram_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
        reminder_days INTEGER NOT NULL, reminder_time TEXT NOT NULL, updated_at TEXT NOT NULL,
        user_id INTEGER, account_id INTEGER, {_OWNER}"""),
    "identity_reminder_rules": (2, f"""
        service_id TEXT NOT NULL REFERENCES services(id), schedule_id INTEGER NOT NULL, text_id INTEGER NOT NULL,
        telegram_id INTEGER NOT NULL, issue_id INTEGER, reminder_days INTEGER NOT NULL,
        reminder_time TEXT NOT NULL, enabled INTEGER NOT NULL, origin TEXT NOT NULL,
        user_id INTEGER, account_id INTEGER, membership_id INTEGER,
        PRIMARY KEY(service_id,schedule_id), {_ISSUE}, {_LOCAL_OWNER}"""),
}

_RELATIONS = {**_PERIODS, **_CURRENT}
TABLES = frozenset(_RELATIONS) | {"identity_relation_changes"}


def _columns(db, table):
    return [row[1] for row in db.execute(f"PRAGMA table_info({table})")]


def create_schema(db: sqlite3.Connection) -> None:
    _check_transaction(db)
    for table, (n, definition) in _RELATIONS.items():
        if table in _PERIODS:
            definition = f"""
                period_id INTEGER PRIMARY KEY AUTOINCREMENT,
                opened_by TEXT NOT NULL REFERENCES identity_operations(operation_id),
                closed_by TEXT REFERENCES identity_operations(operation_id),
                valid_from TEXT NOT NULL, valid_to TEXT,
                {definition}, CHECK((closed_by IS NULL) = (valid_to IS NULL)),
                CHECK(valid_to IS NULL OR julianday(valid_to) >= julianday(valid_from))"""
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({definition})")
        if table in _PERIODS:
            columns = _columns(db, table)[5:5+n]
            db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {table}_current ON {table}"
                       f"({','.join(columns)}) WHERE valid_to IS NULL")
    db.execute("""CREATE TABLE IF NOT EXISTS identity_relation_changes (
        change_id INTEGER PRIMARY KEY AUTOINCREMENT,
        operation_id TEXT NOT NULL REFERENCES identity_operations(operation_id),
        service_id TEXT, relation TEXT NOT NULL, action TEXT NOT NULL
            CHECK(action IN ('baseline','insert','update','delete')),
        before_json TEXT, after_json TEXT,
        CHECK(before_json IS NOT NULL OR after_json IS NOT NULL)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS identity_changes_operation ON identity_relation_changes(operation_id)")
    db.execute("CREATE INDEX IF NOT EXISTS identity_changes_service ON identity_relation_changes(service_id,change_id)")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS together_links_peer
        ON together_links(peer_membership_id) WHERE valid_to IS NULL""")
    for event in ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS identity_changes_no_{event}
            BEFORE {event} ON identity_relation_changes
            BEGIN SELECT RAISE(ABORT,'Immutable relationship history'); END""")
    # Canonical ordering alone would still allow A-B and B-C. Dependencies
    # currently support one additional duty per service, which excludes cycles.
    for event in ("INSERT", "UPDATE"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS together_unique_{event}
            BEFORE {event} ON together_links WHEN NEW.valid_to IS NULL AND EXISTS (
                SELECT 1 FROM together_links WHERE valid_to IS NULL
                AND period_id != {'OLD.period_id' if event == 'UPDATE' else '-1'}
                AND (membership_id IN (NEW.membership_id,NEW.peer_membership_id)
                  OR peer_membership_id IN (NEW.membership_id,NEW.peer_membership_id)))
            BEGIN SELECT RAISE(ABORT,'Membership already paired'); END""")
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS dependency_single_duty_{event}
            BEFORE {event} ON issue_dependencies WHEN EXISTS (
                SELECT 1 FROM issue_dependencies WHERE service_id=NEW.service_id AND issue_id!=NEW.issue_id
                {'AND rowid!=OLD.rowid' if event == 'UPDATE' else ''})
            BEGIN SELECT RAISE(ABORT,'Multiple dependent duties'); END""")


def migrate_exclusion_key(db):
    """Carry the source row's ID forward. A legacy Excel block has no proven owner."""
    _check_transaction(db)
    if db.execute(
        "SELECT 1 FROM sqlite_schema s JOIN pragma_foreign_key_list(s.name) f "
        "WHERE s.type='table' AND lower(f.[table])='identity_exclusions' LIMIT 1"
    ).fetchone():
        raise sqlite3.IntegrityError("Неизвестная ссылка на исключение из состава.")
    rows = db.execute(
        "SELECT i.service_id,e.rowid,i.name,i.created_at FROM identity_exclusions i "
        "LEFT JOIN service_member_exclusions e USING(service_id,name,created_at)"
    ).fetchall()
    if any(row[1] is None for row in rows) or len(rows) != db.execute(
        "SELECT count(*) FROM service_member_exclusions"
    ).fetchone()[0]:
        raise sqlite3.IntegrityError("Расхождение исключений из состава.")
    db.execute("DROP TABLE identity_exclusions")
    create_schema(db)
    db.executemany(
        "INSERT INTO identity_exclusions(service_id,exclusion_id,name,created_at) VALUES (?,?,?,?)", rows,
    )


def _list(raw):
    try:
        values = json.loads(raw)
    except (ValueError, RecursionError, TypeError):
        return None
    if isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values):
        return values
    return None


def _instant(value):
    try:
        moment = datetime.fromisoformat(value)
        return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment
    except (TypeError, ValueError):
        return None


class _Projection:
    def __init__(self, db, baseline):
        self.db = db
        self.baseline = baseline
        self.actual = {}
        self.expected = {}
        self.columns = {}
        for table, (n, _) in _RELATIONS.items():
            columns = _columns(db, table)
            where = ""
            if table in _PERIODS:
                columns = columns[5:]
                where = " WHERE valid_to IS NULL"
            self.columns[table] = columns
            rows = db.execute(f"SELECT {','.join(columns)} FROM {table}{where}")
            self.actual[table] = {row[:n]: tuple(row) for row in rows}
            self.expected[table] = {}
        self.members = {}
        self.names = defaultdict(set)
        self.issues = {}
        self.references = {}
        self.changed_owners = defaultdict(dict)
        for service, key, member, closed in db.execute(
            "SELECT service_id, source_key, membership_id, retired_at FROM identity_sources "
            "WHERE source_table='service_members' AND membership_id IS NOT NULL AND retired_at IS NOT NULL "
            "ORDER BY source_id"
        ):
            self.changed_owners[service, json.loads(key)[0]][member] = _instant(closed)
        for service, table, key, member, issue, user, raw in db.execute(
            "SELECT service_id,source_table,source_key,membership_id,issue_id,user_id,source_json "
            "FROM identity_sources WHERE retired_at IS NULL AND source_table IN "
            "('service_members','responsible_contacts','service_tasks','service_task_dependencies',"
            "'readiness_runs','replacement_polls','user_reminder_texts')"
        ):
            parts = tuple(json.loads(key))
            if member is not None:
                name = json.loads(raw)["name"]
                self.names[service, name].add(member)
                if table == "service_members":
                    self.members[service, name] = (member, user)
            if table == "service_tasks":
                self.issues[service, parts[0]] = issue
            if issue is not None:
                self.references[service, table, parts] = issue

    def add(self, table, *row):
        key = row[:_RELATIONS[table][0]]
        self.expected[table][key] = row

    def review(self, service, table, key, reason, source):
        self.add("identity_relation_review", service, table, _json(key), reason, _json(source))

    def roster(self):
        for row in self.db.execute("SELECT service_id,membership_id FROM memberships WHERE state='active'"):
            self.add("membership_periods", *row)
        for row in self.db.execute(
            "SELECT mi.service_id,mi.membership_id,mi.issue_id,mi.origin FROM membership_issues mi "
            "JOIN memberships m USING(service_id,membership_id) JOIN issues i USING(service_id,issue_id) "
            "WHERE m.state='active' AND i.state='active'"
        ):
            self.add("membership_issue_periods", *row)
        short = {}
        previous = {
            (sid, name, label): member for sid, member, name, label, *_ in self.actual["membership_aliases"].values()
            if label is not None
        }
        scoped = "membership_id" in _columns(self.db, "service_display_names")
        field = "membership_id" if scoped else "NULL"
        seen_labels = set()
        for sid, name, label, assigned in self.db.execute(
            f"SELECT service_id,name,short_name,{field} FROM service_display_names"
        ):
            if (sid, name) in seen_labels:
                raise ValueError("Совпадают подписи участников. Проверьте короткие имена.")
            seen_labels.add((sid, name))
            candidates = self.names[sid, name]
            owner = previous.get((sid, name, label))
            blocked = self.actual["identity_relation_review"].get(
                (sid, "service_display_names", _json([name]), "ambiguous_alias")
            )
            # A label lacks an edit timestamp. If a previously ambiguous
            # namesake disappears, it still takes an explicit label change
            # to assign that short name to a particular person.
            if (len(candidates) != 1 or (scoped and assigned not in candidates)
                    or (owner is not None and owner not in candidates)
                    or (blocked and blocked[-1] == _json(label))):
                self.review(sid, "service_display_names", [name], "ambiguous_alias", label)
            else:
                short[sid, name] = label
        for sid, name, *settings in self.db.execute(
            "SELECT service_id,name,source,in_list,tasks_manual,week_tasks_json IS NULL,"
            "day_offset,month_min,month_max FROM service_members"
        ):
            if (sid, name) not in self.members:
                self.review(sid, "service_members", [name], "missing_membership", settings)
                continue
            member, _ = self.members[sid, name]
            self.add("membership_aliases", sid, member, name, short.get((sid, name)), *settings)
        for (sid, name), members in self.names.items():
            for member in members:
                if (sid, member, name) not in self.expected["membership_aliases"]:
                    self.add("membership_aliases", sid, member, name, short.get((sid, name)),
                             "contact", 0, 0, 1, None, None, None)
        # A registry may reconcile writes before startup finishes upgrading both schemas.
        if "exclusion_id" not in self.columns["identity_exclusions"]:
            fields = "service_id,name,created_at"
        elif "exclusion_id" in _columns(self.db, "service_member_exclusions"):
            fields = "service_id,exclusion_id,name,created_at,membership_id"
        else:
            fields = "service_id,rowid,name,created_at,NULL"
        for row in self.db.execute(f"SELECT {fields} FROM service_member_exclusions"):
            self.add("identity_exclusions", *row)
        for row in self.db.execute(
            "SELECT service_id,month_min,month_max,day_from,day_to,allocation_priority,"
            "reverse_poll,dates_only,hide_poll_task_names FROM readiness_settings"
        ):
            self.add("identity_readiness_settings", *row)
        for sid, task, raw in self.db.execute(
            "SELECT id,NULL,aliases_json FROM services UNION ALL SELECT service_id,name,aliases_json FROM service_tasks"
        ):
            aliases = _list(raw)
            if aliases is None:
                self.review(sid, "services" if task is None else "service_tasks", [task], "invalid_aliases", raw)
                continue
            for index, alias in enumerate(aliases):
                if task is None:
                    self.add("service_aliases", sid, index, alias)
                elif (sid, task) in self.issues:
                    self.add("issue_aliases", sid, self.issues[sid, task], index, alias)
                else:
                    self.review(sid, "service_tasks", [task], "unknown_issue", raw)

    def dependencies(self):
        rows = self.db.execute(
            "SELECT service_id,task,anchors_json,dependency_mode FROM service_task_dependencies"
        ).fetchall()
        counts = Counter(row[0] for row in rows)
        for sid, task, raw, mode in rows:
            duty = self.issues.get((sid, task))
            anchors = _list(raw) or []
            ids = [self.references.get((sid, "service_task_dependencies", (task, "anchors_json", name)))
                   for name in anchors]
            if (counts[sid] != 1 or not anchors or not duty or duty in ids or None in ids
                    or len(ids) != len(set(ids)) or mode not in (None, "preferred", "required")
                    or any(self.issues.get((sid, name)) != issue for name, issue in zip(anchors, ids))):
                self.review(sid, "service_task_dependencies", [task], "invalid_dependency", [raw, mode])
                continue
            for index, anchor in enumerate(ids):
                self.add("issue_dependencies", sid, duty, anchor, index, mode)

    def pairs(self):
        rows = {}
        peers = defaultdict(set)
        for sid, name, other, label, actor, created in self.db.execute(
            "SELECT service_id,name,peer_service_id,peer_name,created_by,created_at FROM member_together"
        ):
            a, b = (sid, name), (other, label)
            rows[a] = (b, actor, created)
            if a in self.members and b in self.members:
                left, right = self.members[a][0], self.members[b][0]
                peers[left].add(right)
                peers[right].add(left)
        seen = set()
        for a, (b, actor, created) in rows.items():
            left, user = self.members.get(a, (None, None))
            right, peer = self.members.get(b, (None, None))
            if (left is None or right is None or rows.get(b) != (a, actor, created)
                    or user == peer or len(peers[left]) != 1 or len(peers[right]) != 1):
                self.review(a[0], "member_together", [a[1]], "invalid_pair", [*b, actor, created])
                continue
            # The foreign key in the legacy pair points to a roster *row*.
            # After a rebind or unverified rejoin that row may denote a new
            # person. Only a later explicit pair edit can establish the link.
            effective = _instant(created)
            if any(
                self.members[endpoint][0] != former and (
                    not closed or not effective or effective.replace(microsecond=0) <= closed
                )
                for endpoint in (a, b)
                for former, closed in self.changed_owners[endpoint].items()
            ):
                self.review(a[0], "member_together", [a[1]], "pair_owner_changed", [*b, actor, created])
                continue
            if left < right:
                if left in seen:
                    self.review(a[0], "member_together", [a[1]], "duplicate_pair", [*b, actor, created])
                    continue
                seen.add(left)
                self.add("together_links", a[0], left, b[0], right, user, peer, actor, created)

    def owners(self):
        self.accounts = defaultdict(list)
        self.intervals = defaultdict(list)
        self.active = {}
        for external, user, account, start, end in self.db.execute(
            "SELECT external_id,user_id,account_id,valid_from,valid_to FROM user_accounts WHERE provider='telegram'"
        ):
            self.accounts[str(external)].append((user, account, _instant(start), _instant(end)))
            if end is None:
                self.active[None, str(external)] = (user, account)
        for sid, external, user, account, member in self.db.execute(
            "SELECT m.service_id,a.external_id,m.user_id,a.account_id,m.membership_id "
            "FROM memberships m JOIN user_accounts a USING(user_id) WHERE m.state='active' "
            "AND a.provider='telegram' AND a.valid_to IS NULL"
        ):
            self.active[sid, str(external)] = (user, account, member)
        for sid, user, member, start, end in self.db.execute(
            "SELECT p.service_id,m.user_id,p.membership_id,p.valid_from,p.valid_to "
            "FROM membership_periods p JOIN memberships m USING(service_id,membership_id)"
        ):
            self.intervals[sid, user].append((member, _instant(start), _instant(end)))

    def owner(self, sid, telegram, at):
        # Half-open intervals. Reject ambiguous periods, including a history
        # without an observed membership in the specific poll's service.
        candidates = []
        for user, account, start, end in self.accounts[str(telegram)]:
            if start is None or at < start or (end is not None and at >= end):
                continue
            if sid is None:
                candidates.append((user, account))
            else:
                for member, joined, left in self.intervals[sid, user]:
                    if joined is not None and joined <= at and (left is None or at < left):
                        candidates.append((user, account, member))
        if len(candidates) == 1:
            return candidates[0]
        return (None, None) if sid is None else (None, None, None)

    def attributed(self, table, row, sid, telegram, *, at=None):
        n = _CURRENT[table][0]
        key = row[:n]
        previous = self.actual[table].get(key)
        nulls = (None, None) if sid is None else (None, None, None)
        owner = nulls
        live_vote = table == "identity_votes" and key == getattr(self.db, "live_ballot", None)
        if previous and previous[:len(row)] == row and not (live_vote and self.db.new_ballot_period):
            # Never transfer an unchanged vote or inherited preferences to
            # today's owner. valid_to in v1 is only second-precise, so a
            # later unbind must not erase the identity observed at vote time.
            owner = previous[len(row):]
            if owner[0] is not None and not any(
                (user, account) == owner[:2] for user, account, *_ in self.accounts[str(telegram)]
            ):
                owner = nulls
        elif not self.baseline:
            if at is None or live_vote:
                owner = self.active.get((sid, str(telegram)), nulls)
            elif (when := _instant(at)) is not None:
                owner = self.owner(sid, telegram, when)
        if table != "identity_votes" and owner[0] is not None:
            # A preference is active state, not evidence that a new account
            # owner consented to notifications. Never revive stale settings.
            if owner != self.active.get((sid, str(telegram))):
                owner = nulls
        if owner[0] is None:
            self.review(sid or "", table, key, "unverified_owner", row)
        self.add(table, *row, *owner)

    def poll_issues(self, sid, run, raw):
        try:
            options = json.loads(raw)
            if not isinstance(options, list):
                raise ValueError
            for index, option in enumerate(options):
                if isinstance(option, str):
                    continue
                if not isinstance(option, dict) or not isinstance(option.get("tasks", []), list):
                    raise ValueError
                tasks = option.get("tasks", [])
                if option.get("task") and option["task"] not in tasks:
                    tasks = [option["task"], *tasks]
                for position, task in enumerate(tasks):
                    if not isinstance(task, str):
                        raise ValueError
                    issue = self.references.get((sid, "readiness_runs", (run, "options_json", task)))
                    if issue is None:
                        self.review(sid, "readiness_runs", [run, index, position], "unknown_issue", task)
                    else:
                        self.add("identity_poll_issues", sid, "readiness", str(run), index, position, issue)
        except (ValueError, RecursionError, TypeError):
            self.review(sid, "readiness_runs", [run], "invalid_options", raw)

    def polls(self):
        aggregate = legacy_task_keys(self.db)
        for sid, run, *settings in self.db.execute(
            "SELECT service_id,id,poll_id,status,month,dates_json,options_json,reverse_poll,"
            "all_dates_option,created_at,deadline,closed_at,chat_id,message_id,intro_message_id,"
            "poll_stopped,result_sent,closed_announced FROM readiness_runs"
        ):
            poll, status, month, dates, options, *details = settings
            self.add("identity_polls", sid, "readiness", str(run), poll, status, month, None, None,
                     dates, options, *details, None, None, None, None)
            self.poll_issues(sid, run, options)
        for sid, poll, task, status, day, created, deadline, chat, message, *details in self.db.execute(
            "SELECT service_id,poll_id,task,status,event_date,created_at,deadline,chat_id,message_id,"
            "old_name,old_telegram_id,notice_message_id,filled FROM replacement_polls"
        ):
            key = (task,) if aggregate else (poll, task)
            issue = self.references.get((sid, "replacement_polls", key))
            if issue is None:
                self.review(sid, "replacement_polls", [poll], "unknown_issue", task)
            self.add("identity_polls", sid, "replacement", poll, poll, status, None, day, issue,
                     None, None, None, None, created, deadline, None, chat, message,
                     None, None, None, None, *details)
        for sid, run, telegram, raw, answered in self.db.execute(
            "SELECT r.service_id,a.run_id,a.telegram_id,a.dates_json,a.answered_at "
            "FROM readiness_answers a JOIN readiness_runs r ON r.id=a.run_id"
        ):
            key = (sid, "readiness", str(run), telegram)
            self.attributed("identity_votes", (*key, raw, None, answered), sid, telegram, at=answered)
            choices = _list(raw)
            if choices is None:
                self.review(sid, "readiness_answers", [run, telegram], "invalid_choices", raw)
                continue
            for index, choice in enumerate(choices):
                # See readiness.option_parts. Old answers can contain plain
                # dates or the all/none sentinels. Keep both forms verbatim.
                _, separator, task = choice.partition("\x1f")
                issue = None
                if separator:
                    issue = self.references.get((sid, "readiness_runs", (run, "options_json", task)))
                    if issue is None:
                        self.review(sid, "readiness_answers", [run, telegram, index], "unknown_issue", choice)
                self.add("identity_vote_choices", *key, index, choice, issue)
        for sid, poll, telegram, can, answered in self.db.execute(
            "SELECT p.service_id,a.poll_id,a.telegram_id,a.can,a.answered_at "
            "FROM replacement_poll_answers a JOIN replacement_polls p USING(poll_id)"
        ):
            self.attributed("identity_votes", (sid, "replacement", poll, telegram, None, can, answered),
                            sid, telegram, at=answered)

    def preferences(self):
        for row in self.db.execute("SELECT service_id,actor_id,enabled FROM user_notification_prefs"):
            self.attributed("identity_notification_prefs", tuple(row), row[0], row[1])
        for row in self.db.execute(
            "SELECT telegram_id,enabled,reminder_days,reminder_time,updated_at FROM user_month_summaries"
        ):
            self.attributed("identity_month_summaries", tuple(row), None, row[0], at=row[4])
        aggregate = legacy_task_keys(self.db)
        for sid, rule, text, telegram, task, *settings in self.db.execute(
            "SELECT t.service_id,s.id,t.id,t.actor_id,t.task,s.reminder_days,s.reminder_time,s.enabled,s.origin "
            "FROM user_reminder_schedules s JOIN user_reminder_texts t ON t.id=s.text_id"
        ):
            key = (task,) if aggregate else (text, task)
            issue = self.references.get((sid, "user_reminder_texts", key))
            if issue is None:
                self.review(sid, "user_reminder_schedules", [rule], "unknown_issue", task)
            self.attributed("identity_reminder_rules", (sid, rule, text, telegram, issue, *settings),
                            sid, telegram)

    def changes(self):
        self.roster()
        self.dependencies()
        self.pairs()
        self.owners()
        self.polls()
        self.preferences()
        for table in _RELATIONS:
            old, new = self.actual[table], self.expected[table]
            for key in sorted(old.keys() | new.keys()):
                if old.get(key) != new.get(key):
                    yield table, key, old.get(key), new.get(key)


def discrepancies(db: sqlite3.Connection) -> list[dict]:
    """Read-only comparison. Never include a key, label or Telegram ID in reports."""
    counts = Counter(table for table, *_ in _Projection(db, False).changes())
    return [{"table": table, "different": count} for table, count in sorted(counts.items())]


def sync(db: sqlite3.Connection, operation_id: str, baseline: bool = False) -> dict[str, int]:
    """Close removed intervals before opening any, so a swap is atomic."""
    _check_transaction(db)
    operation = db.execute(
        "SELECT created_at FROM identity_operations WHERE operation_id=?", (operation_id,)
    ).fetchone()
    if not operation:
        raise sqlite3.IntegrityError("Missing identity operation")
    observed = operation[0]
    projection = _Projection(db, baseline)
    changes = list(projection.changes())
    for table, key, before, _ in reversed(changes):
        if before is None:
            continue
        where = " AND ".join(f"{name}=?" for name in projection.columns[table][:len(key)])
        if table in _PERIODS:
            db.execute(f"UPDATE {table} SET valid_to=?,closed_by=? WHERE {where} AND valid_to IS NULL",
                       (observed, operation_id, *key))
        else:
            db.execute(f"DELETE FROM {table} WHERE {where}", key)
    for table, key, before, after in changes:
        columns = projection.columns[table]
        if after is not None:
            names, values = columns, after
            if table in _PERIODS:
                names = ["opened_by", "valid_from", *names]
                values = (operation_id, observed, *after)
            db.execute(f"INSERT INTO {table}({','.join(names)}) VALUES ({','.join('?' for _ in values)})", values)
        action = "delete" if after is None else "update" if before is not None else "baseline" if baseline else "insert"
        db.execute(
            "INSERT INTO identity_relation_changes(operation_id,service_id,relation,action,before_json,after_json) "
            "VALUES (?,?,?,?,?,?)",
            (operation_id, key[0] if columns[0] == "service_id" else None, table, action,
             _json(dict(zip(columns, before))) if before else None,
             _json(dict(zip(columns, after))) if after else None),
        )
    return dict(Counter(table for table, *_ in changes))
