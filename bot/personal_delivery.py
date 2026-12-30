"""Resolve personal delivery addresses without changing historical receipts."""
from __future__ import annotations

from collections import defaultdict
import json
from typing import NamedTuple


class _AccountHistory(NamedTuple):
    accounts: tuple[int, ...] = ()
    # For accounts with a history, a recurring Telegram ID is not enough.
    # Track the periods in the current uninterrupted chain of changes.
    periods: frozenset[int] = frozenset()


def _verified_chains(db, rows, *, draft_ownership=False):
    """Follow audited changes. Only draft checks may bridge a confirmed return."""
    histories = defaultdict(list)
    for row in rows:
        histories[row["user_id"]].append(row)
    changes = set()
    returns = set()
    shared = set()
    if any(len(history) > 1 for history in histories.values()):
        for raw, in db.execute(
            "SELECT details_json FROM configuration_audit WHERE action='team_telegram_bound'"
        ):
            change = json.loads(raw)
            changes.add((change.get("user_id"), change.get("before"), change.get("after")))
        if draft_ownership:
            # Exclusion breaks delivery and ballot history. Only draft ownership
            # can bridge the gap after an explicitly confirmed same-ID return.
            for raw, in db.execute(
                "SELECT details_json FROM configuration_audit WHERE action='team_telegram_returned'"
            ):
                change = json.loads(raw)
                returns.add((change.get("user_id"), change.get("before"), change.get("after")))
        shared = {row[0] for row in db.execute(
            "SELECT external_id FROM user_accounts WHERE provider='telegram' "
            "GROUP BY external_id HAVING COUNT(DISTINCT user_id)>1"
        )}
    for user, history in histories.items():
        current = history[0]
        if (current["valid_to"] is not None or current["external_id"] in shared
                or any(old["valid_to"] is None for old in history[1:])):
            continue
        accounts = [int(current["external_id"])]
        periods = {current["account_id"]} if len(history) > 1 else set()
        for old in history[1:]:
            transition = (user, old["account_id"], current["account_id"])
            if old["external_id"] in shared:
                break
            if transition in returns and old["external_id"] == current["external_id"]:
                current = old
                continue
            if old["valid_to"] != current["valid_from"] or transition not in changes:
                break
            accounts.append(int(old["external_id"]))
            periods.add(old["account_id"])
            current = old
        yield _AccountHistory(tuple(accounts), frozenset(periods))


