"""Regression checks for stale lessons, reconnects and persistent local removal."""
import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx
from websockets.asyncio.server import serve

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"backend"))
from api import make_app
from engine import Engine, ROOM_IDLE_SECONDS
from rain import Rain
from store import Store


class RoomLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.store.put("account",{"domain":"www.yuketang.cn","uid":"student","name":"test","cookies":{}},True)
        self.e = Engine(self.store)
        self.e.rain = Rain("www.yuketang.cn")
        self.live = {"1":{"name":"Test classroom","classroom":"300"}}
        self.e.rain.rooms = AsyncMock(return_value=self.live)
        self.e.launch_listener = Mock()
        self.store.put(self.e.scoped("checkin-mode"),"manual")
        await self.e.discover()
        self.start = self.e.room_activity("1")["at"]

    async def asyncTearDown(self):
        await self.e.reset()
        self.store.db.close()
        self.tmp.cleanup()

    async def test_one_hour_removes_room_and_stale_listing_cannot_revive_it(self):
        with patch("engine.time.time",return_value=self.start+ROOM_IDLE_SECONDS-1):
            await self.e.discover()
            self.assertIn("1",self.e.rooms)
        with patch("engine.time.time",return_value=self.start+ROOM_IDLE_SECONDS):
            await self.e.discover()
            self.assertNotIn("1",self.e.rooms)
            await self.e.discover()
            self.assertNotIn("1",self.e.rooms)
        self.assertTrue(self.store.get(self.e.scoped("1/closed")))
        self.assertEqual(len(self.store.rows("SELECT * FROM events WHERE event_key=?",(self.e.scoped("1/closed"),))),1)

    async def test_heartbeat_polling_and_reconnect_do_not_reset_activity(self):
        await self.e.event("1",{"op":"hello"})
        started = self.e.room_activity("1")["at"]
        with patch("engine.time.time",return_value=started+3500):
            for op in ("hello","ping","pong","heartbeat","fetchtimeline"):
                await self.e.event("1",{"op":op,"dt":time.time()*1000})
            await self.e.discover()
        self.assertEqual(self.e.room_activity("1")["at"],started)
        with patch("engine.time.time",return_value=started+3600):
            await self.e.discover()
        self.assertFalse(self.e.rooms)

    async def test_teacher_activity_restarts_idle_period(self):
        with patch("engine.time.time",return_value=self.start+3500):
            await self.e.event("1",{"op":"slidenav"})
        with patch("engine.time.time",return_value=self.start+3600):
            await self.e.discover()
        self.assertIn("1",self.e.rooms)
        self.assertEqual(self.e.room_activity("1")["at"],self.start+3500)
        with patch("engine.time.time",return_value=self.start+7100):
            await self.e.discover()
        self.assertFalse(self.e.rooms)

    async def test_first_timeline_recognizes_a_room_that_was_already_idle(self):
        old = self.start-4000
        await self.e.event("1",{"op":"hello","timeline":[{"type":"slide","dt":old*1000},
                            {"dt":"invalid"},{"dt":(self.start+9999)*1000},None]})
        self.assertEqual(self.e.room_activity("1")["at"],old)
        await self.e.discover()
        self.assertFalse(self.e.rooms)

    async def test_repeated_timeline_does_not_age_or_refresh_observed_activity(self):
        await self.e.event("1",{"op":"slidenav"})
        observed = self.e.room_activity("1")["at"]
        with patch("engine.time.time",return_value=observed+500):
            await self.e.event("1",{"op":"hello","timeline":[{"dt":observed-50}]})
        self.assertEqual(self.e.room_activity("1")["at"],observed)

    async def test_open_question_and_scheduled_checkin_defer_removal(self):
        self.e.open["1"] = {"p":{"deadline":self.start+4000}}
        with patch("engine.time.time",return_value=self.start+3600):
            await self.e.discover()
        self.assertIn("1",self.e.rooms)
        task = asyncio.create_task(asyncio.sleep(100))
        self.e.join_tasks["1"] = task
        with patch("engine.time.time",return_value=self.start+4000):
            self.assertFalse(self.e.room_idle("1"))
            self.e.join_tasks.pop("1")
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            await self.e.discover()
        self.assertFalse(self.e.rooms)

    async def test_removal_survives_restart_preserves_history_and_allows_next_lesson(self):
        self.store.put(self.e.scoped("authorized-classes"),{"300":"Test classroom"})
        self.store.db.execute("INSERT INTO decks VALUES (?,?,?,?,?,?)",(self.e.owner,"1","deck","Saved","[]",self.start))
        self.store.db.execute("INSERT INTO jobs(owner,lesson,problem,created,payload,state) VALUES (?,?,?,?,?,?)",
                              (self.e.owner,"1","p",self.start,"{}","ready"))
        with patch("engine.time.time",return_value=self.start+3600):
            await self.e.discover()
        await self.e.reset()
        self.store.db.close()
        self.store = Store(Path(self.tmp.name))
        self.e = Engine(self.store)
        self.e.rain = Rain("www.yuketang.cn")
        self.e.rain.rooms = AsyncMock(return_value={**self.live,"2":{"name":"Next lesson","classroom":"300"}})
        await self.e.discover()
        self.assertEqual(set(self.e.rooms),{"2"})
        self.assertTrue(self.e.policy("2"))
        self.assertEqual(len(self.store.rows("SELECT * FROM jobs")),1)
        self.assertEqual(len(self.store.rows("SELECT * FROM decks")),1)
        self.e.account = {**self.e.account,"uid":"another-student"}
        self.e.launch_listener = Mock()
        await self.e.discover()
        self.assertIn("1",self.e.rooms)

    async def test_activity_clock_survives_engine_restart(self):
        await self.e.event("1",{"op":"slidenav"})
        observed = self.e.room_activity("1")["at"]
        await self.e.reset()
        self.e = Engine(self.store)
        self.e.rain = Rain("www.yuketang.cn")
        self.e.rain.rooms = AsyncMock(return_value=self.live)
        with patch("engine.time.time",return_value=observed+3600):
            await self.e.discover()
        self.assertFalse(self.e.rooms)

    async def test_finished_event_cancels_workers_and_cleans_connection_state(self):
        self.e.connected.add("1")
        self.e.open["1"] = {"p":{"deadline":time.time()+9999}}
        worker = asyncio.create_task(asyncio.sleep(100))
        self.e.workers[(self.e.owner,"1","p")] = worker
        async def stream(*_):
            yield {"op":"lessonfinished"}
        self.e.rain.stream = stream
        listener = asyncio.create_task(self.e.listen("1"))
        self.e.listeners["1"] = listener
        await asyncio.wait_for(listener,2)
        self.assertTrue(worker.cancelled())
        self.assertFalse(self.e.rooms)
        self.assertFalse(self.e.open)
        self.assertFalse(self.e.connected)
        await self.e.discover()
        self.assertFalse(self.e.rooms)

    async def test_finished_message_is_accepted_as_first_websocket_frame(self):
        async def teacher(ws):
            await ws.recv()
            await ws.send(json.dumps({"op":"lessonfinished"}))
        async with serve(teacher,"127.0.0.1",0) as server:
            self.e.rain.ws = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            with patch("websockets.asyncio.client.get_proxy",return_value=None):
                frames = [event async for event in self.e.rain.stream("1",{"userid":1,"auth":"test"})]
        self.assertEqual(frames,[{"op":"lessonfinished"}])

    async def test_api_snapshot_removes_idle_room(self):
        with patch("api.Engine",return_value=self.e):
            app = make_app(self.store)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url="http://local",
                                    headers={"Authorization":"Bearer "+self.store.token}) as client:
            state = (await client.get("/state")).json()
            self.assertEqual(state["rooms"][0]["lastActivity"],self.start)
            with patch("engine.time.time",return_value=self.start+3600):
                await self.e.discover()
            self.assertFalse((await client.get("/state")).json()["rooms"])


if __name__ == "__main__":
    unittest.main()
