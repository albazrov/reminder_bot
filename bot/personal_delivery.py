"""Resolve personal delivery addresses without changing historical receipts."""
from __future__ import annotations

from collections import defaultdict
import json


def _verified_chains(db, rows):
    """Only contiguous account periods joined by explicit, audited changes."""
    histories = defaultdict(list)
    for row in rows:
        histories[row["user_id"]].append(row)
    changes = set()
    shared = set()
    if any(len(history) > 1 for history in histories.values()):
        for raw, in db.execute(
            "SELECT details_json FROM configuration_audit WHERE action='team_telegram_bound'"
        ):
            change = json.loads(raw)
            changes.add((change.get("user_id"), change.get("before"), change.get("after")))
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
        for old in history[1:]:
            if (old["valid_to"] != current["valid_from"] or old["external_id"] in shared
                    or (user, old["account_id"], current["account_id"]) not in changes):
                break
            accounts.append(int(old["external_id"]))
            current = old
        yield tuple(accounts)


def delivery_chains(db) -> dict[int, tuple[int, ...]]:
    """Read verified changes in bulk for a roster or report, keyed by current ID."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='user_accounts'").fetchone():
        return {}
    rows = db.execute(
        "SELECT user_id, account_id, external_id, valid_from, valid_to FROM user_accounts "
        "WHERE provider='telegram' AND user_id IN (SELECT user_id FROM user_accounts "
        "WHERE provider='telegram' AND valid_to IS NOT NULL) ORDER BY account_id DESC"
    )
    return {chain[0]: chain for chain in _verified_chains(db, rows) if len(chain) > 1}


def delivery_accounts(db, telegram_id: int) -> tuple[int, ...]:
    """Current Telegram ID followed by previous IDs of this same participant.

    Follow only explicit changes in the team card. A legacy unbind followed
    by a new binding can have the same timestamp, even for different people.
    External substitutes and non-migrated databases have no catalog record.
    """
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='user_accounts'").fetchone():
        return (telegram_id,)
    rows = db.execute(
        "SELECT user_id, account_id, external_id, valid_from, valid_to FROM user_accounts "
        "WHERE provider='telegram' AND user_id IN (SELECT user_id FROM user_accounts "
        "WHERE provider='telegram' AND external_id=?) ORDER BY account_id DESC",
        (str(telegram_id),),
    ).fetchall()
    if not rows:
        return (telegram_id,)
    if len({r["user_id"] for r in rows}) != 1:
        return ()
    accounts = next(_verified_chains(db, rows), ())
    return accounts if telegram_id in accounts else ()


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
    if by_voter.keys() - by_id.keys() or any(p.get("previous_telegram_ids") for p in by_id.values()):
        with registry._connection(notify=False) as db:
            db.execute("BEGIN")
            chains = delivery_chains(db) if db.projected else {}
            for voter, external, answered_at, dates, period, expired in _poll_votes(db, run):
                current = int(external)
                answer = by_voter.get(voter)
                if (current in by_id and voter in chains.get(current, ()) and answer
                        and answer["answered_at"] == answered_at and answer["dates"] == json.loads(dates)):
                    if expired:
                        withdrawn.add(voter)
                    else:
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
            if person and person.get("previous_telegram_ids"):
                person = None  # Unverified votes cannot regain ownership on return.
            yield answer, person


def poll_reminder_recipient(registry, run, telegram_id: int, *, cache=None) -> tuple[int, ...]:
    """Only a vote attributed to this participant before the change counts."""
    with registry._connection(notify=False) as db:
        db.execute("BEGIN")
        accounts = delivery_accounts(db, telegram_id)
        if len(accounts) > 1 and any(
            not expired and old in accounts and int(current) == accounts[0]
            for old, current, _, _, _, expired in _poll_votes(db, run, cache)
        ):
            return ()
        return accounts
