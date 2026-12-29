"""Upgrade the projected roster in the caller's transaction.

One membership can have several source rows (aliases with different tasks).
Keep their rowids, including the ordering used by older editors. The catalog
owns membership allocation. A new source's temporary zero cannot commit
because of the deferred foreign key. Display names in a pair are compatibility
snapshots for older readers, checked against both scoped row identifiers.
"""
from __future__ import annotations

from . import identity_catalog


class MemberKeyError(RuntimeError):
    """The roster cannot be reconciled safely. Do not include private labels."""


_ROSTER = ("service_id", "name", "telegram_id", "username", "tasks_json", "in_list", "source",
           "tasks_manual", "day_offset", "month_min", "month_max", "week_tasks_json", "updated_at")
_PAIRS = ("service_id", "name", "peer_service_id", "peer_name", "created_by", "created_at")

_DDL = (
    """CREATE TABLE service_members (
        service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        telegram_id INTEGER CHECK (telegram_id IS NULL OR telegram_id > 0),
        username TEXT NOT NULL DEFAULT '',
        tasks_json TEXT NOT NULL DEFAULT '[]',
        in_list INTEGER NOT NULL DEFAULT 0 CHECK (in_list IN (0, 1)),
        source TEXT NOT NULL CHECK (source IN ('excel', 'manual', 'legacy')),
        tasks_manual INTEGER NOT NULL DEFAULT 0,
        day_offset INTEGER,
        month_min INTEGER,
        month_max INTEGER,
        week_tasks_json TEXT,
        updated_at TEXT NOT NULL,
        rowid INTEGER PRIMARY KEY,
        membership_id INTEGER NOT NULL DEFAULT 0,
        UNIQUE (service_id, membership_id, rowid),
        FOREIGN KEY (service_id, membership_id) REFERENCES memberships(service_id, membership_id)
            DEFERRABLE INITIALLY DEFERRED
    )""",
    "CREATE INDEX roster_label ON service_members(service_id, name)",
    """CREATE TABLE member_together (
        service_id TEXT NOT NULL,
        name TEXT NOT NULL,
        peer_service_id TEXT NOT NULL,
        peer_name TEXT NOT NULL,
        created_by INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        membership_id INTEGER NOT NULL,
        peer_membership_id INTEGER NOT NULL,
        roster_row INTEGER NOT NULL,
        peer_row INTEGER NOT NULL,
        PRIMARY KEY (service_id, membership_id),
        UNIQUE (peer_service_id, peer_membership_id),
        CHECK (membership_id != peer_membership_id),
        FOREIGN KEY (service_id, membership_id, roster_row)
            REFERENCES service_members(service_id, membership_id, rowid) ON DELETE CASCADE,
        FOREIGN KEY (peer_service_id, peer_membership_id, peer_row)
            REFERENCES service_members(service_id, membership_id, rowid) ON DELETE CASCADE,
        UNIQUE (service_id, membership_id, roster_row, peer_service_id, peer_membership_id, peer_row,
                created_by, created_at),
        FOREIGN KEY (peer_service_id, peer_membership_id, peer_row, service_id, membership_id, roster_row,
                     created_by, created_at)
            REFERENCES member_together(service_id, membership_id, roster_row,
                                       peer_service_id, peer_membership_id, peer_row, created_by, created_at)
            DEFERRABLE INITIALLY DEFERRED
    )""",
    """CREATE TRIGGER roster_rename AFTER UPDATE OF name ON service_members WHEN NEW.name != OLD.name BEGIN
        UPDATE member_together SET name=NEW.name WHERE roster_row=NEW.rowid;
        UPDATE member_together SET peer_name=NEW.name WHERE peer_row=NEW.rowid;
    END""",
    *(f"""CREATE TRIGGER roster_pair_{verb.lower()} BEFORE {verb} ON member_together
        WHEN NOT EXISTS (
            SELECT 1 FROM service_members a JOIN memberships m USING(service_id,membership_id)
            JOIN service_members b ON b.rowid=NEW.peer_row
            JOIN memberships p ON p.service_id=b.service_id AND p.membership_id=b.membership_id
            WHERE a.rowid=NEW.roster_row AND a.service_id=NEW.service_id AND a.name=NEW.name
            AND a.membership_id=NEW.membership_id AND b.service_id=NEW.peer_service_id
            AND b.membership_id=NEW.peer_membership_id AND b.name=NEW.peer_name AND p.user_id!=m.user_id
        ) BEGIN SELECT RAISE(ABORT,'Invalid membership pair'); END""" for verb in ("INSERT", "UPDATE")),
    """CREATE TABLE service_display_names (
        service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        short_name TEXT NOT NULL,
        display_id INTEGER PRIMARY KEY AUTOINCREMENT,
        membership_id INTEGER,
        FOREIGN KEY (service_id,membership_id) REFERENCES memberships(service_id,membership_id)
    )""",
    "CREATE INDEX display_membership ON service_display_names(service_id,membership_id)",
    "CREATE INDEX display_label ON service_display_names(service_id,name)",
    """CREATE TABLE service_member_exclusions (
        service_id TEXT NOT NULL REFERENCES services(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        exclusion_id INTEGER PRIMARY KEY AUTOINCREMENT,
        membership_id INTEGER,
        FOREIGN KEY (service_id,membership_id) REFERENCES memberships(service_id,membership_id)
    )""",
    "CREATE INDEX exclusion_membership ON service_member_exclusions(service_id,membership_id)",
    "CREATE INDEX exclusion_label ON service_member_exclusions(service_id,name)",
    """CREATE TABLE member_key_migrations (
        version INTEGER PRIMARY KEY CHECK(version=1),
        pending INTEGER REFERENCES identity_write_guard(id) DEFERRABLE INITIALLY DEFERRED
    )""",
    # A previous dual writer can clear identity_pending without refreshing
    # membership IDs. Refuse a stale ownership change at its COMMIT.
    """CREATE TRIGGER roster_owner_changed AFTER UPDATE OF telegram_id,name,in_list,source ON service_members
        WHEN NEW.telegram_id IS NOT OLD.telegram_id OR NEW.name != OLD.name
          OR NEW.in_list != OLD.in_list OR NEW.source != OLD.source BEGIN
        UPDATE member_key_migrations SET pending=1 WHERE pending IS NULL;
    END""",
)


