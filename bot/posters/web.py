"""Authenticated controls for the embedded poster screen."""
import asyncio
import base64
import os
import re
import secrets
import shutil
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryFile

from aiohttp import web

from .controls import controls
from .status import read as delivery_status
from .reading_service import ReadingPlan
from .recipient import RecipientError
from .runtime import MOSCOW, Publisher, approved_for, build, load_templates, occurrence, render_png, validate


def install(app, registry, bot, token):
    from ..report_server import telegram_actor

    directory = os.getenv("REMINDER_POSTER_ROOT")
    if not directory:
        return
    root = Path(directory)
    publisher = Publisher(root, registry, bot)

    reading = ReadingPlan(root, registry, bot)
    pending = {}
    jobs = {}

    async def dispatch(actor, operation, data):
        async with publisher.lock:
            registry.require_active_service_editor(actor, "assembly")
            state = publisher.read()
            if state["revision"] != data.get("revision"):
                # Never replay a stale command. Resolve the race with a scheduled delivery.
                if data.get("repeat") is True:
                    return "stale_repeat"
                live = await asyncio.to_thread(delivery_status, publisher, data, datetime.now(MOSCOW))
                if live.get("phase") == "done":
                    return "done"
                if live.get("phase") in ("partial", "failed", "unknown"):
                    return "partial"
                raise ValueError("Проверьте актуальное состояние выпуска.")
            await controls(publisher, state, actor, data["command"], data)
            results = state["manual"]["results"]
            failed = any(v in ("failed", "pending", "rejected", "superseded") for v in results.values())
            outcome = "partial" if failed else "done"
            state["manual"]["operation"] = operation
            state["manual"]["outcome"] = outcome
            publisher.store(state, "Ручная отправка · " + ("проверьте историю" if failed else "завершена"), actor)
            return outcome

    async def operation_status(action, actor, data):
        operation = data.get("operation")
        if not isinstance(operation, str) or not re.fullmatch("[a-f0-9]{32}", operation):
            raise ValueError("Проверьте номер отправки.")
        key = (actor, operation)
        job = jobs.get(key)
        if not job:
            manual = publisher.read().get("manual", {})
            if manual.get("operation") == operation:
                return dict(outcome=manual.get("outcome", "unknown"))
            if action == "progress":
                return dict(outcome="unknown")
            if data.get("command") not in ("now", "again"):
                raise ValueError("Проверьте команду отправки.")
            if any(not item.done() for item in jobs.values()):
                raise ValueError("Уже идёт отправка. Проверьте историю.")
            while len(jobs) >= 32:
                jobs.pop(next(iter(jobs)))
            job = jobs[key] = asyncio.create_task(dispatch(actor, operation, data))
            job.add_done_callback(lambda task: None if task.cancelled() else task.exception())
        if not job.done():
            return dict(outcome="running")
        try:
            return dict(outcome=job.result())
        except (ValueError, PermissionError, RecipientError):
            raise
        except Exception:
            return dict(outcome="unknown")

    def discard():
        if pending:
            pending["stream"].close()
            pending.clear()

    async def lifecycle(app):
        task = asyncio.create_task(publisher.run())
        plans = asyncio.create_task(reading.run())
        try:
            yield
        finally:
            discard()
            for job in jobs.values():
                job.cancel()
            await asyncio.gather(*jobs.values(), return_exceptions=True)
            plans.cancel()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await plans
            with suppress(asyncio.CancelledError):
                await task

    async def upload(request, actor, state):
        if request.content_type != "application/octet-stream" or request.headers.get("Content-Encoding"):
            raise web.HTTPUnsupportedMediaType()
        if not registry.is_super_admin(actor):
            raise PermissionError
        target = root / "templates/nbc-layers.json"
        offset = int(request.query["offset"])
        size = int(request.query["size"])
        if not 0 < size <= 64 * 1024**2:
            raise ValueError("Размер пакета должен быть от 1 байта до 64 МБ")
        chunk = await asyncio.wait_for(request.read(), timeout=10)
        if not chunk or len(chunk) > 120 * 1024 or offset < 0 or offset + len(chunk) > size:
            raise ValueError("Проверьте размер части пакета")
        if offset == 0:
            discard()
            pending.update(actor=actor, size=size, revision=state["revision"], key=secrets.token_urlsafe(),
                           stream=TemporaryFile(dir=target.parent))
        elif (pending.get("actor") != actor or pending["key"] != request.headers.get("X-Poster-Upload")
              or pending["size"] != size or pending["revision"] != state["revision"]
              or pending["stream"].tell() != offset):
            raise ValueError("Загрузите пакет заново")
        pending["stream"].write(chunk)
        if offset + len(chunk) < size:
            return web.json_response({"key": pending["key"]})
        with NamedTemporaryFile(dir=target.parent, delete=False) as out:
            path = Path(out.name)
        try:
            pending["stream"].seek(0)
            with path.open("wb") as stream:
                await asyncio.to_thread(shutil.copyfileobj, pending["stream"], stream)
            discard()
            templates = await asyncio.to_thread(load_templates, path)
            for name in ("tg", "slide"):
                await asyncio.to_thread(render_png, root, {datetime.now().date(): "причастие"}, templates, name)
            registry.require_active_service_editor(actor, "assembly")
            if not registry.is_super_admin(actor):
                raise PermissionError
            state.update(config={**state["config"], "paused": True}, approved=None, approvals={}, checked=None, published=None)
            for field in ("preview", "preview_card", "preview_choice"):
                state.pop(field, None)
            publisher.store(state, "Шаблоны обновлены. Проверьте выпуск перед возобновлением.", actor, settings=True)
            os.replace(path, target)
            return web.json_response({"saved": True})
        finally:
            discard()
            path.unlink(missing_ok=True)

    async def endpoint(request):
        actor = telegram_actor(request.headers.get("X-Telegram-Init-Data"), token)
        if not actor:
            raise web.HTTPForbidden()
        try:
            registry.require_active_service_editor(actor, "assembly")
            action = request.query.get("action", "read")
            if action == "delivery":
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError("Проверьте параметры выпуска.")
                result = await asyncio.to_thread(delivery_status, publisher, body, datetime.now(MOSCOW))
                registry.require_active_service_editor(actor, "assembly")
                return web.json_response(result, headers={"Cache-Control": "no-store"})
            if action in {"reading", "reading-preview", "reading-save", "reading-status",
                          "reading-send", "reading-retry", "reading-resolve"}:
                body = {} if action == "reading" else await request.json()
                if not isinstance(body, dict):
                    raise ValueError("Проверьте параметры плана.")
                result = await reading.handle(action, actor, body, datetime.now(MOSCOW))
                return web.json_response(result, headers={"Cache-Control": "no-store"})
            if action in ("dispatch", "progress"):
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError("Проверьте параметры отправки.")
                return web.json_response(await operation_status(action, actor, body))
            if action == "settings" and any(not job.done() for job in jobs.values()):
                # Reopening the app must not wait behind a long delivery holding the lock.
                return web.json_response({"field": "dispatch", "error": "Проверяем доставку. Повторно отправлять не нужно."},
                                         status=409)
            actions = {"settings", "draft", "configure", "approve", "now", "again"}
            if action not in actions and action not in {"read", "preview", "save", "retry", "upload"}:
                raise ValueError("Неизвестная операция")
            async with publisher.lock:
                registry.require_active_service_editor(actor, "assembly")
                state = publisher.read()
                if action == "upload":
                    if str(state["revision"]) != request.query.get("revision"):
                        raise ValueError("Обновите страницу перед загрузкой")
                    return await upload(request, actor, state)
                now = datetime.now(MOSCOW)
                data = await request.json() if action not in ("read", "settings") else {}
                if not isinstance(data, dict):
                    raise ValueError("Проверьте параметры выпуска")
                revision = data.get("revision")
                if action in ("draft", "configure", "approve"):
                    floor = state.get("settings_revision", state["revision"])
                    if type(revision) is not int or not floor <= revision <= state["revision"]:
                        detail = " · ".join(filter(None, (state.get("settings_author"), state.get("settings_time"))))
                        return web.json_response(dict(field="conflict", error="Настройки изменены" +
                                                 (" · " + detail if detail else "")), status=400)
                elif action not in ("read", "settings") and state["revision"] != revision:
                    raise ValueError("Выпуск изменился. Проверьте его перед подтверждением.")
                if action in actions:
                    return web.json_response(await controls(publisher, state, actor, action, data))
                c = data.get("config", state["config"])
                if "weeks" in state["config"] or (isinstance(c, dict) and "weeks" in c):
                    raise ValueError("Обновите приложение")
                validate(c)
                anchor = datetime.fromisoformat(state.get("anchor", now.isoformat()))
                if any(c[k] != state["config"][k] for k in ("freq", "day", "time")) or "anchor" not in state:
                    anchor = now.replace(second=0, microsecond=0)
                if c["freq"] == 2:
                    if now.date() > anchor.date() + timedelta(days=6-anchor.weekday()):
                        anchor = now.replace(second=0, microsecond=0)
                    if action == "save" and not c["paused"]:
                        preview = datetime.fromisoformat(data["anchor"])
                        if preview.utcoffset() is None or preview > now or preview.date() != anchor.date():
                            raise ValueError("Откройте свежий предпросмотр ручного выпуска")
                        anchor = preview.astimezone(MOSCOW)
                result = dict(config=c, revision=state["revision"], log=state["log"])
                # Pausing the existing destination must work even when Telegram is unavailable.
                pause = action == "save" and c["paused"]
                unchanged = all(c[k] == state["config"][k] for k in ("tg", "cid", "sendAs"))
                if c["tg"] and action != "retry" and not (pause and unchanged):
                    try:
                        result["channel"] = await publisher.channel(c["cid"], actor, c["sendAs"])
                    except RecipientError as exc:
                        if action != "read":
                            raise
                        result["recipientError"] = str(exc)
                if pause:
                    registry.require_active_service_editor(actor, "assembly")
                    state.pop("tg_error", None)
                    state.update(config=c, actor=actor, anchor=anchor.isoformat(), channel=result.get("channel"),
                                 approved=None, approvals={}, checked=None, published=None)
                    publisher.store(state, "Выпуск приостановлен", actor, settings=True)
                    return web.json_response({"saved": True})
                try:
                    release, paths, images, fingerprint, period = await asyncio.to_thread(
                        build, root, registry, c, now, anchor)
                except (ValueError, FileNotFoundError) as exc:
                    if action != "read":
                        raise
                    return web.json_response({**result, "warning": str(exc) if isinstance(exc, ValueError)
                                              else "Загрузите шаблоны и проверьте установку шрифтов"})
                if action == "retry":
                    if state.get("failed") != fingerprint or c != state["config"]:
                        raise ValueError("Обновите выпуск перед повторной загрузкой")
                    state["checked"] = None
                    publisher.store(state, "Запрошен повтор загрузки на Диск")
                    return web.json_response({"saved": True})
                if action == "save":
                    if fingerprint != data["fingerprint"]:
                        raise ValueError("Данные изменились. Проверьте новый предпросмотр.")
                    registry.require_active_service_editor(actor, "assembly")
                    # A long lead may overlap the previous Sunday's Disk refresh window.
                    delivery = occurrence(c, now, anchor, delivery=True)
                    preserve = c == state["config"] and delivery.start != release.start
                    approvals = {release.start.isoformat(): fingerprint}
                    previous = approved_for(state, delivery)
                    if preserve and previous:
                        approvals[delivery.start.isoformat()] = previous
                    state.pop("tg_error", None)
                    state.pop("approved", None)
                    rejected = state.get("rejected") if preserve and state.get("rejected") != fingerprint else None
                    state.update(config=c, actor=actor, anchor=anchor.isoformat(), approvals=approvals,
                                 channel=result.get("channel"), rejected=rejected,
                                 checked=None, published=state.get("published") if preserve else None)
                    publisher.store(state, "Выпуск одобрен · "+period, actor, settings=True)
                    return web.json_response({"saved": True})
                return web.json_response(dict(result, period=period, start=release.start.isoformat(), anchor=anchor.isoformat(),
                    fingerprint=fingerprint, failed=state.get("failed")==fingerprint, approved=approved_for(state, release)==fingerprint and state.get("rejected")!=fingerprint,
                    publish=release.publish_at.strftime("%d.%m.%Y · %H:%M мск"),
                    prepare=release.prepare_at.strftime("%d.%m.%Y · %H:%M мск"),
                    paths=list(paths.values()), images={k:base64.b64encode(v).decode() for k,v in images.items()}))
        except RecipientError as exc:
            return web.json_response({"field": "cid", "error": str(exc)}, status=400)
        except PermissionError:
            raise web.HTTPForbidden() from None
        except (ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
            return web.json_response({"error": str(exc) if type(exc) is ValueError else "Проверьте параметры выпуска"}, status=400)
        except Exception:
            return web.json_response({"error":"Проверьте шаблоны и доступ бота к чату"}, status=503)

    app.cleanup_ctx.append(lifecycle)
    app.router.add_post("/reports/posters", endpoint)
    return publisher
