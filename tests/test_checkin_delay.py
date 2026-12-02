"""Verify delayed attendance against an isolated Rain transport and the local API."""
import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"backend"))
from api import make_app
from engine import Engine
from rain import Rain
from store import Store


class CheckinDelay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.account = {"domain":"www.yuketang.cn","uid":"student","name":"test",
                        "cookies":{"sessionid":"fixture"}}
        self.store.put("account",self.account,True)
        self.e = Engine(self.store)
        self.e.rain = Rain(self.account["domain"])
        await self.e.rain.http.aclose()
        self.e.rain.http = httpx.AsyncClient(base_url="https://www.yuketang.cn",
                                           transport=httpx.MockTransport(self.remote))
        self.live = {"1":{"name":"测试课堂","classroom":"300"}}
        self.e.rain.rooms = AsyncMock(return_value=self.live)
        self.e.launch_listener = Mock()
        self.store.put(self.e.scoped("authorized-classes"),{"300":"测试课堂"})
        self.checkins = []
        with patch("api.Engine",return_value=self.e):
            app = make_app(self.store)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://local",
                                     headers={"Authorization":"Bearer "+self.store.token})

    def remote(self,request):
        self.assertTrue(request.url.path.endswith("/checkin"))
        self.checkins.append((json.loads(request.content)["lessonId"],time.time()))
        return httpx.Response(200,headers={"Set-Auth":"bearer"},
                              json={"code":0,"data":{"lessonToken":"room","identityId":2}})

    async def asyncTearDown(self):
        await self.http.aclose()
        await self.e.reset()
        self.store.db.close()
        self.tmp.cleanup()

    async def test_delay_setting_validation_persistence_and_account_scope(self):
        self.assertEqual((await self.http.get("/state")).json()["automation"]["checkinDelay"],0)
        for invalid in (-1,0.5,True,3601,"10",None):
            with self.subTest(invalid=invalid):
                response = await self.http.put("/automation/checkin-delay",json={"seconds":invalid})
                self.assertEqual(response.status_code,422)
        for valid in (0,3600,20):
            (await self.http.put("/automation/checkin-delay",json={"seconds":valid})).raise_for_status()
            self.assertEqual((await self.http.get("/state")).json()["automation"]["checkinDelay"],valid)
        self.assertEqual(Engine(self.store).checkin_delay(),20)
        self.e.account = {**self.account,"uid":"other"}
        self.assertEqual(self.e.checkin_delay(),0)
        self.e.account = {**self.account,"cookies":{}}
        self.assertEqual((await self.http.put("/automation/checkin-delay",json={"seconds":10})).status_code,409)
        self.assertEqual(self.e.checkin_delay(),20)

    async def test_delay_runs_once_without_reset_on_discovery_or_setting_change(self):
        self.store.put(self.e.scoped("checkin-delay"),1)
        await self.e.discover()
        task = self.e.join_tasks["1"]
        due = self.e.join_after["1"]
        await asyncio.sleep(0)
        self.assertFalse(self.checkins)
        self.store.put(self.e.scoped("checkin-delay"),60)
        await self.e.discover()
        self.assertIs(self.e.join_tasks["1"],task)
        self.assertEqual(self.e.join_after["1"],due)
        room = (await self.http.get("/state")).json()["rooms"][0]
        self.assertFalse(room["joining"])
        self.assertEqual(room["checkinAfter"],due)
        await asyncio.wait_for(task,3)
        await self.e.discover()
        self.assertEqual(len(self.checkins),1)
        self.assertGreaterEqual(self.checkins[0][1],due)
        self.assertIsNone(self.store.get(self.e.scoped("1/join-after")))

    async def test_manual_checkin_bypasses_delay_without_duplicate(self):
        self.store.put(self.e.scoped("checkin-delay"),60)
        await self.e.discover()
        task = self.e.join_tasks["1"]
        due = self.e.join_after["1"]
        await asyncio.sleep(0)
        (await self.http.post("/rooms/1/join",json={"confirmed":True})).raise_for_status()
        await asyncio.gather(task,return_exceptions=True)
        await self.e.discover()
        self.assertEqual(len(self.checkins),1)
        self.assertLess(self.checkins[0][1],due)
        self.assertTrue(task.cancelled())
        room = (await self.http.get("/state")).json()["rooms"][0]
        self.assertTrue(room["session"])
        self.assertIsNone(room["checkinAfter"])

    async def test_pending_checkin_is_cancelled_when_no_longer_allowed(self):
        self.store.put(self.e.scoped("checkin-delay"),60)
        for cause in ("manual","revoked","ended","logout"):
            with self.subTest(cause=cause):
                self.store.put(self.e.scoped("checkin-mode"),"authorized")
                self.store.put(self.e.scoped("authorized-classes"),{"300":"测试课堂"})
                self.live["1"] = {"name":"测试课堂","classroom":"300"}
                await self.e.discover()
                task = self.e.join_tasks["1"]
                due_key = self.e.scoped("1/join-after")
                await asyncio.sleep(0)
                if cause == "manual":
                    (await self.http.put("/automation/checkin",json={"mode":"manual"})).raise_for_status()
                elif cause == "revoked":
                    self.e.grant_class("300",False)
                elif cause == "ended":
                    self.live.clear()
                    await self.e.discover()
                else:
                    (await self.http.delete("/login")).raise_for_status()
                await asyncio.gather(task,return_exceptions=True)
                self.assertTrue(task.cancelled())
                self.assertFalse(self.checkins)
                self.assertFalse(self.e.join_after)
                self.assertIsNone(self.store.get(due_key))

    async def test_manual_checkin_with_lost_receipt_prevents_automatic_retry(self):
        self.store.put(self.e.scoped("checkin-delay"),60)
        await self.e.discover()
        task = self.e.join_tasks["1"]
        with patch.object(self.e.rain,"checkin",AsyncMock(side_effect=httpx.ReadTimeout("lost receipt"))) as checkin:
            with self.assertRaises(httpx.ReadTimeout):
                await self.e.checkin("1")
            await asyncio.gather(task,return_exceptions=True)
            await self.e.discover()
            checkin.assert_awaited_once_with("1")
        self.assertIn("1",self.e.join_errors)
        self.assertFalse(self.e.join_tasks)
        room = (await self.http.get("/state")).json()["rooms"][0]
        self.assertTrue(room["joinError"])
        self.assertIsNone(room["checkinAfter"])

    async def test_reenable_before_cancelled_task_starts_preserves_new_wait(self):
        self.store.put(self.e.scoped("checkin-delay"),60)
        await self.e.discover()
        old_task = self.e.join_tasks["1"]
        self.e.grant_class("300",False)
        self.e.grant_class("300",True)
        new_task = self.e.join_tasks["1"]
        await asyncio.gather(old_task,return_exceptions=True)
        self.assertTrue(old_task.cancelled())
        self.assertIs(self.e.join_tasks["1"],new_task)
        self.assertIn("1",self.e.join_after)
        self.assertFalse(self.checkins)

    async def test_service_restart_keeps_original_deadline(self):
        self.store.put(self.e.scoped("checkin-delay"),60)
        await self.e.discover()
        due = self.e.join_after["1"]
        due_key = self.e.scoped("1/join-after")
        await self.e.reset()
        self.assertEqual(self.store.get(due_key),due)
        self.store.db.close()
        self.store = Store(Path(self.tmp.name))
        self.e = Engine(self.store)
        self.e.rooms = {"1":"测试课堂"}
        self.e.classrooms = {"1":"300"}
        self.e.checkin = AsyncMock()
        self.store.put(self.e.scoped("checkin-delay"),3600)
        self.e.schedule_join("1")
        self.assertEqual(self.e.join_after["1"],due)
        with patch("engine.time.time",return_value=due+1):
            await self.e.join_tasks["1"]
        self.e.checkin.assert_awaited_once_with("1")

    async def test_connection_retry_keeps_elapsed_delay(self):
        self.store.put(self.e.scoped("checkin-delay"),60)
        await self.e.discover()
        due = self.e.join_after["1"]
        with patch("engine.time.time",return_value=due+1), patch.object(
                self.e.rain,"checkin",AsyncMock(side_effect=httpx.ConnectError("offline"))):
            await self.e.join_tasks["1"]
        self.assertFalse(self.e.join_errors)
        self.assertEqual(self.store.get(self.e.scoped("1/join-after")),due)
        self.e.schedule_join("1")
        self.assertFalse(self.e.join_tasks)
        self.e.join_retry["1"] = 0
        with patch("engine.time.time",return_value=due+1):
            self.e.schedule_join("1")
            await self.e.join_tasks["1"]
        self.assertEqual(len(self.checkins),1)


if __name__ == "__main__":
    unittest.main()
