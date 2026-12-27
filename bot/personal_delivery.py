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


def _poll_votes(db, run, cache=None):
    """Match the unchanged ballot to its verified owner in this service."""
    if not db.projected:
        return
    if cache is None:
        floors = _withdrawals(db, run)
    else:
        # A withdrawal can arrive while awaiting a previous Telegram send.
        revision = db.execute("SELECT MAX(id) FROM configuration_audit").fetchone()[0]
        key = (run["service_id"], run["id"], revision)
        if key not in cache:
            cache.clear()
            cache[key] = _withdrawals(db, run)
        floors = cache[key]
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
    if by_voter:
        with registry._connection(notify=False) as db:
            db.execute("BEGIN")
            histories = _delivery_histories(db) if db.projected else {}
            votes = _poll_votes(db, run) if histories else ()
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
            if person and (voter in histories or person.get("previous_telegram_ids")):
                person = None  # Unverified votes cannot regain ownership on return.
            yield answer, person


def poll_reminder_recipient(registry, run, telegram_id: int, *, cache=None) -> tuple[int, ...]:
    """Only a vote attributed to this participant before the change counts."""
    with registry._connection(notify=False) as db:
        db.execute("BEGIN")
        history = _account_history(db, telegram_id)
        accounts = history.accounts
        if history.periods and any(
            not expired and period in history.periods and old in accounts and int(current) == accounts[0]
            for old, current, _, _, period, expired in _poll_votes(db, run, cache)
        ):
            return ()
        return accounts
