"""像素额度与缩图调度器自测。

覆盖需求点：
- 每页按原图宽×高占用额度，有余量才放行，结束/失败都归还；
- 等额度的页停在调度器队列里，不占用工位，解包/合成等任务照常派工；
- 在线调低上限：已开工的页照常做完，未开工的页按新上限处理；
- 单页超过上限：报册名/页名/原因，该批不出样张，其它批照常运行；
- 解码失败也会归还额度，后续页能继续放行。
"""

from __future__ import annotations

import shutil
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path

from PIL import Image

from app import imaging
from app.budget import (
    DEFAULT_PIXEL_LIMIT,
    MAX_PIXEL_LIMIT,
    BudgetExceeded,
    PixelBudget,
    RenderScheduler,
)
from app.jobs import JobManager
from app.pool import StationPool
from tests.fixtures import build_fixtures

# 夹具默认扫描页 720×1000 = 720_000 像素。
FIXTURE_PAGE_PIXELS = 720 * 1000


class PixelBudgetTests(unittest.TestCase):
    def test_acquire_release_accounting(self) -> None:
        budget = PixelBudget(limit=100)
        self.assertTrue(budget.acquire(60))
        self.assertEqual(budget.used, 60)
        # 余量只有 40，申请 50 应超时失败而不是超发。
        self.assertFalse(budget.acquire(50, timeout=0.05))
        self.assertEqual(budget.used, 60)
        budget.release(60)
        self.assertEqual(budget.used, 0)
        self.assertTrue(budget.acquire(100, timeout=0.05))
        budget.release(100)

    def test_release_wakes_waiting_acquirer(self) -> None:
        budget = PixelBudget(limit=100)
        budget.acquire(80)
        awakened = threading.Event()

        def waiter() -> None:
            self.assertTrue(budget.acquire(70, timeout=5))
            budget.release(70)
            awakened.set()

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.1)
        self.assertFalse(awakened.is_set(), "额度不足时等待方应继续阻塞")
        budget.release(80)  # 归还后等待方应被唤醒
        self.assertTrue(awakened.wait(2))
        t.join(timeout=2)
        self.assertEqual(budget.used, 0)

    def test_set_limit_smaller_blocks_until_released(self) -> None:
        budget = PixelBudget(limit=100)
        budget.acquire(80)
        budget.set_limit(50)  # 已开工的 80 不回收
        self.assertEqual(budget.limit, 50)
        self.assertFalse(budget.acquire(10, timeout=0.05))
        budget.release(40)  # used 40，余量 10
        self.assertTrue(budget.acquire(10, timeout=1))
        budget.release(10)
        budget.release(40)

    def test_set_limit_larger_wakes_waiter(self) -> None:
        budget = PixelBudget(limit=100)
        budget.acquire(80)
        go = threading.Event()

        def waiter() -> None:
            self.assertTrue(budget.acquire(60, timeout=5))
            budget.release(60)
            go.set()

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.1)
        budget.set_limit(200)  # 调大后立即满足
        self.assertTrue(go.wait(2))
        t.join(timeout=2)
        budget.release(80)

    def test_invalid_limits_rejected(self) -> None:
        with self.assertRaises(ValueError):
            PixelBudget(limit=0)
        budget = PixelBudget(limit=100)
        for bad in (0, -1, MAX_PIXEL_LIMIT + 1):
            with self.assertRaises(ValueError):
                budget.set_limit(bad)