def _delivery_histories(db) -> dict[int, _AccountHistory]:
    """Include returns even when only the current account period is valid."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='user_accounts'").fetchone():
        return {}
    rows = db.execute(
        "SELECT user_id, account_id, external_id, valid_from, valid_to FROM user_accounts "
        "WHERE provider='telegram' AND user_id IN (SELECT user_id FROM user_accounts "
        "WHERE provider='telegram' AND valid_to IS NOT NULL) ORDER BY account_id DESC"
    )
    return {history.accounts[0]: history for history in _verified_chains(db, rows)}


def delivery_chains(db) -> dict[int, tuple[int, ...]]:
    """Read verified changes in bulk for a roster or report, keyed by current ID."""
    return {key: history.accounts for key, history in _delivery_histories(db).items()
            if len(history.accounts) > 1}


def _account_history(db, telegram_id: int, *, draft_ownership=False) -> _AccountHistory:
    """Current Telegram ID followed by previous IDs of this same participant.

    Follow only explicit changes in the team card. A legacy unbind followed
    by a new binding can have the same timestamp, even for different people.
    External substitutes and non-migrated databases have no catalog record.
    """
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='user_accounts'").fetchone():
        return _AccountHistory((telegram_id,))
    rows = db.execute(
        "SELECT user_id, account_id, external_id, valid_from, valid_to FROM user_accounts "
        "WHERE provider='telegram' AND user_id IN (SELECT user_id FROM user_accounts "
        "WHERE provider='telegram' AND external_id=?) ORDER BY account_id DESC",
        (str(telegram_id),),
    ).fetchall()
    if not rows:
        return _AccountHistory((telegram_id,))
    if len({r["user_id"] for r in rows}) != 1:
        return _AccountHistory()
    history = next(_verified_chains(db, rows, draft_ownership=draft_ownership), _AccountHistory())
    return history if telegram_id in history.accounts else _AccountHistory()


def delivery_accounts(db, telegram_id: int) -> tuple[int, ...]:
    return _account_history(db, telegram_id).accounts


def conflicting_approved_contacts(db, service, first, last=None):
    """Find contacts that would inherit a different participant's or task's approved slot."""
    from .member_key_migration import installed

    if not installed(db):
        return set()
    # Check only current approvals, on the actual service date. A confirmed
    # Telegram change keeps user_id. An unrelated contact reusing a label does not.
    # Compare owners on each service date. A flexible window and a fixed
    # slot can overlap for one day without sharing the rest of the window.
    conflicts = set()
    for task, name, account, explicit in db.execute(
        "WITH RECURSIVE events(day) AS (SELECT :first UNION ALL "
        "SELECT date(day,'+1 day') FROM events WHERE day<:last) "
        "SELECT c.task,c.name,c.telegram_id,group_concat(DISTINCT CASE "
        "WHEN a.resolution='review' AND a.issue_id=c.issue_id THEN a.telegram_id END) "
        "FROM assignments a "
        "JOIN plan_heads h ON h.version_id=a.version_id AND h.kind='approved' "
        "JOIN events e ON e.day BETWEEN a.starts_on AND a.ends_on "
        "JOIN responsible_contacts c ON c.service_id=a.service_id AND c.task=a.task_name "
        "AND (c.name=a.label OR a.person_key=c.name || ' · ' || a.telegram_id) "
        "LEFT JOIN user_accounts u ON u.provider='telegram' AND u.valid_to IS NULL "
        "AND u.external_id=CAST(c.telegram_id AS TEXT) "
        "WHERE a.service_id=:service AND a.starts_on<=:last AND a.ends_on>=:first "
        "AND (a.resolution='verified' OR a.issue_id!=c.issue_id OR a.telegram_id IS NOT NULL OR EXISTS ("
        "SELECT 1 FROM identity_sources x WHERE x.service_id=c.service_id "
        "AND x.source_table IN ('service_members','responsible_contacts') "
        "AND x.user_id IS NOT NULL AND x.user_id IS NOT u.user_id "
        "AND json_extract(x.source_json,'$.name')=c.name "
        "AND (x.issue_id IS NULL OR x.issue_id=a.issue_id))) "
        "GROUP BY c.task,c.name,c.telegram_id,c.issue_id,u.user_id,e.day "
        "HAVING MAX(a.resolution='verified' AND a.issue_id=c.issue_id AND a.user_id=u.user_id) IS NOT 1",
        {"service": service, "first": first, "last": last or first},
    ):
        # A legacy approval may predate account history. Its explicit recipient
        # remains authoritative only for that account or a verified rebind.
        if explicit and set(map(int, explicit.split(","))).intersection(delivery_accounts(db, account)):
            continue
        conflicts.add((task, name, account))
    return conflicts


def _replacement_contacts(registry, db, service, event_date, *, account=None):
    """Match final substitutes to same-name contacts or to a specific responding account."""
    from .member_key_migration import installed

    # list_replacements resolves reapprovals, cross-month weeks and chain order.
    # An intermediate B in A → B → C cannot authorize a later namesake of B.
    active = {}
    for item in registry.list_replacements(service, event_date, connection=db):
        task = item["task"]
        active.pop((task, item["old_name"]), None)
        active[task, item["new_name"]] = item
    if not active:
        return
    if not installed(db):
        # Before migration only the explicit Telegram ID can verify an alias.
        if account is not None:
            for key, item in active.items():
                yield (*key, account), item["telegram_id"] == account
        return

    # Names identify candidates for the legacy delivery fallback, never owners.
    # An external volunteer (even one with no Telegram ID) can have exactly
    # the same name as the only local contact for the task.
    rows = db.execute("""
        SELECT s.task,s.old_name,s.new_name,s.telegram_id AS saved,c.telegram_id AS account,
               s.issue_id=c.issue_id AND r.issue_id=c.issue_id AS same_issue,
               r.new_user_id=u.user_id AS same_user, r.review_reason,
               r.replacement_id IS NULL AND EXISTS (
                   SELECT 1 FROM identity_pending WHERE source='service_replacements'
               ) AS pending
        FROM service_replacements s
        JOIN responsible_contacts c ON c.service_id=s.service_id AND c.task=s.task
            AND ((:account IS NULL AND c.name=s.new_name) OR c.telegram_id=:account)
        LEFT JOIN replacements r ON r.replacement_id=s.replacement_id AND r.revision=s.revision
            AND r.retired_by IS NULL AND r.historical=0
        LEFT JOIN user_accounts u ON u.provider='telegram' AND u.valid_to IS NULL
            AND u.external_id=CAST(c.telegram_id AS TEXT)
        WHERE s.service_id=:service AND s.event_date=:day
    """, {"service": service, "day": event_date, "account": account})
    for row in rows:
        key = row["task"], row["new_name"]
        if key not in active or active[key]["old_name"] != row["old_name"]:
            continue
        contact = (*key, row["account"])
        # During automatic confirmation the replacement has been written
        # under the writer lock but its projection is built only at commit.
        # The registry already checked the task and contact generation.
        if row["pending"]:
            authorized = row["saved"] == row["account"]
        else:
            # A pre-migration account can lack history at the time of the
            # substitution. Still require its explicit ID or an audited change.
            legacy = "unverified_substitute" in (row["review_reason"] or "")
            authorized = (row["same_issue"] and (row["same_user"] or legacy)
                          and row["saved"] in delivery_accounts(db, row["account"]))
        yield contact, authorized


def substitute_name_among(registry, service, event_date, task, names, account, *, connection=None):
    """A substitute may have used a different spelling in Telegram than in the roster."""
    if connection is None:
        with registry._connection(notify=False) as db:
            db.execute("BEGIN")
            return substitute_name_among(registry, service, event_date, task, names, account, connection=db)
    matches = {
        label for (duty, label, _), authorized in _replacement_contacts(
            registry, connection, service, event_date, account=account,
        ) if duty == task and label in names and authorized
    }
    return matches.pop() if len(matches) == 1 else None


def effective_contact_conflicts(registry, db, service, event_date):
    """A live substitute supersedes the approved owner only for this account and issue."""
    conflicts = conflicting_approved_contacts(db, service, event_date)
    if not registry._has_identity_projection(db):
        return conflicts
    for contact, authorized in _replacement_contacts(registry, db, service, event_date):
        if authorized:
            conflicts.discard(contact)
        else:
            conflicts.add(contact)
    return conflicts


def draft_owner_accounts(db, telegram_id: int) -> tuple[int, ...]:
    return _account_history(db, telegram_id, draft_ownership=True).accounts


def personal_accounts(registry, telegram_id: int) -> tuple[int, ...]:
    with registry._connection(notify=False) as db:
        db.execute("BEGIN")
        return delivery_accounts(db, telegram_id)


def current_roster_account(people, saved_id):
    """Translate a saved assignment only through a roster's verified account history."""
    if saved_id is None:
        return None
    return next((person["telegram_id"] for person in people
                 if saved_id in person.get("previous_telegram_ids", ())), saved_id)