def installed(db):
    return bool(db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='member_key_migrations'"
    ).fetchone())


def roster_row(db, service, name):
    """Compatibility lookup for a label-only operation inside a locked transaction."""
    return _label_row(db, "service_members", service, name)


def _owners(db):
    """Use only the current source, scoped to the service and its observed account."""
    result = {}
    seen = set()
    for key, service, name, member, account, observed, account_id in db.execute(
        "SELECT r.rowid,r.service_id,r.name,m.membership_id,r.telegram_id,a.external_id,x.account_id "
        "FROM service_members r LEFT JOIN identity_sources x ON x.service_id=r.service_id "
        "AND x.source_table='service_members' AND x.source_key=json_array(r.name) AND x.retired_at IS NULL "
        "LEFT JOIN memberships m ON m.service_id=x.service_id AND m.membership_id=x.membership_id "
        "AND m.user_id=x.user_id LEFT JOIN user_accounts a ON a.account_id=x.account_id "
        "AND a.user_id=x.user_id AND a.provider='telegram' AND a.valid_to IS NULL"
    ):
        if (service, name) in seen:
            raise ValueError("Уточните участника. В составе совпадают имена.")
        seen.add((service, name))
        if (not member or (account is None) != (account_id is None)
                or observed != (str(account) if account is not None else None)):
            raise MemberKeyError("Не подтверждён владелец строки состава.")
        result[key] = member
    return result