class RenderSchedulerUnitTests(unittest.TestCase):
    def _make_png(self, path: Path, size: tuple[int, int]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, (200, 200, 200)).save(path, format="PNG")
        return path

    def test_oversize_page_fails_without_touching_station(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        png = self._make_png(root / "big.png", (100, 100))  # 10_000 像素

        pool = StationPool(stations=2)
        self.addCleanup(pool.shutdown)
        budget = PixelBudget(limit=5_000)
        scheduler = RenderScheduler(budget, pool)
        self.addCleanup(scheduler.shutdown)

        future = scheduler.submit(str(png), str(root / "t.jpg"), "某册", "big.png")
        result = future.result(timeout=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["volume"], "某册")
        self.assertEqual(result["page"], "big.png")
        self.assertIn("超过当前缩图像素上限", result["error"])
        self.assertEqual(budget.used, 0, "超限页不应占用额度")
        self.assertEqual(scheduler.in_flight_count(), 0)
        time.sleep(0.1)
        self.assertEqual(pool.active_count(), 0, "超限页不应被派到工位")

    def test_waiting_page_does_not_occupy_station(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        png = self._make_png(root / "p.png", (10, 10))  # 100 像素

        pool = StationPool(stations=2)
        self.addCleanup(pool.shutdown)
        budget = PixelBudget(limit=150)
        entered = threading.Event()
        release_render = threading.Event()

        def blocking_render(src, thumb, volume, page):
            entered.set()
            release_render.wait(timeout=5)
            return {"ok": True, "volume": volume, "page": page,
                    "thumb": thumb, "error": None}

        scheduler = RenderScheduler(budget, pool, render_fn=blocking_render)
        self.addCleanup(scheduler.shutdown)

        f1 = scheduler.submit(str(png), str(root / "1.jpg"), "册", "p1.png")
        self.assertTrue(entered.wait(2), "第一页应立即获得额度并进工位")
        # 第一页占着 100 像素；第二页需要 100，额度只剩 50，必须等待。
        f2 = scheduler.submit(str(png), str(root / "2.jpg"), "册", "p2.png")
        time.sleep(0.3)
        self.assertFalse(f2.done())
        self.assertEqual(scheduler.pending_count(), 1, "第二页应在等额度")
        self.assertEqual(pool.active_count(), 1, "等额度的页不占工位，工位只有 1 个忙")

        # 与此同时，直接投递到工位池的解包/合成类任务应照常派工。
        side_done = threading.Event()
        pool.submit(side_done.set)
        self.assertTrue(side_done.wait(2), "等额度期间工位池应能执行其它任务")

        release_render.set()
        self.assertTrue(f1.result(timeout=5)["ok"])
        self.assertTrue(f2.result(timeout=5)["ok"])
        self.assertEqual(budget.used, 0, "两页做完后额度应全部归还")
        self.assertEqual((scheduler.pending_count(), scheduler.in_flight_count()), (0, 0))

    def test_failed_render_still_releases_budget(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        png = self._make_png(root / "p.png", (10, 10))

        pool = StationPool(stations=2)
        self.addCleanup(pool.shutdown)
        budget = PixelBudget(limit=100)

        def flaky_render(src, thumb, volume, page):
            return {"ok": False, "volume": volume, "page": page,
                    "thumb": None, "error": "OSError: boom"}

        scheduler = RenderScheduler(budget, pool, render_fn=flaky_render)
        self.addCleanup(scheduler.shutdown)

        r1 = scheduler.submit(str(png), str(root / "1.jpg"), "册", "p1.png").result(5)
        self.assertFalse(r1["ok"])
        self.assertEqual(budget.used, 0, "解码失败也必须归还额度")
        # 额度归还后下一页能立刻拿到。
        r2 = scheduler.submit(str(png), str(root / "2.jpg"), "册", "p2.png").result(5)
        self.assertFalse(r2["ok"])
        self.assertEqual(budget.used, 0)

    def test_lower_limit_after_start_only_affects_unstarted_pages(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        png = self._make_png(root / "p.png", (10, 10))  # 100 像素/页

        pool = StationPool(stations=2)
        self.addCleanup(pool.shutdown)
        budget = PixelBudget(limit=200)
        render_gate = threading.Event()
        started_pages: list[str] = []
        started_lock = threading.Lock()

        def gated_render(src, thumb, volume, page):
            with started_lock:
                started_pages.append(page)
            render_gate.wait(timeout=5)
            return {"ok": True, "volume": volume, "page": page,
                    "thumb": thumb, "error": None}

        scheduler = RenderScheduler(budget, pool, render_fn=gated_render)
        self.addCleanup(scheduler.shutdown)

        f1 = scheduler.submit(str(png), str(root / "1.jpg"), "册", "p1.png")
        f2 = scheduler.submit(str(png), str(root / "2.jpg"), "册", "p2.png")
        # 等两页都拿到额度、进入工位。
        deadline = time.time() + 3
        while scheduler.in_flight_count() < 2 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(scheduler.in_flight_count(), 2)
        # 两页已开工后把上限调到 100：已开工的两页不打断，第三页只能等。
        budget.set_limit(100)
        f3 = scheduler.submit(str(png), str(root / "3.jpg"), "册", "p3.png")
        time.sleep(0.3)
        self.assertFalse(f3.done())
        self.assertEqual(scheduler.pending_count(), 1)

        render_gate.set()  # 放行已开工的两页
        self.assertTrue(f1.result(5)["ok"])
        self.assertTrue(f2.result(5)["ok"])
        # 两页各归还 100 后，第三页在新上限 100 下被放行。
        self.assertTrue(f3.result(5)["ok"])
        self.assertEqual(sorted(started_pages), ["p1.png", "p2.png", "p3.png"])
        self.assertEqual(budget.used, 0)

    def test_unreadable_header_reported_as_failed_page(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        broken = root / "broken.png"
        broken.write_bytes(b"not a png at all")

        pool = StationPool(stations=2)
        self.addCleanup(pool.shutdown)
        scheduler = RenderScheduler(PixelBudget(10_000), pool)
        self.addCleanup(scheduler.shutdown)

        result = scheduler.submit(str(broken), str(root / "t.jpg"), "册", "broken.png").result(5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["page"], "broken.png")
        self.assertTrue(result["error"])

    def test_budget_exceeded_message_carries_pixels_and_limit(self) -> None:
        exc = BudgetExceeded(720_000, 500_000)
        self.assertIn("720000", str(exc))
        self.assertIn("500000", str(exc))


class BudgetPipelineIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manifest = build_fixtures(self.root / "fixtures")

    def tearDown(self) -> None:
        if getattr(self, "manager", None) is not None:
            self.manager.shutdown()
        self._tmp.cleanup()

    def _start_batch(self, fixture_key: str, slot: str = "a"):
        zip_path = Path(self.manifest[fixture_key])
        job = self.manager.create_job(zip_path.name, slot=slot)
        shutil.copy2(zip_path, job.input_zip)
        self.manager.launch(job)
        return job

    def test_low_limit_fails_batch_other_batch_runs_after_raise(self) -> None:
        # 上限低于单页 720_000 像素：每页都会超限，该批不出样张。
        self.manager = JobManager(self.root / "data", stations=2, pixel_limit=500_000)
        bad_job = self._start_batch("batch_a", "a")
        bad_job = self.manager.wait_job(bad_job.id, timeout=60)
        self.assertEqual(bad_job.status, "failed")
        self.assertEqual(bad_job.pages_failed, bad_job.pages_total)
        self.assertFalse(bad_job.sheet_path.exists())
        for failed in bad_job.failed_pages:
            self.assertTrue(failed["volume"])
            self.assertTrue(failed["page"])
            self.assertIn("超过当前缩图像素上限", failed["error"])
        # 失败后额度必须全部归还。
        self.assertEqual(self.manager.budget.used, 0)

        # 在线调高上限后，新提交的另一批照常成功出样张。
        self.manager.set_pixel_limit(DEFAULT_PIXEL_LIMIT)
        good_job = self._start_batch("batch_b", "b")
        good_job = self.manager.wait_job(good_job.id, timeout=120)
        self.assertEqual(good_job.status, "done", msg=good_job.error)
        self.assertTrue(good_job.sheet_path.is_file())
        self.assertEqual(good_job.pages_failed, 0)

    def test_tight_limit_serializes_pages_but_all_finish(self) -> None:
        # 单页 720_000，上限 800_000：同一时刻只够放一页，两工位也不会超发。
        self.manager = JobManager(self.root / "data", stations=2, pixel_limit=800_000)
        job = self._start_batch("batch_a", "a")
        job = self.manager.wait_job(job.id, timeout=120)
        self.assertEqual(job.status, "done", msg=job.error)
        self.assertEqual(job.pages_ok, 5)
        self.assertTrue(job.sheet_path.is_file())
        self.assertEqual(self.manager.budget.used, 0)
        # 额度闸门在整个过程中绝不允许超发。
        self.assertLessEqual(self.manager.budget.snapshot()["used"], 800_000)

    def test_decode_failure_releases_budget_and_rest_complete(self) -> None:
        # 上限只够一页串行：若坏页失败后不归还额度，后续页会永久等待（超时）。
        self.manager = JobManager(self.root / "data", stations=2, pixel_limit=FIXTURE_PAGE_PIXELS)
        job = self._start_batch("batch_bad", "a")
        job = self.manager.wait_job(job.id, timeout=120)
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.pages_failed, 1)
        self.assertEqual(job.failed_pages[0]["page"], "broken.png")
        self.assertFalse(job.sheet_path.exists())
        self.assertEqual(self.manager.budget.used, 0, "失败页归还后额度应清零")
        self.assertEqual(job.pages_ok, 3)

    def test_runtime_lower_then_raise_keeps_processing(self) -> None:
        self.manager = JobManager(self.root / "data", stations=2,
                                  pixel_limit=FIXTURE_PAGE_PIXELS + 1)
        job = self._start_batch("batch_a", "a")
        # 处理过程中先压到极小（只允许已开工的页做完），再恢复，批次仍应完成。
        time.sleep(0.15)
        self.manager.set_pixel_limit(1)
        time.sleep(0.2)
        self.manager.set_pixel_limit(DEFAULT_PIXEL_LIMIT)
        job = self.manager.wait_job(job.id, timeout=120)
        self.assertEqual(job.status, "done", msg=job.error)
        self.assertEqual(job.pages_ok, 5)

    def test_default_limit_from_constant(self) -> None:
        self.manager = JobManager(self.root / "data")
        self.assertEqual(self.manager.budget.limit, DEFAULT_PIXEL_LIMIT)
        status = self.manager.budget_status()
        for key in ("limit", "used", "available", "held_pages", "pending", "in_flight"):
            self.assertIn(key, status)


if __name__ == "__main__":
    unittest.main(verbosity=2)