def record_withdrawal(registry, db, run, telegram_id):
    """Retain the period boundary without deleting a previous account's vote."""
    owner = db.execute(
        "SELECT a.user_id,a.account_id FROM user_accounts a JOIN memberships m USING(user_id) "
        "WHERE m.service_id=? AND m.state='active' AND a.provider='telegram' "
        "AND a.external_id=? AND a.valid_to IS NULL", (run["service_id"], str(telegram_id)),
    ).fetchone()
    if not owner or len(delivery_accounts(db, telegram_id)) < 2:
        return
    if _withdrawals(db, run).get(owner[0]) != owner[1]:
        registry._audit(db, telegram_id, "team_vote_withdrawn", run["service_id"],
                        {"run": run["id"], "user": owner[0], "period": owner[1]})


def _withdrawals(db, run):
    floors = {}
    for raw, in db.execute(
        "SELECT details_json FROM configuration_audit WHERE action='team_vote_withdrawn' AND service_id=? "
        "AND json_extract(details_json,'$.run')=?",
        (run["service_id"], run["id"]),
    ):
        event = json.loads(raw)
        floors[event["user"]] = max(floors.get(event["user"], 0), event["period"])
    return floors


def _returned_votes(db, run):
    """Account periods that voted since the latest return to this service."""
    # A second service can keep the same Telegram account open. Order by
    # immutable change IDs, not wall time or the reused membership ID.
    returned = {
        member: (int(external), boundary) for member, external, boundary in db.execute(
            "SELECT p.membership_id,a.external_id,"
            "(SELECT MAX(change_id) FROM identity_relation_changes WHERE operation_id=p.opened_by) "
            "FROM membership_periods p JOIN memberships m USING(service_id,membership_id) "
            "JOIN user_accounts a USING(user_id) "
            "WHERE p.service_id=? AND p.valid_to IS NULL AND a.provider='telegram' AND a.valid_to IS NULL "
            "AND p.membership_id IN (SELECT membership_id FROM membership_periods "
            "WHERE service_id=? AND valid_to IS NOT NULL)",
            (run["service_id"], run["service_id"]),
        )
    }
    if not returned:
        return {}
    fresh = {external: set() for external, _ in returned.values()}
    # The service/change index bounds the scan to operations since re-entry.
    for change, member, account in db.execute(
        "SELECT change_id,json_extract(after_json,'$.membership_id'),json_extract(after_json,'$.account_id') "
        "FROM identity_relation_changes WHERE service_id=? AND change_id>? AND relation='identity_votes' "
        "AND json_extract(after_json,'$.kind')='readiness' AND json_extract(after_json,'$.source_id')=?",
        (run["service_id"], min(boundary for _, boundary in returned.values()), str(run["id"])),
    ):
        if member in returned and change > returned[member][1]:
            fresh[returned[member][0]].add(account)
    return fresh


