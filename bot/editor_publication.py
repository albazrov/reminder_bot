"""One-use, actor-bound confirmations for publishing the approved month."""
import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
from collections import OrderedDict

from . import schedule_plan as plans
from .readiness import service_lock
from .schedule_editor import EditorConflict, publication_status, require_editor_version
from .ui import plain_text


def _render(registry, actor, sid, month, version, extra, extra_after, view, heading):
    require_editor_version(registry, actor, sid, month, version)
    service = registry.get_service(sid)
    plan = registry.get_schedule_plan(sid, month)
    settings = registry.get_readiness_settings(sid)
    # Per-send choices never change the service defaults.
    if view is not None:
        service = {**service, **{"schedule_publication_" + k: v for k, v in view.items()}}
    changes = service["schedule_publication_show_changes"]
    update = changes and plans.publication_is_update(registry, service, plan)
    # A partial delivery changes the automatic heading on retry. Keep an
    # explicit selection in the signature even when it matches that default.
    if heading is not None:
        service = {**service, "_publication_heading": heading}
    mode = service["schedule_publication_format"]
    if extra_after and mode != "text":
        raise ValueError("Формат изменился. Обновите график перед публикацией.")
    text = plans.approved_publication_preview(registry, service, plan, extra_text=extra, extra_after=extra_after)
    modes = plans.publication_modes(service, plan, mode, approved_only=True)
    title = plans.publication_title(service, month, update, settings, extra_text="" if extra_after else extra)
    notice = None
    if changes and all(plans.publication_edit_source(service, plan, item) for item in modes):
        notice = plans.approved_update_notice(registry, service, plan)
    png = None
    png_title = title
    if "png" in modes:
        if extra_after:
            png_title = plans.publication_title(service, month, update, settings, extra_text=extra)
        png = plans.plan_png(registry, plan, working=False,
                             schedule_source_key=getattr(registry, "schedule_source_key", None))
    preview = {"format": list(modes), "action": plans.publication_preview_action(service, plan, modes)}
    if png:
        preview["png"] = base64.b64encode(png).decode("ascii")
    if service["group_chat_id"] is not None:
        preview["telegram"] = "\n\n".join(
            [plain_text(text if item == "text" else png_title) for item in modes]
            + ([plain_text(notice)] if notice else []))
    if service["max_chat_id"] is not None:
        delivery = plans._max_publication(
            registry, service, plan, approved_only=True, same_approval=True,
            people=registry.readiness_people(sid), settings=settings, modes=modes, png_data=png,
            title=plain_text(title), png_title=plain_text(png_title), extra_text=extra, extra_after=extra_after, previewed=True,
            title_signature=plans._publication_title_signature(service, month, settings, extra, extra_after=extra_after),
            notes_by_day=plans._saved_schedule_notes(registry, sid),
        )
        preview["max"] = "\n\n".join(delivery.parts or []) or "Без изменений"
    require_editor_version(registry, actor, sid, month, version)
    target = [service.get(k) for k in ("group_chat_id", "group_thread_id", "max_chat_id")]
    digest = hashlib.sha256(json.dumps([target, preview, text, title, notice]).encode()).digest()
    kwargs = dict(approved_only=True, mode=mode, expected_text=text, extra_text=extra, extra_after=extra_after,
                  expected_notice=notice, png_data=png, expected_png_title=png_title if png else None)
    return digest, preview, service, plan, kwargs


class Publications:
    def __init__(self):
        self.pending = OrderedDict()

    async def handle(self, registry, bot, actor, sid, month, payload):
        async with service_lock(sid):
            result = await self._locked(registry, bot, actor, sid, month, payload)
        former = result.pop("former_fragments", None)
        if former:
            try:
                cleaned = await plans.cleanup_former_fragments(bot, registry, sid, former, logging.getLogger(__name__))
            except Exception as exc:
                logging.getLogger(__name__).warning("Ошибка очистки прежнего чата (%s)", type(exc).__name__)
                cleaned = False
            if not cleaned:
                result["attention"] = True
        if payload["action"] == "publication_send":
            # The send has completed. A concurrent pause must not hide the
            # unposted notice, but a former editor must no longer receive it.
            with registry._connection(notify=False) as db:
                db.execute("BEGIN")
                registry._require_service_editor(db, actor, sid)
                if not db.execute("SELECT 1 FROM services WHERE id=? AND archived=0", (sid,)).fetchone():
                    raise PermissionError
        else:
            registry.require_active_service_editor(actor, sid)
        return result

    async def _locked(self, registry, bot, actor, sid, month, payload):
        extra = payload.get("extra", "")
        if not isinstance(extra, str) or len(extra) > 1000 or payload.get("operations"):
            raise ValueError("Проверьте текст для отправки и сохраните правки отдельно.")
        version = payload.get("version")
        extra_after = payload.get("extra_after", False)
        if not isinstance(extra_after, bool):
            raise ValueError("Проверьте положение разового текста.")
        view = payload.get("view")
        if view is not None:
            from .editor_settings import _validate_view
            _validate_view(view)
            view = {key: view[key] for key in sorted(view)}
        heading = payload.get("heading")
        if heading not in (None, "initial", "updated"):
            raise ValueError("Проверьте статус заголовка.")
        args = actor, sid, month, version, extra.strip(), extra_after, view, heading
        identity = hashlib.sha256(json.dumps(args).encode()).digest()
        if payload["action"] not in ("publication_send", "publication_preview"):
            raise ValueError("Неизвестная команда.")
        send = payload["action"] == "publication_send"
        if send:
            token = payload.get("confirmation")
            saved = self.pending.get(token) if isinstance(token, str) else None
            if not saved or saved[0] != identity or time.monotonic() >= saved[1]:
                raise ValueError("Откройте предпросмотр заново.")
            del self.pending[token]
        digest, preview, service, plan, kwargs = await asyncio.to_thread(_render, registry, *args)
        if not send:
            token = secrets.token_urlsafe(24)
            self.pending[token] = (identity, time.monotonic() + 300, digest)
            while len(self.pending) > 64:
                self.pending.popitem(last=False)
            return {**preview, "confirmation": token}
        if digest != saved[2]:
            raise EditorConflict
        registry.require_active_service_editor(actor, sid)
        result = await plans.publish(bot, registry, service, plan, actor, logging.getLogger(__name__),
                                     4096, **kwargs)
        status = publication_status(registry, service, month, registry.get_schedule_plan(sid, month))
        for channel in ("telegram", "max"):
            if result.get(channel + "_failed"):
                status[channel] = "Ошибка отправки"
        return {
            "channels": status, "former_fragments": result.get("former_fragments"),
            "pin_failed": result.get("pinned") is False,
            "unsent_notice": result.get("unsent_notice"),
            "attention": bool(result.get("publication_cleanup_failed") or result.get("fragment_cleanup_failed")),
        }