def _verify(db):
    actual = {sql for sql, in db.execute(
        "SELECT sql FROM sqlite_schema WHERE tbl_name IN "
        "('member_key_migrations','service_members','member_together',"
        "'service_display_names','service_member_exclusions') "
        "AND sql IS NOT NULL AND name NOT GLOB 'identity_track_*'"
    )}
    if actual != set(_DDL) or [r[0] for r in db.execute("SELECT version FROM member_key_migrations")] != [1]:
        raise MemberKeyError("Неизвестная версия схемы состава.")
    if _owners(db) != dict(db.execute("SELECT rowid,membership_id FROM service_members")):
        raise MemberKeyError("Изменился владелец строки состава.")
    if db.execute(
        "SELECT 1 FROM member_together p JOIN service_members a ON a.rowid=p.roster_row "
        "JOIN service_members b ON b.rowid=p.peer_row WHERE a.name!=p.name OR b.name!=p.peer_name LIMIT 1"
    ).fetchone() or db.execute("PRAGMA foreign_key_check").fetchone():
        raise MemberKeyError("Нарушена целостность состава или пар.")


def prepare(db):
    """Run after projection validation and baseline, under BEGIN IMMEDIATE."""
    identity_catalog._check_transaction(db)
    if installed(db):
        _verify(db)
        return
    for table, fields in (("service_members", _ROSTER), ("member_together", _PAIRS),
                          ("service_display_names", ("service_id", "name", "short_name")),
                          ("service_member_exclusions", ("service_id", "name", "created_at"))):
        if {r[1] for r in db.execute(f"PRAGMA table_xinfo({table})")} != set(fields):
            raise MemberKeyError("Неизвестная структура исходной таблицы состава.")
    if db.execute(
        "SELECT 1 FROM sqlite_schema s JOIN pragma_foreign_key_list(s.name) f "
        "WHERE s.type='table' AND f.[table] IN ('service_members','member_together',"
        "'service_display_names','service_member_exclusions') "
        "AND s.name!='member_together' LIMIT 1"
    ).fetchone():
        raise MemberKeyError("Неизвестная ссылка на состав.")
    if db.execute("SELECT 1 FROM identity_relation_review WHERE source_table='member_together' "
                  "AND valid_to IS NULL").fetchone():
        raise MemberKeyError("Проверьте неоднозначные пары до переноса состава.")
    triggers = {}
    for kind, name, sql in db.execute(
        "SELECT type,name,sql FROM sqlite_schema WHERE tbl_name IN ('service_members','member_together',"
        "'service_display_names','service_member_exclusions') "
        "AND type!='table' AND sql IS NOT NULL"
    ):
        if kind != "trigger" or not name.startswith("identity_track_"):
            raise MemberKeyError("Неизвестный индекс или триггер состава.")
        triggers[name] = sql
    if len(triggers) != 12:
        raise MemberKeyError("Отсутствуют триггеры изменений состава.")
    owners = _owners(db)
    roster = db.execute(f"SELECT rowid,{','.join(_ROSTER)} FROM service_members").fetchall()
    pairs = db.execute(f"SELECT rowid,{','.join(_PAIRS)} FROM member_together").fetchall()
    by_label = {(r[1], r[2]): r[0] for r in roster}
    # Only an unambiguous alias from the validated projection has an owner.
    # An Excel exclusion predating the catalog blocks the source label, but
    # does not prove which historical participant was excluded.
    aliases = db.execute(
        "SELECT d.rowid,d.service_id,d.name,d.short_name,"
        "(SELECT CASE WHEN count(*)=1 THEN min(a.membership_id) END FROM membership_aliases a "
        "WHERE a.service_id=d.service_id AND a.name=d.name AND a.short_name=d.short_name) "
        "FROM service_display_names d"
    ).fetchall()
    exclusions = db.execute(
        "SELECT rowid,service_id,name,created_at FROM service_member_exclusions"
    ).fetchall()
    db.execute("DROP TABLE service_display_names")
    db.execute("DROP TABLE service_member_exclusions")
    db.execute("DROP TABLE member_together")
    db.execute("DROP TABLE service_members")
    for sql in _DDL:
        db.execute(sql)
    db.executemany(
        f"INSERT INTO service_members(rowid,{','.join(_ROSTER)},membership_id) "
        f"VALUES ({','.join('?' for _ in range(len(_ROSTER)+2))})",
        ((*r, owners[r[0]]) for r in roster),
    )
    for row in pairs:
        left, right = by_label[row[1], row[2]], by_label[row[3], row[4]]
        _insert(db, row[0], row[1:], owners[left], owners[right], left, right)
    db.executemany("INSERT INTO service_display_names(display_id,service_id,name,short_name,membership_id) "
                   "VALUES (?,?,?,?,?)", aliases)
    db.executemany("INSERT INTO service_member_exclusions(exclusion_id,service_id,name,created_at) "
                   "VALUES (?,?,?,?)", exclusions)
    for sql in triggers.values():
        db.execute(sql)
    db.execute("INSERT INTO member_key_migrations(version) VALUES (1)")
    _verify(db)


