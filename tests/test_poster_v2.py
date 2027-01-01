import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramBadRequest

from bot.posters.controls import controls
from bot.posters.delivery import deliver, scheduled
from bot.posters.options import STANDARD, caption, paths_for, upgrade
from bot.posters.runtime import DEFAULT, MOSCOW, Publisher, occurrence, validate


class PosterV2(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.registry = Mock()
        self.registry.list_services.return_value = []
        self.registry.service_admin_display_names.return_value = {1: "Анна"}
        self.bot = AsyncMock()
        self.pub = Publisher(self.root, self.registry, self.bot)
        self.now = datetime(2026, 12, 31, 16, tzinfo=MOSCOW)
        self.c = upgrade(dict(DEFAULT, tg=True, cid="-1001", paused=False))
        self.c["weeks"] = 1
        self.c["routes"].append({"cid":"-1001", "topic":45})
        self.release = occurrence(self.c, self.now, self.now)
        self.state = dict(config=self.c, actor=1, revision=0, log=[], anchor=self.now.isoformat())
        self.images = {"slide":b"slide", "tg":b"tg"}
        self.prepared = (self.release, {}, self.images, "version", "10 января — 7 февраля")
        self.clock = self.enterContext(patch("bot.posters.controls.datetime"))
        self.clock.now.return_value = self.now
        self.clock.fromisoformat = datetime.fromisoformat
        self.enterContext(patch("bot.posters.controls.build", return_value=self.prepared))
        self.enterContext(patch("bot.posters.controls.thumbnail", return_value="image"))
        for mod in ("controls", "delivery"):
            self.enterContext(patch("bot.posters."+mod+".check_route", return_value="Чат"))

    async def request(self, action, **data):
        return await controls(self.pub, self.state, 1, action, {"fingerprint":"version", **data})

    def test_calendar_and_paths(self):
        self.assertEqual(self.release.publish_at.isoformat(), "2027-01-01T18:00:00+03:00")
        self.assertEqual(self.release.start.isoformat(), "2027-01-10")
        self.assertEqual(occurrence(self.c,self.now+timedelta(days=7),self.now).start.isoformat(),"2027-01-17")
        self.c["folders"].append("/Архив/{год}/{месяц}/{дата}")
        paths = paths_for(self.release, self.c, ("16x9","1x1"))
        self.assertEqual(len(paths),4)
        self.assertIn("/01 ЯНВАРЬ 2027/10.01.2027/Служение/",paths[0,"16x9"])
        self.assertEqual(paths[1,"1x1"],"/Архив/2027/01/10.01.2027/Собрание_2027-01-10_1x1.png")
        with self.assertRaises(ValueError):
            paths_for(self.release,dict(self.c,folders=[STANDARD]*2),("16x9",))

    async def test_lead_can_advance_and_restore_preview(self):
        self.state["anchor"]=datetime(2027,1,4,12,tzinfo=MOSCOW).isoformat()
        self.clock.now.return_value=datetime(2027,1,9,20,tzinfo=MOSCOW)
        self.c.update(day=0,lead=1)
        for hours,date in [(1,"2027-01-04"),(48,"2027-01-11"),(1,"2027-01-04")]:
            result=await self.request("draft",config=dict(self.c,lead=hours))
            self.assertEqual(result["date"],date)
            self.assertEqual(result["savedDatesByLead"][str(hours)],date)

    async def test_saved_friday_rolls_over_during_saturday_draft(self):
        self.clock.now.return_value=datetime(2027,1,3,11,59,tzinfo=MOSCOW)
        initial=await self.request("settings")
        self.assertEqual(initial["savedDatesByLead"]["24"],"2027-01-01")
        self.clock.now.return_value=datetime(2027,1,3,12,1,tzinfo=MOSCOW)
        saturday=await self.request("draft",config=dict(self.c,day=5))
        self.assertEqual(saturday["date"],"2027-01-09")
        self.assertEqual(saturday["savedDatesByLead"]["24"],"2027-01-08")

    def test_acceptance_paths(self):
        self.c["folders"]=["/TEST/Афиша/Прогон-01/{дата}/Служение","/TEST/Афиша/Прогон-01/{год}/{месяц}/Копия"]
        validate(self.c)
        paths=paths_for(self.release,self.c,("16x9",))
        self.assertIn("/10.01.2027/Служение/",paths[0,"16x9"])
        self.assertIn("/2027/01/Копия/",paths[1,"16x9"])
        for bad in ["TEST","/TEST//Копия","/TEST/..","/TEST\n/Копия","/TEST/ Копия"]:
            self.c["folders"][1]=bad
            with self.assertRaisesRegex(ValueError,"Папка № 2"):
                validate(self.c)

    def test_invalid_destinations(self):
        for change in (dict(weeks=True),dict(weeks=-1),dict(routes=self.c["routes"]*2),
                       dict(routes=[dict(cid="-12",topic=-2)]),dict(folders=["/../private"]),
                       dict(folders=["relative"]),dict(folders=["//dir"])):
            with self.assertRaises(ValueError):
                validate({**self.c,**change})

    def test_rich_caption(self):
        self.c.update(caption="<&> {период}",rich=[
            dict(text="<&>", marks="biu", url="https://example.org/?a=1&b=2"),
            dict(text=" {период}", marks="", url="")])
        self.assertEqual(caption(self.c,"Неделя"),
            '<a href="https://example.org/?a=1&amp;b=2"><u><i><b>&lt;&amp;&gt;</b></i></u></a> Неделя')
        self.c["rich"][0]["url"] = "javascript:alert(1)"
        with self.assertRaises(ValueError):
            validate(self.c)

    async def test_configure_does_not_approve(self):
        self.c["disk"] = False
        await self.request("configure")
        self.assertEqual(self.state["approvals"],{})
        self.assertEqual(self.state["history"][0]["author"],"Анна")
        self.assertIn("мск",self.state["history"][0]["time"])
        self.bot.send_photo.assert_not_called()
        await self.request("approve")
        self.assertEqual(self.state["approvals"],{"2027-01-10":"version"})
        self.bot.send_photo.assert_not_called()
        with self.assertRaises(ValueError):
            await self.request("now",confirm=True,skip=False,fingerprint="stale")

    async def test_immediate_skip_and_partial_retry(self):
        self.c["disk"] = False
        self.bot.send_photo.side_effect = [None,TelegramBadRequest(method=Mock(),message="topic closed"),None]
        await self.request("now",confirm=True,skip=True)
        self.assertEqual(self.bot.send_photo.await_count,2)
        self.assertNotIn("message_thread_id",self.bot.send_photo.await_args_list[0].kwargs)
        self.assertEqual(self.bot.send_photo.await_args.kwargs["message_thread_id"],45)
        self.assertEqual(scheduled(self.state,self.release),{"tg:-1001:0":"sent"})
        self.assertTrue((await self.request("settings"))["retry"])
        await self.request("again")
        self.assertEqual(self.bot.send_photo.await_count,3)
        await deliver(self.pub,self.state,self.prepared,1)
        self.assertEqual(self.bot.send_photo.await_count,3)
        with self.assertRaises(ValueError):
            await self.request("again")

    async def test_immediate_without_skip_preserves_schedule(self):
        self.c.update(disk=False,sendAs=1)
        await self.request("now",confirm=True,skip=False)
        await deliver(self.pub,self.state,self.prepared,1)
        self.assertEqual(self.bot.send_document.await_count,4)
        self.assertEqual(self.bot.send_document.await_args.kwargs["parse_mode"],"HTML")

    async def test_paused_and_manual_no_schedule(self):
        self.c.update(disk=False,paused=True)
        with self.assertRaises(ValueError):
            await self.request("now",confirm=True,skip=True)
        await self.request("now",confirm=True,skip=False)
        self.c.update(paused=False,freq=2,mode=1)
        self.pub.store(self.state,"Вручную")
        await self.pub.tick(self.release.publish_at)
        self.assertEqual(self.bot.send_photo.await_count,2)

    async def test_unknown_status_prevents_retry(self):
        self.c.update(disk=False)
        self.bot.send_photo.side_effect = TimeoutError
        await self.request("now",confirm=True,skip=True)
        with self.assertRaises(ValueError):
            await self.request("now",confirm=True,skip=True)
        await deliver(self.pub,self.pub.read(),self.prepared,1)
        self.assertEqual(self.bot.send_photo.await_count,2)

    async def test_two_new_folders_and_missing_credential(self):
        self.c.update(tg=False,folders=["/TEST/{дата}/Служение","/TEST/{год}/Копия"])
        paths=paths_for(self.release,self.c,("16x9",))
        self.prepared[1].update(paths)
        disk=AsyncMock()
        disk.api.return_value=None
        with patch.dict(os.environ,CREDENTIALS_DIRECTORY=str(self.root)), patch(
                "bot.posters.delivery.Disk",return_value=disk):
            self.assertFalse((await self.request("settings"))["diskAvailable"])
            await self.request("now",confirm=True,skip=True)
            disk.publish.assert_not_called()
            self.assertIn("не подключён",self.state["log"][0])
            (self.root/"yandex").write_text("mock")
            self.assertTrue((await self.request("settings"))["diskAvailable"])
            disk.publish.side_effect=["uploaded and verified","already verified"]
            await self.request("again")
            latest,previous=self.state["history"][:2]
            self.assertEqual(latest["event"],"Проверено без повторной загрузки")
            self.assertEqual(previous["event"],"Загружено на Диск")
            datetime.strptime(previous["time"],"%d.%m.%Y · %H:%M:%S мск")
            for path in paths.values():
                disk.api.assert_any_await(path.rsplit("/",1)[0],method="PUT")
                disk.publish.assert_any_await(path,b"slide",True)

    def test_delivery_identity_ignores_only_route_names(self):
        from bot.posters.runtime import build
        def fingerprint():
            return build(self.root,self.pub.registry,self.c,self.now,self.now)[3]
        with patch("bot.posters.runtime.schedule",return_value={self.release.start:"Собрание"}), patch(
                "bot.posters.runtime.poster_images",return_value=self.images):
            initial=fingerprint()
            self.c["routes"][1]["name"]="Объявления"
            self.assertEqual(fingerprint(),initial)
            self.c["routes"][1]["topic"]=46
            self.assertNotEqual(fingerprint(),initial)

    async def test_named_topic_keeps_numeric_delivery_id(self):
        self.c["routes"][1]["name"]="Объявления"
        validate(self.c)
        await self.request("now",confirm=True,skip=False)
        self.assertEqual(self.bot.send_photo.await_args.kwargs["message_thread_id"],45)
        self.assertTrue(any(item.get("event")=="Отправлено в Telegram" for item in self.state["history"]))

    async def test_only_failed_disk_path_retried(self):
        self.c.update(tg=False,folders=[STANDARD,"/Архив/{дата}"])
        paths=paths_for(self.release,self.c,("16x9",))
        self.prepared[1].update(paths)
        (self.root/"yandex").write_text("mock")
        disk=AsyncMock()
        disk.destination.return_value="/Служение/example.png"
        disk.api.return_value={"type":"dir"}
        disk.publish.side_effect=[None,TimeoutError,None,None,None]
        with patch.dict(os.environ,CREDENTIALS_DIRECTORY=str(self.root)), patch(
                "bot.posters.delivery.Disk",return_value=disk):
            await self.request("now",confirm=True,skip=True)
            await self.request("again")
            self.assertEqual(disk.publish.await_count,3)
            self.assertEqual(disk.publish.await_args.args[0],paths[1,"16x9"])
            self.images["slide"]=b"changed"
            await deliver(self.pub,self.state,self.prepared,1,approved=False)
            self.assertEqual(disk.publish.await_count,5)

    async def test_shifted_release_refresh_before_next_preview(self):
        self.c.update(tg=False)
        self.prepared[1].update(paths_for(self.release,self.c,("16x9",)))
        (self.root/"yandex").write_text("mock")
        disk=AsyncMock()
        disk.destination.return_value="/Служение/example.png"
        with patch.dict(os.environ,CREDENTIALS_DIRECTORY=str(self.root)), patch(
                "bot.posters.delivery.Disk",return_value=disk), patch(
                "bot.posters.runtime.build",return_value=self.prepared):
            await self.request("now",confirm=True,skip=True)
            self.images["slide"]=b"changed"
            await self.pub.tick(self.release.publish_at+timedelta(days=4))
            self.assertEqual(disk.publish.await_count,2)
            self.assertEqual(disk.publish.await_args.args[1],b"changed")
            self.bot.send_photo.assert_not_called()

    async def test_image_key_survives_delivery_changes(self):
        result=await self.request("settings")
        draft=await self.request("draft",config=dict(self.c,file="new.png"),imageKey=result["imageKey"])
        self.assertNotIn("images",draft)
        self.assertTrue(draft["paths"][0].endswith("/new.png"))

    async def test_auto_requires_confirmation_and_manual_skip_expires(self):
        self.c["mode"]=1
        with self.assertRaises(ValueError):
            await self.request("configure")
        await self.request("configure",automatic=True)
        self.clock.now.return_value=self.release.publish_at
        with self.assertRaises(ValueError):
            await self.request("now",skip=True,confirm=True)

    async def test_schedule_does_not_send_before_approval_or_repeat(self):
        self.c.update(disk=False)
        self.state["preview"]="version"
        await self.request("configure")
        with patch("bot.posters.runtime.build",return_value=self.prepared):
            await self.pub.tick(self.release.publish_at)
            self.bot.send_photo.assert_not_called()
            self.state=self.pub.read()
            await self.request("approve")
            await self.pub.tick(self.release.publish_at)
            await self.pub.tick(self.release.publish_at+timedelta(minutes=30))
            self.assertEqual(self.bot.send_photo.await_count,2)

    async def test_http_upgrade_revision_and_authorization(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from bot.posters.web import install

        self.enterContext(patch.dict(os.environ, REMINDER_POSTER_ROOT=str(self.root)))
        actor = self.enterContext(patch("bot.report_server.telegram_actor",return_value=1))
        self.enterContext(patch.object(Publisher,"run",return_value=None))
        app = web.Application()
        install(app,self.registry,self.bot,"test")
        url="/reports/posters?action="
        async with TestClient(TestServer(app)) as client:
            info=await (await client.post(url+"settings")).json()
            self.assertTrue(info["legacy"])
            self.assertEqual(info["config"]["weeks"],0)
            self.assertFalse(self.pub.path.exists())
            payload=dict(config=info["config"],revision=0)
            self.pub.store(self.pub.read(),"Фоновая проверка")
            self.assertEqual((await client.post(url+"draft",json=payload)).status,200)
            self.assertEqual((await client.post(url+"now",json=payload)).status,400)
            self.assertEqual((await client.post(url+"configure",json=payload)).status,200)
            conflict=await client.post(url+"configure",json=payload)
            self.assertEqual(conflict.status,400)
            self.assertEqual((await conflict.json())["field"],"conflict")
            self.assertEqual(self.pub.read()["settings_revision"],2)
            self.assertEqual((await client.post(url+"save",json=dict(payload,revision=1))).status,400)
            actor.return_value=None
            self.assertEqual((await client.post(url+"settings")).status,403)
        self.bot.send_photo.assert_not_called()

    async def test_disk_change_does_not_unlock_unknown_telegram_attempt(self):
        self.c.update(disk=False)
        self.bot.send_photo.side_effect = TimeoutError
        await self.request("now",confirm=True,skip=False)
        self.c.update(file="другая.png")
        self.state["manual"]["fingerprint"]="before"
        self.assertTrue((await self.request("settings"))["uncertain"])
        with self.assertRaises(ValueError):
            await self.request("now",confirm=True,skip=False)
        self.assertEqual(self.bot.send_photo.await_count,2)

    async def test_upgrade_transfers_previous_release_and_normalizes_folder(self):
        legacy = dict(DEFAULT,folder=" Служение ",tg=True,cid="-1001")
        self.state.update(config=legacy,sent={"2027-01-03":"pending","2027-01-10":"sent"})
        self.assertEqual(upgrade(legacy)["folders"],[STANDARD])
        await self.request("configure",config=self.c)
        slots=self.state["deliveries"]
        self.assertEqual(slots["2027-01-03"]["tg:-1001:0"],"pending")
        self.assertEqual(slots["2027-01-10"]["tg:-1001:0"],"sent")

    async def test_older_release_cannot_reclaim_fixed_path(self):
        self.c.update(tg=False,folders=["/Зал"],file="афиша.png")
        self.prepared[1].update(paths_for(self.release,self.c,("16x9",)))
        later=occurrence(self.c,self.now+timedelta(days=7),self.now)
        (self.root/"yandex").write_text("mock")
        disk=AsyncMock()
        disk.api.return_value={"type":"dir"}
        with patch.dict(os.environ,CREDENTIALS_DIRECTORY=str(self.root)), patch(
                "bot.posters.delivery.Disk",return_value=disk):
            await deliver(self.pub,self.state,self.prepared,1)
            await deliver(self.pub,self.state,(later,*self.prepared[1:]),1)
            self.images["slide"]=b"old"
            await deliver(self.pub,self.state,self.prepared,1)
            self.assertEqual(disk.publish.await_count,2)
            self.assertEqual(scheduled(self.state,self.release)["disk:/Зал/афиша.png"],"superseded")
            live = (await self.request("settings"))["delivery"]
            self.assertEqual(live["phase"], "superseded")
            self.assertEqual(live["items"][0]["status"], "superseded")

    def test_longest_period_is_validated_before_approval(self):
        for size in (999,1000):
            label="x"*size+"{период}"
            config=dict(self.c,caption=label,rich=[dict(text=label,marks="",url="")])
            if size==999:
                validate(config)
            else:
                with self.assertRaisesRegex(ValueError,"1024"):
                    validate(config)

    async def test_resolved_date_alias_cannot_overwrite_newer_slide(self):
        self.c.update(tg=False,folders=[STANDARD,"/2027-01-10/Служение"],file="пример.png")
        self.prepared[1].update(paths_for(self.release,self.c,("16x9",)))
        later=occurrence(self.c,self.now+timedelta(days=7),self.now)
        new_paths=paths_for(later,self.c,("16x9",))
        (self.root/"yandex").write_text("mock")
        disk=AsyncMock()
        disk.destination.side_effect=lambda rel,*args:f"/{rel.start}/Служение/file.png"
        disk.api.return_value={"type":"dir"}
        with patch.dict(os.environ,CREDENTIALS_DIRECTORY=str(self.root)), patch(
                "bot.posters.delivery.Disk",return_value=disk):
            await deliver(self.pub,self.state,self.prepared,1)
            await deliver(self.pub,self.state,(later,new_paths,{"slide":b"new"},"b","Далее"),1)
            disk.publish.reset_mock()
            self.images["slide"]=b"edited"
            for approved in (False,True):
                await deliver(self.pub,self.state,self.prepared,1,approved=approved)
            disk.publish.assert_not_called()
            self.assertEqual(scheduled(self.state,self.release)["published"],[])

    async def test_scheduled_flood_limit_survives_reload_and_retries_only_the_topic(self):
        from aiogram.exceptions import TelegramRetryAfter

        self.c.update(disk=False,mode=1)
        self.state["preview"]="version"
        self.pub.store(self.state,"Автоматически")
        self.bot.send_photo.side_effect=[
            None,TelegramRetryAfter(method=Mock(),message="retry later",retry_after=90),None,
        ]
        pub=self.release.publish_at
        with patch("bot.posters.runtime.build",return_value=self.prepared), patch(
                "bot.posters.delivery.time") as clock:
            for seconds,count in [(0,2),(60,2),(120,3),(1200,3)]:
                now=pub+timedelta(seconds=seconds)
                clock.time.return_value=now.timestamp()
                await self.pub.tick(now)
                self.assertEqual(self.bot.send_photo.await_count,count)
        self.assertEqual(self.bot.send_photo.await_args.kwargs["message_thread_id"],45)
        slot=scheduled(self.pub.read(),self.release)
        self.assertFalse(slot["retry_after"])
        self.assertEqual(slot["tg:-1001:45"],"sent")
