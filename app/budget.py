"""全局像素额度（缩图内存闸门）与缩图调度器。

背景：扫描页尺寸差异很大，两个工位同时完整解码两张大图会挤占内存。
因此在工位池之前再加一道**全局像素额度**闸门：

- 每页按“原图宽 × 高”的像素数申请额度，确认有余量才允许进入工位池解码；
- 缩图任务正常结束或解码失败，都必须归还额度；
- 额度上限可在校样页在线调整：已经占用工位开工的页不受影响、照常做完，
  尚未开工的页按新上限处理（降低上限后，额度被占用期间新页继续等待，
  等陆续归还到满足新上限时再放行）；
- 单页自身像素数就超过上限时，该页立即失败并报出册名/页名/原因，
  所属批次不出样张，其它批次照常运行；
- 等待额度的页停留在调度器自己的队列里，**不占用工位**，
  解包与样张合成等任务照常派到工位池。

编排线程把缩图页交给 :class:`RenderScheduler` 后拿到 Future 即可继续，
调度线程本身也不占用工位。
"""

from __future__ import annotations

import queue
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable

from PIL import Image

# 默认上限：1600 万像素（约 4000×4000 单页量级，两工位合计的保守闸门）。
DEFAULT_PIXEL_LIMIT = 16_000_000
# 接口允许设置的上限范围，防止误填天文数字或 0/负数。
MIN_PIXEL_LIMIT = 1
MAX_PIXEL_LIMIT = 1_000_000_000


class BudgetExceeded(Exception):
    """单页像素数超过当前额度上限。"""

    def __init__(self, pixels: int, limit: int) -> None:
        super().__init__(
            f"单页像素 {pixels}（宽×高）超过当前缩图像素上限 {limit}，"
            f"请在线调高上限后重新提交该批次"
        )
        self.pixels = pixels
        self.limit = limit


class PixelBudget:
    """线程安全的全局像素额度，支持在线调整上限。"""

    def __init__(self, limit: int = DEFAULT_PIXEL_LIMIT) -> None:
        if limit < MIN_PIXEL_LIMIT:
            raise ValueError("像素上限必须为正整数")
        self._limit = int(limit)
        self._used = 0
        # 同时记录“占用额度的页数”，便于校样页展示两个工位合计占用情况。
        self._held_pages = 0
        self._cond = threading.Condition()

    def acquire(self, pixels: int, timeout: float | None = None) -> bool:
        """申请 ``pixels`` 个像素的额度，不足则阻塞等待。

        返回 ``True`` 表示申请成功；``timeout`` 超时仍不足返回 ``False``。
        调用方拿到 ``True`` 后，无论后续工作成功或失败都必须 :meth:`release`。
        """
        if pixels < 0:
            raise ValueError("pixels 不能为负数")
        with self._cond:
            if not self._cond.wait_for(
                lambda: self._used + pixels <= self._limit, timeout=timeout
            ):
                return False
            self._used += pixels
            self._held_pages += 1
            return True

    def release(self, pixels: int) -> None:
        """归还额度（缩图成功或失败都要调用），并唤醒等待中的页。"""
        with self._cond:
            self._used -= pixels
            if self._held_pages > 0:
                self._held_pages -= 1
            if self._used < 0:
                # 记账错误属于程序缺陷，宁可暴露也不悄悄吞掉。
                raise RuntimeError(f"像素额度归还后为负：{self._used}")
            self._cond.notify_all()

    def set_limit(self, limit: int) -> dict[str, int]:
        """在线调整上限。

        已占用额度（已开工的页）不回收、不打断；调小后 ``used`` 可能暂时
        高于新上限，此时新申请继续等待，随着任务归还额度自然回到上限内。
        """
        limit = int(limit)
        if limit < MIN_PIXEL_LIMIT or limit > MAX_PIXEL_LIMIT:
            raise ValueError(
                f"像素上限需在 {MIN_PIXEL_LIMIT} ~ {MAX_PIXEL_LIMIT} 之间"
            )
        with self._cond:
            old = self._limit
            self._limit = limit
            # 调大时唤醒等待者；调小时唤醒也无害（谓词不满足会继续等）。
            self._cond.notify_all()
        return {"old": old, "new": limit}

    @property
    def limit(self) -> int:
        with self._cond:
            return self._limit

    @property
    def used(self) -> int:
        with self._cond:
            return self._used

    @property
    def held_pages(self) -> int:
        with self._cond:
            return self._held_pages

    def snapshot(self) -> dict[str, int]:
        with self._cond:
            return {
                "limit": self._limit,
                "used": self._used,
                "available": max(0, self._limit - self._used),
                "held_pages": self._held_pages,
            }


def peek_png_pixels(src_path: str | Path) -> int:
    """只读 PNG 头部拿到宽×高，不做完整解码（几乎不占内存）。

    文件损坏到连头部都读不出来时抛异常，由调度层按解码失败处理。
    """
    with Image.open(src_path) as im:
        width, height = im.size
    return int(width) * int(height)


