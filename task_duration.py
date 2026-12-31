"""asyncProxyServer 专属任务时长视图：在共享 TaskStore 上附加 audio_duration_sec。

共享内核 `task_store.py` 的对外字段结构不含业务时长。本模块只在服务装配层
扩展查询映射：成功任务若记录了质检期实测时长，就附带 `audio_duration_sec`；
未记录时保持共享内核原有字段结构不变。时长元数据随终态记录淘汰一起清理。
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass

import task_store

TerminalStatusCallback = Callable[[str], None]
"""终态写入成功后的回调：参数是 `success` 或 `failed`。"""

@dataclass(frozen=True)
class AudioDurationTaskRecord(task_store.TaskRecord):
    """带实测时长的任务记录；仅成功任务在时长已知时使用。"""

    audio_duration_sec: float | None = None

    def as_mapping(self) -> dict:
        mapping = super().as_mapping()
        if self.audio_duration_sec is not None:
            mapping["audio_duration_sec"] = self.audio_duration_sec
        return mapping


class AudioDurationTaskStore(task_store.TaskStore):
    """共享 TaskStore 的服务侧扩展：记录并按成功任务回传实测时长。"""

    def __init__(
        self,
        *args,
        on_terminal: TerminalStatusCallback | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._on_terminal = on_terminal
        self._audio_duration_lock = threading.Lock()
        self._audio_durations: dict[str, float] = {}

    def finish(self, task_id: str, result: str, generation: int | None = None) -> bool:
        applied = super().finish(task_id, result, generation=generation)
        if applied:
            self._notify_terminal(task_store.SUCCESS)
        return applied

    def fail(
        self,
        task_id: str,
        error: str,
        error_code: str | None = None,
        generation: int | None = None,
    ) -> bool:
        applied = super().fail(
            task_id,
            error,
            error_code=error_code,
            generation=generation,
        )
        if applied:
            self._notify_terminal(task_store.FAILED)
        return applied

    def _notify_terminal(self, status: str) -> None:
        callback = self._on_terminal
        if callback is None:
            return
        try:
            callback(status)
        except Exception:
            # 指标回调失败不得影响任务终态写入。
            pass

    def submit(self, task_id: str, payload: object) -> int:
        generation = super().submit(task_id, payload)
        with self._audio_duration_lock:
            self._audio_durations.pop(task_id, None)
        return generation

    def clear(self) -> None:
        super().clear()
        with self._audio_duration_lock:
            self._audio_durations.clear()

    def _drop_locked(self, task_id: str) -> None:
        with self._audio_duration_lock:
            self._audio_durations.pop(task_id, None)
        super()._drop_locked(task_id)

    def record_audio_duration(self, task_id: str, duration_sec: float) -> None:
        value = float(duration_sec)
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"audio_duration_sec must be a finite non-negative number: {duration_sec!r}")
        with self._audio_duration_lock:
            self._audio_durations[task_id] = value

    def clear_audio_duration(self, task_id: str) -> None:
        with self._audio_duration_lock:
            self._audio_durations.pop(task_id, None)

    def query(self, task_id: str) -> task_store.TaskRecord:
        return self._with_audio_duration(super().query(task_id))

    def query_many(self, task_ids: list[str]) -> list[task_store.TaskRecord]:
        records = super().query_many(task_ids)
        return [self._with_audio_duration(record) for record in records]

    def _with_audio_duration(self, record: task_store.TaskRecord) -> task_store.TaskRecord:
        if record.status != task_store.SUCCESS:
            return record
        with self._audio_duration_lock:
            duration = self._audio_durations.get(record.task_id)
        if duration is None:
            return record
        return AudioDurationTaskRecord(
            task_id=record.task_id,
            status=record.status,
            result=record.result,
            error=record.error,
            error_code=record.error_code,
            generation=record.generation,
            audio_duration_sec=duration,
        )


__all__ = [
    "AudioDurationTaskRecord",
    "AudioDurationTaskStore",
    "TerminalStatusCallback",
]
