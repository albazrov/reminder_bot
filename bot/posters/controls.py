"""Authenticated poster actions. Caller holds the publisher lock."""
import asyncio
import base64
import hashlib
from datetime import datetime
from functools import lru_cache
from io import BytesIO

from PIL import Image

from .delivery import check_route, deliver, scheduled, disk_available, reopen_rejected
from .status import snapshot
from .options import STANDARD, paths_for, upgrade, delivery_config
from .recipient import RecipientError
from .runtime import FORMATS, MOSCOW, approved_for, build, occurrence, validate


@lru_cache(maxsize=4)
def thumbnail(png):
    with Image.open(BytesIO(png)) as image:
        image.thumbnail((960, 960))
        out = BytesIO()
        image.convert("RGB").save(out, "JPEG", quality=91)
        return base64.b64encode(out.getvalue()).decode()


def directory(registry, actor):
    result = []
    for service in registry.list_services():
        cid = service.get("group_chat_id")
        if not cid or not service["enabled"]:
            continue
        try:
            registry.require_active_service_editor(actor, service["id"])
        except PermissionError:
            continue
        result.append(dict(cid=str(cid), topic=service.get("group_thread_id") or 0, name=service["name"]))
    return result


def calendar(c, now, anchor, *, delivery=False):
    release = occurrence(c, now, anchor, delivery=delivery)
    return dict(publish=release.publish_at.strftime("%d.%m.%Y · %H:%M мск"),
                prepare=release.prepare_at.strftime("%d.%m.%Y · %H:%M мск"),
                date=release.publish_at.date().isoformat(), start=release.start.isoformat(),
                canSkip=not c["paused"] and c["freq"] != 2 and now < release.publish_at,
                paths=list(paths_for(release, c, FORMATS[c["formats"]]).values()))


def delivery_keys(c, paths):
    keys = {"disk:" + path for path in paths}
    if c["tg"]:
        keys.update(f'tg:{r["cid"]}:{r["topic"]}' for r in c["routes"])
    return keys


async def ensure_actor(pub, state, actor, config):
    """Keep the original delivery actor while authorized, otherwise use the current editor."""
    previous = state.get("actor")
    if previous:
        try:
            pub.registry.require_active_service_editor(previous, "assembly")
            if previous != actor and config["tg"] and not config["paused"]:
                for route in config["routes"]:
                    await check_route(pub.bot, route, previous, config)
            retain = True
        except (PermissionError, RecipientError):
            retain = False
        pub.registry.require_active_service_editor(actor, "assembly")
        if retain:
            return False
    state.update(actor=actor, checked=None)
    return True


