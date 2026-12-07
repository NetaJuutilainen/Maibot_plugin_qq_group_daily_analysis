import asyncio
import base64
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "daily_analysis_recovery_4k", ROOT / "plugin.py", submodule_search_locations=[str(ROOT)])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

DAY = "2026-12-05"


def png_base64():
    stream = io.BytesIO()
    Image.new("RGB", (24, 48), "white").save(stream, format="PNG")
    return base64.b64encode(stream.getvalue()).decode("ascii")


class ComicRecovery4KTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.plugin = module.GroupDailyAnalysisPlugin()
        self.plugin._plugin_config_instance = module.DailyAnalysisConfig()
        self.plugin._ctx = SimpleNamespace(
            logger=Mock(),
            paths=SimpleNamespace(data_dir=Path(self.temp.name)),
            send=SimpleNamespace(image=AsyncMock(return_value=True), text=AsyncMock()),
            api=SimpleNamespace(),
            call_capability=AsyncMock(return_value={}),
        )
        self.plugin._report_store = module.ReportStore(Path(self.temp.name))
        self.plugin._comic_book = module.ComicRequestBook(Path(self.temp.name) / "comic_requests.json")
        self.plugin._drawpic_probe = None
        self.plugin._config_save_lock = asyncio.Lock()
        self.plugin._config_toml_path = ""
        self.plugin._live_persona_cache = None
        self.plugin._live_persona_ts = 0.0
        self.plugin._stats_loaded = False
        self.plugin._tasks = []
        self.plugin._jobs = module.JobManager(self.plugin._spawn, Mock())
        self.plugin._comic_cfg().enabled = True
        self.streams = {"123": "stream-a", "456": "stream-b"}
        self.plugin._webui_group = lambda group_id: (self.streams[group_id], "测试群")
        self.plugin._drawpic_ready = AsyncMock(return_value=True)

    async def asyncTearDown(self):
        tasks = list(self.plugin._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def record(self, group_id, request_id, *, task_id="", status="waiting_image"):
        self.plugin._comic_book.record(request_id, group_id, DAY, "four_panel", "提示词")
        self.plugin._comic_book.update(
            request_id, task_id=task_id, status=status, comic_transfer=True)

    async def test_two_groups_recover_with_bound_values(self):
        self.record("123", "comic-4k-aaaaaaaaaaaa", task_id="task-a")
        self.record("456", "comic-4k-bbbbbbbbbbbb", task_id="task-b")
        seen = []

        async def peek(entry):
            return {"task_id": entry["task_id"], "status": "completed", "comic_transfer": True}

        async def resume(job, stream_id, group_id, day, entry):
            seen.append((stream_id, group_id, day, entry["request_id"], entry["task_id"]))
            return "ok"

        self.plugin._comic_peek = peek
        self.plugin._comic_resume_work = resume
        await self.plugin._comic_recover_pending()
        await asyncio.gather(*list(self.plugin._jobs._tasks.values()), return_exceptions=True)

        self.assertEqual(seen, [
            ("stream-a", "123", DAY, "comic-4k-aaaaaaaaaaaa", "task-a"),
            ("stream-b", "456", DAY, "comic-4k-bbbbbbbbbbbb", "task-b"),
        ])
        self.assertNotIn("submit", self.plugin._comic_book.latest("123", DAY)["status"])

    async def test_pending_request_does_not_take_group_job_slot(self):
        self.record("123", "comic-4k-aaaaaaaaaaaa", task_id="task-a")
        self.plugin._comic_peek = AsyncMock(return_value=(
            {"task_id": "task-a", "status": "running", "comic_transfer": True}))

        await self.plugin._comic_recover_pending()

        self.assertEqual(self.plugin._jobs.active_count(), 0)
        self.assertEqual(self.plugin._comic_book.get("comic-4k-aaaaaaaaaaaa")["status"], "waiting_image")

    async def test_request_lookup_persists_task_id_without_submit(self):
        self.record("123", "comic-4k-aaaaaaaaaaaa")
        calls = []

        class Client:
            def __init__(self, api):
                pass

            async def request(self, request_id):
                calls.append(("request", request_id))
                return {"task_id": "task-a", "status": "completed", "comic_transfer": True}

        with unittest.mock.patch.object(module, "DrawpicClient", Client):
            remote = await self.plugin._comic_peek(
                self.plugin._comic_book.get("comic-4k-aaaaaaaaaaaa"))

        entry = self.plugin._comic_book.get("comic-4k-aaaaaaaaaaaa")
        self.assertEqual(calls, [("request", "comic-4k-aaaaaaaaaaaa")])
        self.assertEqual(remote["task_id"], "task-a")
        self.assertEqual(entry["task_id"], "task-a")
        self.assertTrue(entry["comic_transfer"])

    async def test_stale_and_ambiguous_delivery_are_never_scheduled(self):
        for request_id, status in (
                ("comic-4k-aaaaaaaaaaaa", "waiting_image"),
                ("comic-4k-bbbbbbbbbbbb", "send_unconfirmed"),
                ("comic-4k-cccccccccccc", "cancelled")):
            self.record("123", request_id, task_id=request_id[-5:], status=status)
        latest = self.plugin._comic_book.latest("123", DAY)
        self.assertEqual(latest["request_id"], "comic-4k-cccccccccccc")
        self.plugin._comic_peek = AsyncMock(return_value=(
            {"task_id": "task-c", "status": "completed", "comic_transfer": True}))

        await self.plugin._comic_recover_pending()

        self.assertEqual(self.plugin._jobs.active_count(), 0)

    async def test_crash_recovery_uses_same_request_and_task(self):
        self.record("123", "comic-4k-aaaaaaaaaaaa", task_id="task-a")
        reopened = module.ComicRequestBook(Path(self.temp.name) / "comic_requests.json")
        self.plugin._comic_book = reopened
        calls = []

        class Client:
            def __init__(self, api):
                pass

            async def task(self, task_id):
                calls.append(("task", task_id))
                return {"task_id": task_id, "status": "completed", "comic_transfer": True}

        resumed = []

        async def resume(job, stream_id, group_id, day, entry):
            resumed.append((stream_id, group_id, day, entry["request_id"], entry["task_id"]))
            return "ok"

        self.plugin._comic_resume_work = resume
        with unittest.mock.patch.object(module, "DrawpicClient", Client):
            await self.plugin._comic_recover_pending()
            await asyncio.gather(*list(self.plugin._jobs._tasks.values()), return_exceptions=True)

        self.assertEqual(calls, [("task", "task-a")])
        self.assertEqual(resumed, [
            ("stream-a", "123", DAY, "comic-4k-aaaaaaaaaaaa", "task-a")])

    async def test_matching_unsent_archive_is_resent_without_generation(self):
        self.record("123", "comic-4k-aaaaaaaaaaaa", task_id="task-a", status="completed")
        self.plugin._report_store.save_comic("123", DAY, png_base64(), {
            "group_name": "测试群", "style": "four_panel",
            "request_id": "comic-4k-aaaaaaaaaaaa", "task_id": "task-a", "prompt": "p",
            "storyboard": {}, "message_count": 20, "version": "1.7.0"})
        self.plugin._comic_peek = AsyncMock(return_value={
            "task_id": "task-a", "status": "running", "comic_transfer": True})

        await self.plugin._comic_recover_pending()
        await asyncio.gather(*list(self.plugin._jobs._tasks.values()), return_exceptions=True)

        self.plugin.ctx.send.image.assert_awaited_once()
        entry = self.plugin._comic_book.get("comic-4k-aaaaaaaaaaaa")
        self.assertEqual((entry["status"], entry["sent"]), ("completed", True))

    async def test_missing_transfer_flag_keeps_regular_wait_budget(self):
        self.record("123", "comic-4k-aaaaaaaaaaaa", task_id="task-a", status="running")
        self.plugin._comic_book.update("comic-4k-aaaaaaaaaaaa", comic_transfer=False)
        self.save_daily = self.plugin._report_store.save(
            "123", DAY, png_base64(), "<html>report</html>",
            {"group_name": "测试群", "theme": "atri", "message_count": 20, "analysis": {}})
        client = AsyncMock()
        client.task.return_value = {"task_id": "task-a", "status": "running", "retry_after_ms": 0}
        clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 301]))
        with unittest.mock.patch.object(module, "DrawpicClient", return_value=client), \
                unittest.mock.patch.object(module, "time", clock):
            result = await self.plugin._comic_resume_work(
                {}, "stream-a", "123", DAY, self.plugin._comic_book.get("comic-4k-aaaaaaaaaaaa"))

        self.assertEqual(result, "failed")
        entry = self.plugin._comic_book.get("comic-4k-aaaaaaaaaaaa")
        self.assertEqual(entry["status"], "running")
        self.assertFalse(entry["comic_transfer"])

    async def test_unload_drains_comic_task_without_manual_cancel(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def work(job):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        self.plugin._jobs.submit("comic", "123", DAY, work, source="auto")
        await started.wait()
        await self.plugin.on_unload()

        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.plugin._jobs.active_count(), 0)
        self.assertNotIn("comic_cancel_requested", self.plugin._jobs.snapshot()[0])

    async def test_successful_send_is_atomic_and_never_overwritten(self):
        self.record("123", "comic-4k-aaaaaaaaaaaa", task_id="task-a", status="completed")
        self.plugin._comic_book.claim_send("comic-4k-aaaaaaaaaaaa")
        self.plugin._comic_book.finish_send("comic-4k-aaaaaaaaaaaa")
        self.plugin._comic_book.update("comic-4k-aaaaaaaaaaaa", status="running", error="stale")

        entry = self.plugin._comic_book.get("comic-4k-aaaaaaaaaaaa")
        self.assertEqual((entry["status"], entry["sent"], entry["error"]), ("completed", True, ""))


if __name__ == "__main__":
    unittest.main()