def refresh(db):
    """Complete new rows and verified owner transitions before projection and COMMIT."""
    if not installed(db):
        return
    owners = _owners(db)
    for key, current in db.execute("SELECT rowid,membership_id FROM service_members").fetchall():
        if current == owners[key]:
            continue
        if current and db.execute(
            "SELECT 1 FROM member_together WHERE roster_row=? OR peer_row=?", (key, key),
        ).fetchone():
            raise ValueError("Сначала проверьте и снимите связь «Вместе» у прежнего участника.")
        db.execute("UPDATE service_members SET membership_id=? WHERE rowid=?", (owners[key], key))
    db.execute("UPDATE member_key_migrations SET pending=NULL WHERE pending IS NOT NULL")


def _insert(db, key, fields, left, right, row, peer):
    db.execute(
        "INSERT INTO member_together(rowid,service_id,name,peer_service_id,peer_name,created_by,created_at,"
        "membership_id,peer_membership_id,roster_row,peer_row) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (key, *fields, left, right, row, peer),
    )


def insert_pair(db, service, name, other, label, actor, now):
    rows = [(service, name, other, label, actor, now), (other, label, service, name, actor, now)]
    if not installed(db):
        db.executemany("INSERT INTO member_together VALUES (?,?,?,?,?,?)", rows)
        return
    if db.execute("SELECT 1 FROM identity_pending WHERE source='service_members'").fetchone():
        identity_catalog.backfill_catalog(db)
        refresh(db)
    row = roster_row(db, service, name)
    peer = roster_row(db, other, label)
    owners = dict(db.execute(
        "SELECT rowid,membership_id FROM service_members WHERE rowid IN (?,?)", (row, peer),
    ))
    if len(owners) != 2:
        raise ValueError("Откройте пару заново и проверьте участников.")
    _insert(db, None, rows[0], owners[row], owners[peer], row, peer)
    _insert(db, None, rows[1], owners[peer], owners[row], peer, row)


def remove_pair(db, service, name, aliases):
    if installed(db):
        owner = db.execute(
            "SELECT membership_id FROM service_members WHERE rowid=?", (roster_row(db, service, name),),
        ).fetchone()
        if owner and owner[0]:
            db.execute("DELETE FROM member_together WHERE (service_id=? AND membership_id=?) "
                       "OR (peer_service_id=? AND peer_membership_id=?)", (service, owner[0], service, owner[0]))
        return
    db.executemany("DELETE FROM member_together WHERE (service_id=? AND name=?) "
                   "OR (peer_service_id=? AND peer_name=?)",
                   ((service, alias, service, alias) for alias in aliases))


def move_pair(db, service, name, survivor):
    """Move the displayed alias, without changing either participant."""
    if installed(db):
        row = roster_row(db, service, survivor)
        old = roster_row(db, service, name)
        db.execute("UPDATE member_together SET name=?,roster_row=? WHERE roster_row=?", (survivor, row, old))
        db.execute("UPDATE member_together SET peer_name=?,peer_row=? WHERE peer_row=?", (survivor, row, old))
    else:
        db.execute("UPDATE member_together SET name=? WHERE service_id=? AND name=?", (survivor, service, name))
        db.execute("UPDATE member_together SET peer_name=? WHERE peer_service_id=? AND peer_name=?",
                   (survivor, service, name))


