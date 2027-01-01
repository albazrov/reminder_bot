"""Read-only delivery snapshot. No rendering, recipient lookups or outbound requests."""
from datetime import datetime

from . import runtime
from .options import paths_for


def snapshot(pub, state, release, version, now):
    c = state["config"]
    start = release.start.isoformat()
    slot = state.get("deliveries", {}).get(start, {})
    manual = state.get("manual", {})
    receipts = state.get("receipts", {}).get(start, {})
    approved = runtime.approved_for(state, release) == version
    scheduled = not c["paused"] and c["freq"] != 2
    active = getattr(pub, "active_delivery", None)
    sending = active is not None and active[0] == start
    # Older manual records carry results but no per-recipient revision.
    newer = manual.get("last_revision", 0) > receipts.get("revision", -1)
    manual_open = now < release.publish_at or not (manual.get("skip") or manual.get("before_due"))
    direct = (manual.get("fingerprint") == version and
              (active[1] if sending else manual_open and newer))
    results = manual["results"] if direct else slot
    ledger = manual if direct else receipts
    pending = slot.get("unconfirmed", [])
    items = []

    def add(key, kind, fmt):
        value = results.get(key)
        if sending and active[2] == key:
            status = "sending"
        elif value == "pending" or key in pending or slot.get(key) == "pending":
            status = "unknown"
        elif value in ("failed", "rejected", "superseded"):
            status = "failed" if value != "superseded" else "unknown"
        elif value:
            previous = not direct and receipts.get("versions", {}).get(key, version) != version
            status = "previous" if previous else "done"
        else:
            status = "waiting"
        items.append(dict(kind=kind, format=fmt, status=status, time=ledger.get("times", {}).get(key),
                          verified=ledger.get("verified", {}).get(key, False)))

    if c["tg"]:
        for row in c["routes"]:
            add(f'tg:{row["cid"]}:{row["topic"]}', "tg", "1x1")
    for (_, fmt), path in paths_for(release, c, runtime.FORMATS[c["formats"]]).items():
        add("disk:" + path, "disk", fmt)
    statuses = {item["status"] for item in items}
    due = (release.publish_at - now).total_seconds()
    planned = (direct and scheduled and not manual["skip"] and due > 0
               and not any(key.startswith("tg:") and value == "sent" for key, value in slot.items()))
    if sending:
        phase = "sending"
    elif "unknown" in statuses:
        phase = "unknown"
    elif statuses == {"done"}:
        phase = "done"
    elif "previous" in statuses and statuses <= {"done", "previous"}:
        phase = "previous"
    elif "failed" in statuses:
        phase = "partial" if "done" in statuses else "failed"
    elif not scheduled:
        phase = "paused" if c["paused"] else "manual"
    elif approved or c["mode"]:
        phase = "preparing" if due <= 0 else "scheduled"
    else:
        phase = "approval"
    return dict(phase=phase, items=items, approved=approved, due=due,
                revision=state["revision"], settingsRevision=state.get("settings_revision", state["revision"]),
                history=state.get("history", []), manual=direct, planned=planned,
                author=state.get("approval_authors", {}).get(version) if approved else None,
                approvedAt=state.get("approval_times", {}).get(version) if approved else None)


def read(pub, data, now):
    # The publisher replaces the JSON file atomically, including while its lock is held.
    state = pub.read()
    c = state["config"]
    changed = {"changed": True}
    if "weeks" not in c or data.get("settingsRevision") != state.get("settings_revision", state["revision"]):
        return changed
    anchor = datetime.fromisoformat(state.get("anchor", now.isoformat()))
    if c["freq"] == 2:
        anchor = now.replace(hour=0, minute=0, second=0, microsecond=0)
    release = runtime.occurrence(c, now, anchor, delivery=data.get("retryView") is True)
    if release.start.isoformat() != data.get("start") or release.publish_at.isoformat() != data.get("at"):
        return changed
    version = data.get("fingerprint")
    if not isinstance(version, str) or not version:
        return changed
    try:
        if data.get("stamp"):
            rows = runtime.schedule(pub.registry, release.start, release.count)
            if runtime.source_stamp(rows, runtime.asset_versions(pub.root)) != data["stamp"]:
                return changed
    except (ValueError, FileNotFoundError):
        return changed
    return snapshot(pub, state, release, version, now)