async def controls(pub, state, actor, action, data):
    now = datetime.now(MOSCOW)
    saved = upgrade(state["config"])
    c = data.get("config", saved)
    validate(c)
    if "weeks" not in c:
        raise ValueError("Обновите приложение")
    if action not in ("settings", "draft", "configure") and (delivery_config(c) != delivery_config(saved) or "weeks" not in state["config"]):
        raise ValueError("Сначала сохраните настройки")
    anchor = datetime.fromisoformat(state.get("anchor", now.isoformat()))
    saved_anchor = anchor if "anchor" in state else now.replace(second=0, microsecond=0)
    if saved["freq"] == 2:
        saved_anchor = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if ("anchor" not in state or any(saved[k] != c[k] for k in ("freq", "day", "time"))
            or (saved["paused"] and not c["paused"])):
        anchor = now.replace(second=0, microsecond=0)
    if c["freq"] == 2:
        anchor = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # A long lead can open the next preview while the previous delivery is still active.
    retry_start = None
    if not c["paused"] and c["freq"] != 2 and c == saved and "weeks" in state["config"]:
        active = occurrence(c, now, anchor, delivery=True)
        if active != occurrence(c, now, anchor):
            key = active.start.isoformat()
            current = state.get("deliveries", {}).get(key, {})
            paths = paths_for(active, c, FORMATS[c["formats"]]).values()
            if any(current.get(k) in ("failed", "rejected") for k in delivery_keys(c, paths)):
                retry_start = key
    targeting = data.get("retryStart") is not None
    if targeting and (action not in ("draft", "approve") or data["retryStart"] != retry_start):
        raise ValueError("Выпуск для повтора изменился. Обновите страницу.")
    release = occurrence(c, now, anchor, delivery=targeting)
    info = calendar(c, now, anchor, delivery=targeting)
    info.update(retryStart=retry_start, retryView=targeting)
    late = not c["paused"] and c["freq"] != 2 and release.prepare_at <= now < release.publish_at
    info["askPreview"] = late
    info["repeatPreview"] = state.get("preview_sent_for") == release.publish_at.isoformat()
    if action in ("settings", "draft"):
        # Refresh the saved cadence even while previewing another day. A long lead
        # can advance the preview before the previous delivery window closes.
        cadence = dict(c, freq=saved["freq"], day=saved["day"], time=saved["time"])
        info["savedDatesByLead"] = {
            str(lead): occurrence(dict(cadence, lead=lead), now, saved_anchor).publish_at.date().isoformat()
            for lead in (1, 6, 24, 48)
        }
    result = dict(info, diskAvailable=disk_available(), moscow=now.strftime("%Y-%m-%dT%H:%M"), config=c, revision=state["revision"], log=state["log"],
                  history=state.get("history"), standard=STANDARD, legacy="weeks" not in state["config"],
                  labels=[], errors=[], choices=directory(pub.registry, actor))
    reading = action in ("settings", "draft")
    pausing = action == "configure" and c["paused"]
    current_routes, previous_routes = delivery_config(c), delivery_config(saved)
    same_routes = all(current_routes[k] == previous_routes[k] for k in ("tg", "routes", "sendAs"))
    if c["tg"] and not (pausing and same_routes) and action not in ("now", "again"):
        for route in c["routes"]:
            try:
                label = await check_route(pub.bot, route, actor, c)
            except RecipientError as exc:
                if not reading:
                    raise
                result["labels"].append("")
                result["errors"].append(str(exc))
            else:
                if route["topic"] and not route.get("name"):
                    name = next((x["name"] for x in result["choices"]
                                 if x["cid"] == route["cid"] and x["topic"] == route["topic"]), None)
                    # Numeric thread IDs stay in diagnostics, not the recipient summary.
                    label = label.removesuffix(f' · Тема группы № {route["topic"]}')
                    label += " · " + (name or f"Тема получателя {len(result['labels']) + 1}")
                result["labels"].append(label)
                result["errors"].append("")
    if not pausing:
        try:
            prepared = await asyncio.to_thread(build, pub.root, pub.registry, c, now, anchor,
                                               delivery=targeting)
        except (ValueError, FileNotFoundError) as exc:
            if not reading:
                raise
            return dict(result, warning=str(exc) if isinstance(exc, ValueError) else "Проверьте шаблоны и шрифты")
        release, _, images, fingerprint, period = prepared
        if not reading and data.get("fingerprint") != fingerprint:
            raise ValueError("Выпуск изменился. Откройте свежий предпросмотр.")
    slot = scheduled(state, release)
    manual = state.get("manual", {})
    active_keys = delivery_keys(c, info["paths"])
    statuses = {slot.get(key) for key in active_keys}
    uncertain = "pending" in statuses or bool(active_keys.intersection(slot.get("unconfirmed", [])))
    same = manual.get("fingerprint") == fingerprint if not pausing else False
    retry = same and "failed" in manual["results"].values() and (
        not manual["skip"] or now < release.publish_at)
    if reading:
        pub.registry.require_active_service_editor(actor, "assembly")
        result["imageKey"] = hashlib.sha256(b"".join(hashlib.sha256(v).digest() for v in images.values())).hexdigest()
        card = state.get("preview_card")
        result["stalePreview"] = bool(card and card["version"] != fingerprint)
        if "weeks" in state["config"] and c == saved:
            result["delivery"] = snapshot(pub, state, release, fingerprint, now)
            retry = result["delivery"]["manualRetry"]
            result["stamp"] = getattr(images, "stamp", None)
            result["at"] = release.publish_at.isoformat()
        result["approvalAuthor"] = state.get("approval_authors", {}).get(fingerprint)
        result.update(period=period, fingerprint=fingerprint,
                      approved=approved_for(state, release) == fingerprint,
                      retry=retry,
                      uncertain=uncertain,
                      rejected="rejected" in statuses, failed="failed" in statuses)
        if data.get("imageKey") != result["imageKey"]:
            result["images"] = await asyncio.to_thread(lambda: {k: thumbnail(v) for k,v in images.items()})
        return result

    pub.registry.require_active_service_editor(actor, "assembly")
    if action == "configure":
        if c["mode"] and not c["paused"] and c["freq"] != 2 and data.get("automatic") is not True:
            raise ValueError("Подтвердите автоматическую публикацию")
        # Carry over a previously attempted single-chat release to prevent a duplicate on upgrade.
        previous = state["config"]
        if "weeks" not in previous and previous["tg"]:
            # The next preview may already be visible during the current delivery window.
            for day, status in sorted(state.get("sent", {}).items())[-12:]:
                if status in ("pending", "sent"):
                    old_slot = state.setdefault("deliveries", {}).setdefault(day, {})
                    old_slot["tg:" + previous["cid"] + ":0"] = status
        card = state.get("preview_card")
        changed = current_routes != previous_routes or "weeks" not in previous
        outdated = card and (pausing or card["version"] != fingerprint)
        if changed:
            state.pop("tg_error", None)
            state.update(approved=None, approvals={}, published=None, failed=None)
            state.pop("preview_choice", None)
            state.pop("preview", None)
        if outdated:
            state.pop("preview_card", None)
        if not pausing:
            approvals = state.setdefault("approvals", {})
            if approved_for(state, release) != fingerprint:
                approvals.pop(release.start.isoformat(), None)
                state["approved"] = None
        if late:
            send = data.get("sendPreview") is True
            state["preview_choice"] = dict(at=release.publish_at.isoformat(), send=send, version=fingerprint)
            if send:
                state.pop("preview", None)
            else:
                state["preview"] = fingerprint
        settings_changed = c != previous or state.get("anchor") != anchor.isoformat()
        state.update(config=c, anchor=anchor.isoformat(), checked=None)
        if changed or not state.get("actor") or (late and send):
            state["actor"] = actor
        elif state["actor"] != actor:
            await ensure_actor(pub, state, actor, c)
        detail = " · пауза" if c["paused"] else ""
        if late:
            detail = " · запрошен предпросмотр" if send else " · без дополнительного предпросмотра"
        if outdated:
            detail += " · предыдущий предпросмотр утратил актуальность"
        pub.store(state, "Настройки сохранены" + detail, actor, settings=settings_changed)
    elif action == "approve":
        if c["paused"] or c["freq"] == 2:
            raise ValueError("Нет активного расписания")
        already = approved_for(state, release) == fingerprint
        if already and not statuses.intersection({"failed", "rejected"}):
            if await ensure_actor(pub, state, actor, c):
                pub.store(state, "Обновлён администратор доставки · " + period, actor)
            return {"saved": True}
        checked = datetime.now(MOSCOW)
        if checked >= release.publish_at and occurrence(c, checked, anchor, delivery=True) != release:
            raise ValueError("Окно доставки изменилось. Обновите выпуск.")
        state["approvals"] = {**{k:v for k,v in state.get("approvals", {}).items()
                                 if k >= now.date().isoformat()}, release.start.isoformat(): fingerprint}
        state["actor"] = actor
        state["checked"] = None
        reopen_rejected(slot)
        if already:
            pub.store(state, "Запрошен повтор неудачных отправок · " + period, actor)
        else:
            pub.store(state, "Выпуск одобрен · " + period, actor, approval=fingerprint)
    elif action in ("now", "again"):
        live = snapshot(pub, state, release, fingerprint, datetime.now(MOSCOW))
        retry = live["manualRetry"]
        if action == "again":
            if same and manual.get("skip") and now < release.publish_at <= datetime.now(MOSCOW):
                raise ValueError("Наступило время плановой отправки. Обновите выпуск и проверьте историю.")
            if not retry:
                raise ValueError("Нет неудачных отправок для повтора")
            if not same:
                manual = state["manual"] = dict(fingerprint=fingerprint, results={}, skip=False)
            # Derive the allowlist from durable state, never from client input.
            manual["retry_keys"] = live["retryKeys"]
            for key in live["retryKeys"]:
                manual["results"][key] = "failed"
        else:
            if retry:
                raise ValueError("Повторите только неудачные отправки")
            if data.get("confirm") is not True or type(data.get("skip")) is not bool:
                raise ValueError("Подтвердите отправку")
            if data["skip"] and (not info["canSkip"] or datetime.now(MOSCOW) >= release.publish_at):
                raise ValueError("Время отправки изменилось. Обновите выпуск.")
            if uncertain:
                raise ValueError("Проверьте чат. Результат прошлой отправки неизвестен.")
            if live["phase"] in ("preparing", "sending", "unknown", "superseded", "partial", "failed"):
                raise ValueError("Проверьте состояние доставки перед отправкой.")
            if live["requiresRepeat"] and data.get("repeat") is not True:
                raise ValueError("Выпуск уже отправлен. Подтвердите повтор отдельно.")
            manual = state["manual"] = dict(fingerprint=fingerprint, results={}, skip=data["skip"],
                                            before_due=info["canSkip"])
        pub.store(state, ("Повтор доставки" if action=="again" else "Отправить сейчас") +
                  (" · пропустить ближайшую для успешно доставленных" if manual["skip"] else ""), actor)
        await deliver(pub, state, prepared, actor, manual=manual)
    else:
        raise ValueError("Неизвестная операция")
    return {"saved": True}
