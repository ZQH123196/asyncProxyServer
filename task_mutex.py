"""同一 task_id 的执行互斥与接力重跑。

把「占槽 → 接力 → 轮数封顶 → 异常释放」的完整不变量收进一个深模块：
调用方只提供一个同步执行体 `work_fn(task_id, raw_body)`，模块内部私有化
运行集合、待重跑字典与互斥锁，不再把裸全局集合散在装配代码里。

约定：
- 同一 task_id 同时只允许一个执行体。已在跑时，后到请求体记为待重跑，
  本次调用返回 None；调用方（`Executor`）据此跳过终态写入并回退自己的
  running 标记，避免覆盖正在运行或排队的任务。
- 一轮正常结束后，若存在待重跑载荷则保留占位并由同一执行体接着跑；
  达到 `max_rerun_rounds` 上限则释放占位并返回本轮结果。
- 执行体抛异常时无条件释放占位并清掉待重跑意图，之后同一 task_id 仍可
  正常重新提交。
"""

from __future__ import annotations

import threading
from collections.abc import Callable

MAX_RERUN_ROUNDS = 3
"""同一 task_id 因重复提交而接着跑的轮数上限：防调用方疯狂重试占住线程。"""

EventCallback = Callable[..., None]
WorkFunction = Callable[[str, bytes], str | None]
RerunStartCallback = Callable[[str], object]
"""接力重跑轮开始前的回调，用于把任务状态从 pending 置回 running。"""


class TaskMutexRunner:
    """为同一 task_id 串行化执行并接力处理运行期重复提交。"""

    def __init__(
        self,
        work_fn: WorkFunction,
        *,
        max_rerun_rounds: int = MAX_RERUN_ROUNDS,
        on_event: EventCallback | None = None,
        on_rerun_start: RerunStartCallback | None = None,
    ) -> None:
        if max_rerun_rounds < 1:
            raise ValueError("max_rerun_rounds must be at least 1")
        self._work_fn = work_fn
        self._max_rerun_rounds = max_rerun_rounds
        self._on_event = on_event or (lambda event, **payload: None)
        self._on_rerun_start = on_rerun_start or (lambda task_id: None)
        self._running: set[str] = set()
        self._pending_rerun: dict[str, bytes] = {}
        self._lock = threading.Lock()

    def run_blocking(self, task_id: str, raw_body: bytes) -> str | None:
        """同步执行任务体，处理同 task_id 的互斥、接力与封顶。

        返回产物路径等执行结果；本次请求因同一 task_id 已在执行而被记为
        待重跑时返回 None。
        """
        if not self._begin(task_id, raw_body):
            # 已在跑：请求体已记为待重跑，先到者结束后会接着跑这一份。
            self._on_event(
                "task_queued_after_running",
                task_id=task_id,
                reason="same task_id is running, queued to rerun after it finishes",
            )
            return None

        rounds = 0
        current_body = raw_body
        while True:
            rounds += 1
            try:
                if rounds > 1:
                    # 重复提交已把任务重置回 pending 并在接力轮前回退 running：
                    # 接力轮开头补回 running（首轮由执行器置好，不重复写）。
                    self._on_rerun_start(task_id)
                result = self._work_fn(task_id, current_body)
            except BaseException:
                self._release(task_id)
                raise

            rerun = self._finish_round(task_id)
            if rerun is None:
                return result
            if rounds >= self._max_rerun_rounds:
                self._release(task_id)
                self._on_event(
                    "task_rerun_capped",
                    task_id=task_id,
                    rounds=rounds,
                    reason="repeated submissions exceeded MAX_RERUN_ROUNDS",
                )
                return result
            self._on_event(
                "task_rerun",
                task_id=task_id,
                reason="submitted again while running",
            )
            current_body = rerun

    def is_running(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._running

    def has_pending_rerun(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._pending_rerun

    def _begin(self, task_id: str, raw_body: bytes) -> bool:
        """占住 task_id。返回 True 表示由本次执行，False 表示已排队待重跑。"""
        with self._lock:
            if task_id in self._running:
                self._pending_rerun[task_id] = raw_body
                return False
            self._running.add(task_id)
            return True

    def _finish_round(self, task_id: str) -> bytes | None:
        """一轮正常跑完：原子地「取走待重跑 + 决定是否续占位」。

        有重跑则保留占位（同一个执行体接着跑下一轮，中间不放行其他人）；
        没有则释放。取走与释放必须在同一把锁内，否则会出现「已释放、
        新提交还没进来」的空档。
        """
        with self._lock:
            rerun = self._pending_rerun.pop(task_id, None)
            if rerun is None:
                self._running.discard(task_id)
            return rerun

    def _release(self, task_id: str) -> None:
        """无条件释放占位并清掉待重跑意图。异常退出路径必须走它。"""
        with self._lock:
            self._pending_rerun.pop(task_id, None)
            self._running.discard(task_id)


__all__ = ["MAX_RERUN_ROUNDS", "TaskMutexRunner"]