# 调度器关闭哨兵。
_SHUTDOWN = object()


class RenderScheduler:
    """缩图闸门：按全局像素额度把缩图任务放行到工位池。

    内部只有一个调度线程，顺序处理等待页，因此额度记账天然无竞争；
    等待额度的页只停留在本调度器的队列里，不会被工位池取走，故不占工位。
    """

    def __init__(
        self,
        budget: PixelBudget,
        pool: Any,
        render_fn: Callable[..., dict[str, Any]] | None = None,
        peek_fn: Callable[[str], int] = peek_png_pixels,
    ) -> None:
        self.budget = budget
        self.pool = pool
        # 允许测试注入替身；默认导入放在构造处避免模块导入期循环依赖。
        if render_fn is None:
            from .jobs import render_page_task

            render_fn = render_page_task
        self._render_fn = render_fn
        self._peek_fn = peek_fn

        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._lock = threading.Lock()
        self._pending = 0  # 已提交但尚未投入工位池的页数（含等额度的页）
        self._in_flight = 0  # 已占额度、正在工位上解码的页数
        self._closed = False
        self._thread = threading.Thread(
            target=self._loop, name="render-scheduler", daemon=True
        )
        self._thread.start()

    def submit(
        self,
        src_path: str,
        thumb_path: str,
        volume_name: str,
        page_name: str,
    ) -> Future:
        """提交一页缩图请求，立即返回 Future；额度由调度线程负责申请。"""
        if self._closed:
            raise RuntimeError("缩图调度器已关闭")
        future: Future = Future()
        with self._lock:
            self._pending += 1
        self._queue.put(
            {
                "src": src_path,
                "thumb": thumb_path,
                "volume": volume_name,
                "page": page_name,
                "future": future,
            }
        )
        return future

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _SHUTDOWN:
                    return
                self._process(item)
            finally:
                self._queue.task_done()

    def _process(self, item: dict[str, Any]) -> None:
        future: Future = item["future"]
        if future.cancelled():
            with self._lock:
                self._pending -= 1
            return

        # 1) 只读头部拿原图宽×高，不占解码内存，也不占工位。
        try:
            pixels = self._peek_fn(item["src"])
        except Exception as exc:  # noqa: BLE001 - 头部都读不了，按解码失败记账
            with self._lock:
                self._pending -= 1
            if not future.done():
                future.set_result(
                    {
                        "ok": False,
                        "volume": item["volume"],
                        "page": item["page"],
                        "thumb": None,
                        "error": f"{type(exc).__name__}: {exc}"[:300],
                    }
                )
            return

        # 2) 单页本身就超过上限：立即失败，不申请额度、不进工位。
        if pixels > self.budget.limit:
            with self._lock:
                self._pending -= 1
            if not future.done():
                future.set_result(
                    {
                        "ok": False,
                        "volume": item["volume"],
                        "page": item["page"],
                        "thumb": None,
                        "error": str(BudgetExceeded(pixels, self.budget.limit)),
                    }
                )
            return

        # 3) 阻塞等待全局额度。等待期间本线程挂起，工位池可继续跑其它任务。
        self.budget.acquire(pixels)
        with self._lock:
            self._pending -= 1
            self._in_flight += 1

        # 4) 额度到手，真正把解码缩图派到工位池；结束/失败都归还额度。
        try:
            pool_future = self.pool.submit(
                self._render_fn,
                item["src"],
                item["thumb"],
                item["volume"],
                item["page"],
            )
        except BaseException as exc:  # noqa: BLE001 - 连投递都失败也要归还
            self._release(pixels)
            if not future.done():
                future.set_exception(exc)
            return

        pool_future.add_done_callback(
            lambda _pf, p=pixels, f=future: self._on_pool_done(p, f, _pf)
        )

    def _on_pool_done(self, pixels: int, owner_future: Future,
                      pool_future: Future) -> None:
        self._release(pixels)
        if owner_future.done():
            return
        try:
            owner_future.set_result(pool_future.result())
        except BaseException as exc:  # noqa: BLE001 - 交回编排线程统一处理
            owner_future.set_exception(exc)

    def _release(self, pixels: int) -> None:
        try:
            self.budget.release(pixels)
        finally:
            with self._lock:
                if self._in_flight > 0:
                    self._in_flight -= 1

    def pending_count(self) -> int:
        """等额度/排队中、尚未占用工位的页数。"""
        with self._lock:
            return self._pending

    def in_flight_count(self) -> int:
        """已拿到额度、正在工位上解码的页数。"""
        with self._lock:
            return self._in_flight

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {"pending": self._pending, "in_flight": self._in_flight}

    def shutdown(self, wait: bool = True) -> None:
        """停止调度（工位池由调用方另行关闭）。"""
        self._closed = True
        self._queue.put(_SHUTDOWN)
        if wait:
            self._thread.join(timeout=10)
