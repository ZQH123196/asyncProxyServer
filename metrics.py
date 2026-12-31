"""进程内轻量指标收集与 Prometheus 文本格式化。

只依赖标准库。指标计数随任务主流程更新；`/metrics` 读取时再采集任务表与
产物目录的当前值。采集异常不影响任务主流程，读取失败时省略对应指标。
"""

from __future__ import annotations

import math
import os
import sys
import threading
import time
from collections.abc import Callable

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
TASK_STATUSES = ("success", "failed")
QUALITY_CHECK_FAILURE_EVENTS = frozenset({"quality_check_failed", "quality_check_error"})

_PROCESS_START_MONOTONIC = time.monotonic()


def _default_resident_memory_bytes() -> float:
    """读取当前进程 RSS 字节数；优先 /proc，缺失时退回 resource。"""
    try:
        with open("/proc/self/status", "r", encoding="ascii", errors="ignore") as stream:
            for line in stream:
                if line.startswith("VmRSS:"):
                    fields = line.split()
                    if len(fields) >= 2:
                        return float(fields[1]) * 1024.0
    except (OSError, ValueError):
        pass
    try:
        with open("/proc/self/statm", "r", encoding="ascii", errors="ignore") as stream:
            fields = stream.read().split()
        if len(fields) >= 2:
            return float(fields[1]) * float(os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError, AttributeError):
        pass
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if usage > 0:
            scale = 1.0 if sys.platform == "darwin" else 1024.0
            return float(usage) * scale
    except (ImportError, OSError, ValueError):
        pass
    return 0.0


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_number(value: float) -> str:
    if not math.isfinite(value):
        return "0"
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _append_metric(
    lines: list[str],
    name: str,
    help_text: str,
    metric_type: str,
    samples: list[str],
) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {metric_type}")
    lines.extend(samples)


class ProxyMetrics:
    """进程内计数器与只读指标格式化。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        start_time: float | None = None,
        rss_reader: Callable[[], float] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._start_time = (
            _PROCESS_START_MONOTONIC if start_time is None else float(start_time)
        )
        self._rss_reader = rss_reader or _default_resident_memory_bytes
        self._request_counts: dict[tuple[str, str], int] = {}
        self._task_totals: dict[str, int] = {status: 0 for status in TASK_STATUSES}
        self._quality_check_failed_total = 0

    def record_request(self, op: str, status: str) -> None:
        with self._lock:
            key = (op, status)
            self._request_counts[key] = self._request_counts.get(key, 0) + 1

    def record_task_terminal(self, status: str) -> None:
        if status not in self._task_totals:
            return
        with self._lock:
            self._task_totals[status] += 1

    def record_event(self, event: str, **payload) -> None:
        if event not in QUALITY_CHECK_FAILURE_EVENTS:
            return
        with self._lock:
            self._quality_check_failed_total += 1

    def render(self, *, tasks=None, artifact_store=None) -> str:
        with self._lock:
            request_counts = dict(self._request_counts)
            task_totals = dict(self._task_totals)
            quality_check_failed_total = self._quality_check_failed_total

        lines: list[str] = []

        rss_bytes = self._safe_rss_bytes()
        if rss_bytes is not None:
            _append_metric(
                lines,
                "process_resident_memory_bytes",
                "Resident memory size of the process in bytes.",
                "gauge",
                [f"process_resident_memory_bytes {_format_number(rss_bytes)}"],
            )

        uptime_seconds = self._safe_uptime_seconds()
        if uptime_seconds is not None:
            _append_metric(
                lines,
                "process_uptime_seconds",
                "Process uptime in seconds.",
                "gauge",
                [f"process_uptime_seconds {_format_number(uptime_seconds)}"],
            )

        request_samples = [
            (
                f'service_requests_total{{op="{_escape_label_value(op)}",'
                f'status="{_escape_label_value(status)}"}} '
                f"{_format_number(float(count))}"
            )
            for (op, status), count in sorted(request_counts.items())
        ]
        _append_metric(
            lines,
            "service_requests_total",
            "Total service requests by operation and status.",
            "counter",
            request_samples,
        )

        inflight = self._safe_inflight(tasks)
        if inflight is not None:
            _append_metric(
                lines,
                "async_proxy_tasks_inflight",
                "Current number of pending or running tasks.",
                "gauge",
                [f"async_proxy_tasks_inflight {_format_number(float(inflight))}"],
            )

        task_statuses = sorted(set(TASK_STATUSES) | set(task_totals))
        task_samples = [
            (
                f'async_proxy_tasks_total{{status="{_escape_label_value(status)}"}} '
                f"{_format_number(float(task_totals.get(status, 0)))}"
            )
            for status in task_statuses
        ]
        _append_metric(
            lines,
            "async_proxy_tasks_total",
            "Total finished tasks by terminal status.",
            "counter",
            task_samples,
        )

        _append_metric(
            lines,
            "async_proxy_quality_check_failed_total",
            "Total failed quality check attempts.",
            "counter",
            [
                "async_proxy_quality_check_failed_total "
                f"{_format_number(float(quality_check_failed_total))}"
            ],
        )

        artifact_disk_bytes = self._safe_artifact_disk_bytes(artifact_store)
        if artifact_disk_bytes is not None:
            _append_metric(
                lines,
                "async_proxy_artifact_disk_bytes",
                "Total bytes of artifact files in the artifact directory.",
                "gauge",
                [
                    "async_proxy_artifact_disk_bytes "
                    f"{_format_number(float(artifact_disk_bytes))}"
                ],
            )

        if not lines:
            return ""
        return "\n".join(lines) + "\n"

    def _safe_rss_bytes(self) -> float | None:
        try:
            value = float(self._rss_reader())
        except Exception:
            return None
        if not math.isfinite(value) or value < 0:
            return None
        return value

    def _safe_uptime_seconds(self) -> float | None:
        try:
            uptime = float(self._clock()) - self._start_time
        except Exception:
            return None
        if not math.isfinite(uptime) or uptime < 0:
            return None
        return uptime

    @staticmethod
    def _safe_inflight(tasks) -> int | None:
        if tasks is None:
            return None
        try:
            return len(tasks.active_task_ids())
        except Exception:
            return None

    @staticmethod
    def _safe_artifact_disk_bytes(artifact_store) -> int | None:
        if artifact_store is None:
            return None
        try:
            reader = getattr(artifact_store, "artifact_disk_bytes", None)
            if not callable(reader):
                return None
            value = int(reader())
        except Exception:
            return None
        if value < 0:
            return None
        return value


__all__ = [
    "PROMETHEUS_CONTENT_TYPE",
    "ProxyMetrics",
    "QUALITY_CHECK_FAILURE_EVENTS",
    "TASK_STATUSES",
]
