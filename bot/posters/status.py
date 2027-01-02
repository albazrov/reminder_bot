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
    manual_open = now < release.publish_at or not (manual.get("skip") or manual.get("before_due"))
    same_manual = manual.get("fingerprint") == version
    manual_keys = set()
    earlier = set()
    pending = slot.get("unconfirmed", [])
    items = []

    def add(key, kind, fmt):
        manual_revision = manual.get("revisions", {}).get(key, manual.get("last_revision", 0))
        slot_revision = receipts.get("revisions", {}).get(key, -1)
        # A fulfilled slot will not run again at the deadline. Keep a newer
        # failed repeat visible until this recipient has a newer receipt.
        failed_repeat = (manual.get("results", {}).get(key) == "failed"
                         and slot.get(key) not in (None, "failed", "rejected", "pending", "superseded"))
        direct = (same_manual and (manual_open or failed_repeat) and key in manual["results"] and
                  (key not in slot or manual_revision > slot_revision))
        if direct:
            manual_keys.add(key)
        ledger = manual if direct else receipts
        value = manual["results"][key] if direct else slot.get(key)
        prior = receipts.get("manual_success", {}).get(key)
        revision = ledger.get("revisions", {}).get(key, 0)
        stamp = ledger.get("times", {}).get(key)
        verified = ledger.get("verified", {}).get(key, False)
        if sending and active[2] == key:
            status = "sending"
        elif value == "pending" or key in pending or slot.get(key) == "pending":
            status = "unknown"
        elif value == "superseded":
            status = "superseded"
        elif value in ("failed", "rejected"):
            status = "failed"
        elif value:
            previous = not direct and receipts.get("versions", {}).get(key, version) != version
            status = "previous" if previous else "done"
        elif prior:
            if prior["before_due"]:
                earlier.add(key)
            status = "done" if prior["version"] == version else "previous"
        else:
            status = "waiting"
        # A manual repeat may finish before the scheduled hour and be read after it.
        # Keep the timestamp, verification flag and revision from the same success.
        if prior and status in ("done", "previous") and (
            not value or prior["version"] == version and prior.get("revision", 0) > revision
        ):
            stamp, verified = prior["time"], prior["verified"]
            revision = prior.get("revision", 0)
            status = "done" if prior["version"] == version else "previous"
        items.append(dict(key=key, kind=kind, format=fmt, status=status, time=stamp,
                          receiptRevision=revision, verified=verified))

    if c["tg"]:
        for row in c["routes"]:
            add(f'tg:{row["cid"]}:{row["topic"]}', "tg", "1x1")
    for (_, fmt), path in paths_for(release, c, runtime.FORMATS[c["formats"]]).items():
        add("disk:" + path, "disk", fmt)
    statuses = {item["status"] for item in items}
    due = (release.publish_at - now).total_seconds()
    retry_keys = [item["key"] for item in items if item["status"] == "failed"
                  and (not scheduled or item["key"] in manual_keys)]
    # Legacy manual sends never consumed the scheduled slot unless skip was set.
    if not manual.get("skip") and (due > 0 or "before_due" not in manual):
        earlier.update(manual_keys)
    planned = scheduled and any(
        key not in pending and slot.get(key) in (None, "failed", "rejected") for key in earlier
    )
    if sending:
        phase = "sending"
    elif "unknown" in statuses:
        phase = "unknown"
    elif "superseded" in statuses:
        phase = "superseded"
    elif planned and due <= 0 and "failed" not in statuses:
        phase = "preparing" if approved or c["mode"] else "approval"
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
                requiresRepeat=bool(statuses & {"done", "previous"}),
                revision=state["revision"], settingsRevision=state.get("settings_revision", state["revision"]),
                history=state.get("history", []), manualRetry=bool(retry_keys), retryKeys=retry_keys, planned=planned,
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