def _label_row(db, table, service, name):
    rows = db.execute(
        f"SELECT rowid FROM {table} WHERE service_id=? AND name=? LIMIT 2", (service, name),
    ).fetchall()
    if len(rows) > 1:
        raise ValueError("Уточните участника. В составе совпадают имена.")
    return rows[0][0] if rows else None


def refresh_pending_members(db):
    """Resolve rows just added in the same migrated transaction."""
    if db.execute(
        "SELECT 1 FROM identity_pending WHERE source IN ('service_members','responsible_contacts')"
    ).fetchone():
        identity_catalog.backfill_catalog(db)
        refresh(db)


def current_owner(db, service, name):
    """Resolve a current source, including contact-only participants, before an edit."""
    if not installed(db):
        return None
    refresh_pending_members(db)
    rows = db.execute(
        "SELECT DISTINCT membership_id FROM identity_sources WHERE service_id=? AND retired_at IS NULL "
        "AND source_table IN ('service_members','responsible_contacts') AND membership_id IS NOT NULL "
        "AND json_extract(source_json,'$.name')=? LIMIT 2", (service, name),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError("Не удалось однозначно определить участника. Уточните привязку.")
    return rows[0][0]


def set_alias(db, service, name, label):
    owner = current_owner(db, service, name)
    key = _label_row(db, "service_display_names", service, name)
    if not label:
        db.execute("DELETE FROM service_display_names WHERE rowid=?", (key,))
    elif owner is None:
        db.execute("INSERT INTO service_display_names(rowid,service_id,name,short_name) VALUES (?,?,?,?) "
                   "ON CONFLICT(rowid) DO UPDATE SET short_name=excluded.short_name "
                   "WHERE service_display_names.short_name!=excluded.short_name", (key, service, name, label))
    else:
        db.execute(
            "INSERT INTO service_display_names(display_id,service_id,name,short_name,membership_id) "
            "VALUES (?,?,?,?,?) ON CONFLICT(display_id) DO UPDATE SET short_name=excluded.short_name,"
            "membership_id=excluded.membership_id WHERE service_display_names.short_name!=excluded.short_name "
            "OR service_display_names.membership_id IS NOT excluded.membership_id",
            (key, service, name, label, owner),
        )


def alias_source(db):
    """SQL relation for label-only readers. Never let a former alias follow a namesake."""
    if not installed(db):
        return "service_display_names"
    if not db.execute("SELECT 1 FROM identity_pending WHERE source IN "
                      "('service_members','responsible_contacts','service_display_names')").fetchone():
        return "(SELECT service_id,membership_id,name,short_name FROM membership_aliases WHERE short_name IS NOT NULL)"
    # An editor audits its own writes before the projection has been refreshed.
    return ("(SELECT d.* FROM service_display_names d JOIN ("
            "SELECT service_id,json_extract(source_json,'$.name') AS label,min(membership_id) AS membership_id "
            "FROM identity_sources WHERE retired_at IS NULL AND membership_id IS NOT NULL "
            "AND source_table IN ('service_members','responsible_contacts') "
            "GROUP BY service_id,label HAVING count(DISTINCT membership_id)=1"
            ") a ON d.service_id=a.service_id AND d.name=a.label AND d.membership_id=a.membership_id)")


def exclude(db, service, name, created, owner):
    if _label_row(db, "service_member_exclusions", service, name) is not None:
        return
    if owner is None:
        db.execute("INSERT INTO service_member_exclusions(service_id,name,created_at) VALUES (?,?,?)",
                   (service, name, created))
    else:
        db.execute("INSERT INTO service_member_exclusions(service_id,name,created_at,membership_id) VALUES (?,?,?,?)",
                   (service, name, created, owner))


def clear_exclusion(db, service, name):
    # Explicit re-addition releases the Excel source block, even if the old
    # source had no proven owner. It does not reopen a Telegram account.
    key = _label_row(db, "service_member_exclusions", service, name)
    db.execute("DELETE FROM service_member_exclusions WHERE rowid=?", (key,))
