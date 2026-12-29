"""Validate draft ownership for Telegram and web before changing the team."""
import json
import re

from .personal_delivery import draft_owner_accounts


class StaleCard(ValueError):
    """The reviewed card or one of its dependencies changed."""


class _UnverifiedDraftOwner(StaleCard):
    """The account history cannot establish who owns a draft assignment."""


def _draft_rows(db, service):
    return db.execute(
        "SELECT month,slots_json,editor_owners_json,editor_draft,approved_json,"
        "approved_one_off_json,approved_exceptions_json FROM schedule_plans WHERE service_id=? ORDER BY month",
        (service,),
    )


def check_draft_owners(db, service, name, kept=(), *, account=...):
    """Return all affected Sunday blocks. Abort if the remover would also match a namesake."""
    from .schedule_plan import _approved_identities

    targeted_cleanup = account is not ...
    if account is ...:
        account, = db.execute(
            "SELECT telegram_id FROM service_members WHERE service_id=? AND name=?", (service, name),
        ).fetchone()
    accounts = None
    suffix = re.compile(re.escape(name) + r" · (\d+|без Telegram)")
    sundays = set()
    for row in _draft_rows(db, service):
        affected = [(day, task, key, match)
                    for day, tasks in json.loads(row["slots_json"]).items()
                    for task, keys in tasks.items() if task not in kept
                    for key in keys if (match := suffix.fullmatch(key)) or key == name]
        if not affected:
            continue
        if accounts is None:
            accounts = draft_owner_accounts(db, account) if account else (None,)
            if not accounts or accounts[0] != account:
                raise _UnverifiedDraftOwner("Сначала уточните привязку участника.")
            suffixes = {str(value or "без Telegram") for value in accounts}
        owners = row["editor_owners_json"]
        if owners is not None:
            identities = json.loads(owners)
        else:
            # Approval clears editor_owners. Retained slots still have their
            # approved owners, including exceptions on other duties that day.
            identities = _approved_identities({
                "approved": json.loads(row["approved_json"] or "{}"),
                "approved_one_off": json.loads(row["approved_one_off_json"] or "[]"),
                "approved_exceptions": json.loads(row["approved_exceptions_json"] or "[]"),
            }, ())
        conflicts = {(item["sunday"], item["task"], item["key"]) for item in identities
                     if item["telegram_id"] not in accounts}
        # Like schedule_editor._draft_view, legacy editor drafts translate
        # the same retained key across the entire working copy.
        aliases = {key for _, _, key in conflicts} if owners is None and row["editor_draft"] else set()
        for day, task, key, match in affected:
            # The registry only removes keys belonging to this account chain.
            # Another explicit account's key and its day override stay intact.
            if targeted_cleanup and match and match[1] not in suffixes:
                continue
            if ((match and match[1] not in suffixes)
                    or (day, task, key) in conflicts or key in aliases):
                raise StaleCard("В черновике есть назначение другого участника с таким именем.")
            sundays.add(day)
    return sorted(sundays)
