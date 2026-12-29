"""Read the selected schedule's saved versions and substitutions in one editor snapshot."""
from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .schedule_plan import assignment_name, plan_source_mode


_PAGE = 20
_MOSCOW = ZoneInfo("Europe/Moscow")
_UNKNOWN = "Автор неизвестен"


def _moment(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:  # SQLite CURRENT_TIMESTAMP is UTC.
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(_MOSCOW)
    except (ValueError, TypeError, OverflowError):
        return None


def _label(value, fallback="Участник"):
    name = assignment_name(value or "").strip()
    return fallback if not name or name.lstrip("@~").isdecimal() else name


def _author(db, service, actor, user, automatic):
    if not actor and not user:
        return "Система" if automatic else _UNKNOWN
    # Prefer the administrator's name in this service. Do not recover old actors
    # from today's roster by Telegram ID or expose labels from other services.
    admin = db.execute(
        "SELECT display_name,username FROM service_admins WHERE service_id=? AND telegram_id=?", (service, actor),
    ).fetchone()
    if admin and admin[0]:
        return _label(admin[0], _UNKNOWN)
    if user:
        row = db.execute(
            "SELECT local_name FROM memberships WHERE service_id=? AND user_id=? "
            "ORDER BY state='active' DESC,membership_id DESC LIMIT 1", (service, user),
        ).fetchone()
        if row:
            return _label(row[0], _UNKNOWN)
    if admin and admin[1] and not admin[1].startswith("~"):
        return _label("@" + admin[1].lstrip("@"), _UNKNOWN)
    return _UNKNOWN


def _day(value):
    return ".".join(value[5:].split("-")[::-1])


def _period(start, end):
    return _day(start) if start == end else _day(start) + "–" + _day(end)


def _changes(db, version):
    """Combine a single removal and addition on the same duty without guessing a many-to-many pairing."""
    groups = defaultdict(lambda: defaultdict(list))
    for row in db.execute(
        "SELECT c.action,COALESCE(a.source_day,b.source_day) AS source_day,"
        "COALESCE(a.task_name,b.task_name) AS task,b.label AS old,a.label AS new,"
        "b.starts_on AS old_start,b.ends_on AS old_end,a.starts_on AS new_start,a.ends_on AS new_end,"
        "b.position AS old_pos,a.position AS new_pos,b.user_id IS NOT a.user_id AS owner_changed,"
        "b.exceptions_json IS NOT a.exceptions_json AS exceptions_changed "
        "FROM assignment_changes c LEFT JOIN assignments b ON b.assignment_id=c.before_id "
        "LEFT JOIN assignments a ON a.assignment_id=c.after_id "
        "WHERE c.operation_id=? AND c.version_id=? AND c.service_id=? "
        "ORDER BY COALESCE(a.starts_on,b.starts_on),COALESCE(a.task_position,b.task_position),"
        "COALESCE(a.position,b.position),c.change_id",
        (version["operation_id"], version["version_id"], version["service_id"]),
    ):
        period = _period(row["new_start"] or row["old_start"], row["new_end"] or row["old_end"])
        group = groups[row["source_day"], period, row["task"]]
        if row["action"] != "change":
            group[row["action"]].append(_label(row["new"] or row["old"]))
            continue
        name = _label(row["new"])
        if (row["old_start"], row["old_end"]) != (row["new_start"], row["new_end"]):
            group["change"].append(name + " · перенос с " + _period(row["old_start"], row["old_end"]))
        elif row["old"] != row["new"] or row["owner_changed"]:
            old = _label(row["old"])
            group["change"].append(old + " → " + name if old != name else name + " · изменён участник")
        elif row["exceptions_changed"]:
            group["change"].append(name + " · изменены исключения")
        elif row["old_pos"] != row["new_pos"]:
            group["position"].append(f"{name} · место {row['old_pos'] + 1} → {row['new_pos'] + 1}")
        else:
            group["change"].append(name + " · изменён порядок задач")
    details = []
    for (_, period, task), group in groups.items():
        prefix = f"{period} · {task} · "
        added, removed = group["add"], group["remove"]
        if len(added) == len(removed) == 1:
            details.append(prefix + removed[0] + " → " + added[0])
        else:
            if added:
                details.append(prefix + "Назначение · " + ", ".join(added))
            if removed:
                details.append(prefix + "Снято назначение · " + ", ".join(removed))
        details.extend(prefix + text for text in group["change"])
        if not added and not removed:
            details.extend(prefix + text for text in group["position"])
    return details


def _title(row):
    kind, origin = row["kind"], row["origin"]
    if kind == "draft":
        if origin == "archive":
            return "Черновик архивирован вручную"
        if origin == "poll_launch":
            return "Черновик архивирован из-за запуска опроса"
        if origin == "restore":
            return "Черновик возвращён из архива"
    if row["deleted"]:
        return {"draft": "Черновик удалён", "approved": "Утверждение отменено",
                "telegram": "Снята публикация в Telegram", "max": "Снята публикация в MAX"}[kind]
    if kind == "approved":
        return "График утверждён из Excel" if origin == "excel" else "График утверждён"
    if kind in ("telegram", "max"):
        return "Обновлена публикация в " + ("Telegram" if kind == "telegram" else "MAX")
    source = {"poll": "по опросу", "auto": "без опроса", "excel": "из Excel"}[plan_source_mode(row)]
    if row["baseline"]:
        return "Сохранённый черновик " + source
    if origin == "web_create":
        return "Создан черновик из действующего графика"
    if origin == "transfer":
        return "Замены перенесены в черновик"
    if row["first"]:
        return "Создан черновик " + source
    if origin in ("poll", "auto", "excel"):
        return "Пересчитан черновик " + source
    return "Правка черновика"


def _versions(db, service, month):
    # Approval can also change the draft flags or refresh the Telegram baseline.
    # Present it once. Imported streams have independent dates and no shared event.
    seen = set()
    for row in db.execute(
        "SELECT v.service_id,v.version_id,v.kind,v.operation_id,v.baseline,v.source_json IS NULL AS deleted,"
        "old.source_json IS NULL AS first,o.actor_user_id,o.actor_telegram_id,o.origin,o.created_at,"
        "json_extract(v.source_json,'$.source') AS source,json_extract(v.source_json,'$.run_id') AS run_id,"
        "json_extract(v.source_json,'$.approved_at') AS approved_at,"
        "json_extract(v.source_json,'$.approved_by') AS approved_by,"
        "json_extract(v.source_json,'$.updated_at') AS updated_at "
        "FROM plans p JOIN plan_versions v USING(plan_id,service_id) JOIN identity_operations o USING(operation_id) "
        "LEFT JOIN plan_versions old ON old.version_id=v.previous_version_id "
        "WHERE p.service_id=? AND p.month=? "
        "ORDER BY CASE v.kind WHEN 'approved' THEN 0 WHEN 'draft' THEN 1 ELSE 2 END,v.version_id DESC",
        (service, month),
    ):
        item = dict(row)
        kind = item["kind"]
        if item["baseline"]:
            # The migration timestamp is not the date of approval or publication.
            if kind not in ("approved", "draft"):
                continue
            item["created_at"] = item["approved_at"] if kind == "approved" else item["updated_at"]
            item["actor_telegram_id"] = item["approved_by"] if kind == "approved" else None
            item["actor_user_id"] = None
        elif item["operation_id"] in seen:
            continue
        else:
            seen.add(item["operation_id"])
        item["title"] = _title(item)
        item["automatic"] = not item["baseline"] and item["origin"] in ("poll", "poll_launch")
        item["key"] = ("version", item["version_id"])
        yield item


def _legacy_versions(db, service, month):
    """Before projection is installed, only the saved draft and approval are known."""
    row = db.execute(
        "SELECT updated_at,source,run_id,approved_json IS NOT NULL,approved_at,approved_by "
        "FROM schedule_plans WHERE service_id=? AND month=?", (service, month),
    ).fetchone()
    if not row:
        return
    updated, source, run, approved, stamp, actor = row
    for kind in (("draft", "approved") if approved else ("draft",)):
        draft = kind == "draft"
        item = {
            "key": ("legacy", kind), "kind": kind, "origin": "baseline", "baseline": True, "deleted": False,
            "created_at": updated if draft else stamp, "actor_telegram_id": None if draft else actor,
            "actor_user_id": None, "automatic": False, "source": source, "run_id": run, "details": [],
        }
        item["title"] = _title(item)
        yield item


def _replacements(db, service, month):
    occurrences = Counter()
    for table in ("service_replacement_history", "service_replacements"):
        for day, task, old, new, source, actor, stamp, sunday in db.execute(
            f"SELECT event_date,task,old_name,new_name,source,created_by,created_at,source_sunday FROM {table} "
            "WHERE service_id=? AND substr(COALESCE(source_sunday,event_date),1,7)=? ORDER BY rowid",
            (service, month),
        ):
            # Overwriting moves the original row to the archive. Keep the same
            # cursor for it, even when two replacements otherwise look identical.
            key = ("replacement", stamp, day, sunday, task, old, new)
            occurrences[key] += 1
            yield {
                "key": (*key, occurrences[key]), "created_at": stamp, "actor_telegram_id": actor,
                "actor_user_id": None, "automatic": source == "poll",
                "title": "Замена по опросу" if source == "poll" else "Замена в графике",
                "details": [f"{_day(day)} · {task} · {_label(old)} → {_label(new)}"],
            }


def _cursor(service, month, event):
    # A stable opaque integer, safe for JavaScript and independent of newer inserts.
    raw = repr((service, month, event["key"])).encode()
    return int.from_bytes(hashlib.blake2s(raw, digest_size=6).digest(), "big") + 1


def history(db, service_id, month, before):
    """The editor already checked service access. Never expose source JSON or account IDs."""
    if type(before) is not int or not 0 <= before < 2**53:
        raise ValueError("Проверьте страницу истории.")
    events = list(_replacements(db, service_id, month))
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='plan_versions'").fetchone():
        events.extend(_versions(db, service_id, month))
    else:
        events.extend(_legacy_versions(db, service_id, month))
    for event in events:
        stamp = _moment(event["created_at"])
        event["time"] = stamp.strftime("%d.%m.%Y %H:%M") if stamp else "Дата неизвестна"
        event["order"] = (stamp or datetime.min.replace(tzinfo=_MOSCOW), event.get("version_id", 0), _cursor(service_id, month, event))
    events.sort(key=lambda event: event["order"], reverse=True)
    start = 0
    if before:
        for index, event in enumerate(events):
            if _cursor(service_id, month, event) == before:
                start = index + 1
                break
        else:
            raise ValueError("Откройте историю заново.")
    items = []
    for event in events[start:start + _PAGE]:
        author = _author(db, service_id, event["actor_telegram_id"], event["actor_user_id"], event["automatic"])
        items.append({
            "time": event["time"], "title": event["title"], "author": author,
            "details": event["details"] if "details" in event else _changes(db, event),
        })
    end = start + len(items)
    return {"items": items, "next": _cursor(service_id, month, events[end - 1]) if end < len(events) else 0}