def previous_membership_answer(db, run, telegram_id):
    """An identical answer after rejoining must create a new vote observation."""
    row = db.execute(
        "SELECT account_id,answered_at FROM identity_votes WHERE service_id=? AND kind='readiness' "
        "AND source_id=? AND telegram_id=?", (run["service_id"], str(run["id"]), telegram_id),
    ).fetchone()
    if row:
        fresh = _returned_votes(db, run).get(telegram_id)
        if fresh is not None and row[0] not in fresh:
            return row[1]


def _poll_state(db, run):
    if not db.projected:
        return {}, {}, ()
    histories = _delivery_histories(db)
    returned = _returned_votes(db, run)
    for current, fresh in returned.items():
        history = histories.get(current)
        histories[current] = (_AccountHistory(history.accounts, history.periods.intersection(fresh))
                              if history else _AccountHistory((current,), frozenset(fresh)))
    votes = _poll_votes(db, run, _withdrawals(db, run)) if histories else ()
    return histories, returned, votes


def _poll_votes(db, run, floors):
    """Match the unchanged ballot to its verified owner in this service."""
    for row in db.execute(
        "SELECT v.telegram_id, a.external_id, v.answered_at, v.dates_json, v.account_id, v.user_id "
        "FROM identity_votes v JOIN user_accounts a USING(user_id) "
        "JOIN memberships m USING(user_id,membership_id,service_id) "
        "JOIN readiness_answers r ON r.run_id=? AND r.telegram_id=v.telegram_id "
        "AND r.answered_at=v.answered_at AND r.dates_json=v.dates_json "
        "WHERE v.service_id=? AND v.kind='readiness' AND v.source_id=? AND m.state='active' "
        "AND a.provider='telegram' AND a.valid_to IS NULL",
        (run["id"], run["service_id"], str(run["id"])),
    ):
        yield (*row[:5], row[4] < floors.get(row[5], 0))


def poll_answers(registry, run, by_id):
    """Keep one ballot per participant, in the chosen ballot's original order."""
    answers = registry.list_readiness_answers(run["id"])
    by_voter = {answer["telegram_id"]: answer for answer in answers}
    owners = {}
    withdrawn = set()
    histories = {}
    returned = {}
    if by_voter:
        with registry._connection(notify=False) as db:
            db.execute("BEGIN")
            histories, returned, votes = _poll_state(db, run)
            for voter, external, answered_at, dates, period, expired in votes:
                current = int(external)
                history = histories.get(current)
                answer = by_voter.get(voter)
                if (current in by_id and history and answer
                        and answer["answered_at"] == answered_at and answer["dates"] == json.loads(dates)):
                    if expired or period not in history.periods:
                        withdrawn.add(voter)
                    elif voter in history.accounts:
                        owners[voter] = (current, period)
    # Account periods are ordered even if the same Telegram ID returns.
    # Within each period the registry retains only the latest ballot.
    winners = {}
    for voter, (owner, period) in owners.items():
        if owner not in winners or period > winners[owner][0]:
            winners[owner] = (period, voter)
    for voter, answer in by_voter.items():
        if voter in withdrawn:
            continue
        if voter in owners:
            owner = owners[voter][0]
            if winners[owner][1] == voter:
                yield answer, by_id[owner]
        else:
            person = by_id.get(voter)
            if person and voter in returned:
                # An answer during the gap has no membership owner. The
                # participant is already back, so do not offer to add them.
                continue
            if person and (voter in histories or person.get("previous_telegram_ids")):
                person = None  # Unverified votes cannot regain ownership on return.
            yield answer, person


def _reminder_state(registry, db, run, cache):
    # Memberships, ballots and withdrawals can change between Telegram sends.
    # Only a projected database tracks all three, including Excel roster edits.
    if db.projected and cache is not None:
        revision = db.execute(
            "SELECT (SELECT MAX(id) FROM configuration_audit),(SELECT MAX(change_id) FROM identity_relation_changes)"
        ).fetchone()
        key = (run["service_id"], run["id"], *revision)
        if key in cache:
            return cache[key]
    eligible = {
        person["telegram_id"] for person in registry.readiness_people(run["service_id"], connection=db)
        if person["in_roster"] and person["tasks"] and person["telegram_id"]
    }
    histories, _, votes = _poll_state(db, run)
    for voter, external, _, _, period, expired in votes:
        current = int(external)
        history = histories.get(current)
        if history and not expired and period in history.periods and voter in history.accounts:
            eligible.discard(current)
    state = eligible, set(histories)
    if db.projected and cache is not None:
        cache.clear()
        cache[key] = state
    return state


def poll_reminder_recipient(registry, run, telegram_id: int, *, cache=None) -> tuple[int, ...]:
    """Recheck the service roster and answers in one snapshot before each send."""
    with registry._connection(notify=False) as db:
        db.execute("BEGIN")
        accounts = delivery_accounts(db, telegram_id)
        if not accounts:
            return ()
        eligible, tracked = _reminder_state(registry, db, run, cache)
        if accounts[0] not in eligible:
            return ()
        # Without a change of account or membership, the original Telegram
        # ballot counts directly, just as in poll_answers (also before migration).
        if accounts[0] not in tracked and db.execute(
            "SELECT 1 FROM readiness_answers WHERE run_id=? AND telegram_id=?", (run["id"], accounts[0]),
        ).fetchone():
            return ()
        return accounts
