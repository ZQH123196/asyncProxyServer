"""产物存储与磁盘清理深模块。

集中管理产物目录下 `.wav` / `.opus` / `.txt` 文件的读写、删除与周期性清理。
成功任务在转出 `.opus` 并过质检后立即删掉中间 `.wav`，只保留 `.opus` 与 `.txt`。
显式拆分两套标识规则：

- `normalize_submit_task_id`：提交入口的宽容规范化（取最后一段、剥 `.wav`
  后缀与首尾空白），保持既有提交语义不变；
- `validate_strict_task_id` / `resolve_download_opus`：下载与删除入口的严格
  路径校验，显式拒绝路径分隔符、`.` / `..`、空白变化、非法后缀与目录逃逸，
  不再倒推宽容清洗函数的副作用。

清理循环的 `_last_disk_state` 是实例私有状态；任务活跃/失败判定复用
`TaskStore` 既有接口。清理判定本身保持既有语义不变。
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from retention import is_expired

AUDIO_EXTS = (".wav", ".opus", ".txt")
"""产物目录中受清理策略管辖的扩展名。"""

CLEANUP_INTERVAL_SECONDS = 60
"""清理巡检间隔（秒）。"""

EventCallback = Callable[..., None]
DiskUsageFunction = Callable[[str], tuple[int, int, int]]


class ArtifactDeleteError(OSError):
    """删除某个产物文件失败；带任务号与文件名供 HTTP 层映射 500。"""

    def __init__(self, task_id: str, file_name: str, message: str) -> None:
        super().__init__(message)
        self.task_id = task_id
        self.file_name = file_name


class ArtifactActiveError(ValueError):
    """显式删除命中 pending/running 活跃任务；HTTP 映射 409，WS 错误帧带原因。"""

    status_code = 409

    def __init__(self, task_id: str) -> None:
        super().__init__(f"409 Conflict: task {task_id} is active")
        self.task_id = task_id


@dataclass(frozen=True)
class _Artifact:
    """一个可清理的产物文件。"""

    path: str
    name: str
    task_id: str
    size: int
    mtime: float
    failed: bool


def normalize_submit_task_id(raw: str) -> str:
    """提交入口的宽容规范化：取最后一段、剥 `.wav` 后缀与首尾空白。

    客户端可上送与本地产出同名的标识用作任务键与落盘文件名前缀，方便端到端调试。
    这里仅做最小防御：截断路径穿越，剔 `.wav` 后缀（落盘时再统一拼回）。
    """
    if not raw:
        return ""
    value = raw.replace("\\", "/").split("/")[-1]
    value = re.sub(r"\.wav$", "", value, flags=re.IGNORECASE)
    return value.strip()


class ArtifactStore:
    """产物文件读写、路径安全校验与磁盘清理。"""

    def __init__(
        self,
        audio_dir: str,
        retention,
        task_store,
        *,
        on_event: EventCallback | None = None,
        disk_usage_fn: DiskUsageFunction | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._audio_dir = str(audio_dir)
        self._retention = retention
        self._tasks = task_store
        self._on_event = on_event or (lambda event, **payload: None)
        self._disk_usage = disk_usage_fn or shutil.disk_usage
        self._clock = clock or time.time
        self._cleanup_interval = CLEANUP_INTERVAL_SECONDS
        self._last_disk_state: str | None = None

    @property
    def audio_dir(self) -> Path:
        return Path(self._audio_dir)

    # ------------------------------------------------------------------
    # 路径与标识校验
    # ------------------------------------------------------------------
    @staticmethod
    def normalize_submit_task_id(raw: str) -> str:
        """提交入口的宽容规范化，等价于模块级 `normalize_submit_task_id`。"""
        return normalize_submit_task_id(raw)

    @staticmethod
    def validate_strict_task_id(task_id: str) -> str:
        """严格校验任务号：只接受宽容清洗后仍等于原值的标识。

        与宽容清洗显式分离：路径分隔符、`.` / `..`、`.wav` 后缀与首尾空白
        变化一律拒绝，不再依赖读者逆向推理清洗函数的副作用。
        """
        normalized = normalize_submit_task_id(task_id)
        if not normalized or normalized != task_id or normalized in (".", ".."):
            raise ValueError("invalid task_id")
        if "/" in task_id or "\\" in task_id:
            raise ValueError("invalid task_id")
        return task_id

    def resolve_download_opus(self, file_name: str) -> Path:
        """下载请求的文件名 → 盘上路径。仅允许 `AUDIO_DIR` 下的 `.opus` 文件。

        拒绝路径穿越、`.wav` 源素材与 `.txt` 请求文本：它们不是对外产物。
        """
        name = self.validate_strict_task_id(file_name)
        if not name.lower().endswith(".opus"):
            raise ValueError("only .opus artifacts are downloadable")
        return self._confine_to_audio_dir(name)

    def resolve_download_path(self, path: Path) -> Path:
        """WS 下载传入的路径 → 盘上路径。只认最后一段并复用同一套判据。"""
        return self.resolve_download_opus(Path(path).name)

    @property
    def last_disk_state(self) -> str | None:
        """最近一次清理巡检记录的磁盘状态（仅供观测，不参与判定）。"""
        return self._last_disk_state

    def artifact_disk_bytes(self) -> int:
        """统计产物目录下受管产物文件的总字节数（只读，失败返回 0）。"""
        total = 0
        try:
            with os.scandir(self._audio_dir) as entries:
                for entry in entries:
                    _stem, ext = os.path.splitext(entry.name)
                    if ext not in AUDIO_EXTS:
                        continue
                    try:
                        if entry.is_file():
                            total += entry.stat().st_size
                    except OSError:
                        continue
        except OSError:
            return 0
        return total

    def _confine_to_audio_dir(self, name: str) -> Path:
        """纵深校验：解析后的父目录必须就是 `AUDIO_DIR` 本身。"""
        audio_root = self.audio_dir
        candidate = audio_root / name
        try:
            resolved_root = audio_root.resolve(strict=False)
            resolved_candidate = candidate.resolve(strict=False)
        except OSError as exc:
            raise ValueError("invalid artifact path") from exc
        if resolved_candidate.parent != resolved_root:
            raise ValueError("invalid artifact path")
        if resolved_candidate.name != name:
            raise ValueError("invalid artifact path")
        return candidate

    # ------------------------------------------------------------------
    # 产物读写
    # ------------------------------------------------------------------
    def _task_artifact_path(self, task_id: str, extension: str) -> Path:
        """拼接 `AUDIO_DIR` 下的产物路径，并校验解析后的绝对路径仍在目录边界内。

        `task_id` 经过宽容清洗只是第一层防御；写盘前再按解析后的路径确认
        父目录就是 `AUDIO_DIR`，任何越界路径直接拒绝，绝不写穿目录。
        """
        audio_root = self.audio_dir
        try:
            resolved_root = audio_root.resolve(strict=False)
            resolved_candidate = (audio_root / f"{task_id}{extension}").resolve(
                strict=False
            )
        except OSError as exc:
            raise ValueError(f"task_id 解析后的路径越出 AUDIO_DIR：{task_id!r}") from exc
        if resolved_candidate.parent != resolved_root:
            raise ValueError(f"task_id 解析后的路径越出 AUDIO_DIR：{task_id!r}")
        return audio_root / f"{task_id}{extension}"

    def text_path(self, task_id: str) -> Path:
        return self._task_artifact_path(task_id, ".txt")

    def wav_path(self, task_id: str) -> Path:
        return self._task_artifact_path(task_id, ".wav")

    def opus_path(self, task_id: str) -> Path:
        return self._task_artifact_path(task_id, ".opus")

    def write_input_text(self, task_id: str, text: str) -> Path:
        """文本开跑即落盘：失败任务也要留文本供 debug。"""
        path = self.text_path(task_id)
        with open(path, "w", encoding="utf-8") as file:
            file.write(text)
        return path

    def write_wav(self, task_id: str, audio_content: bytes) -> Path:
        path = self.wav_path(task_id)
        with open(path, "wb") as file:
            file.write(audio_content)
        return path

    @staticmethod
    def download_url(opus_name: str) -> str:
        """产物文件名 → 对外下载路径（含百分号编码）。"""
        return f"/download/{quote(opus_name)}"

    def _delete_artifact_path(self, file_path: Path, task_id: str) -> str | None:
        """删除单个产物文件；不存在返回 None。"""
        try:
            os.remove(file_path)
        except FileNotFoundError:
            return None
        except OSError as exc:
            self._on_event(
                "artifact_delete_error",
                task_id=task_id,
                file=str(file_path),
                error=str(exc),
            )
            raise ArtifactDeleteError(task_id, file_path.name, str(exc)) from exc
        return file_path.name

    def delete_wav(self, task_id: str) -> bool:
        """删除任务已转码完成的中间 `.wav`，返回是否真的删掉了文件。

        转码成功且质检通过后调用，只保留 `.opus` 与 `.txt`。路径与 `wav_path`
        同源，写盘时已做目录边界纵深校验，沿用内部读写的宽容任务标识规则
        （对外 HTTP 删除入口仍经 `delete_task_artifacts` 严格校验）；重复删除或
        文件本就不存在时保持幂等，返回 False 而不报错。删除失败记日志并抛
        `ArtifactDeleteError`（由调用方决定是否降级，瞬时失败 TTL 仍会重试回收）。
        """
        return self._delete_artifact_path(self.wav_path(task_id), task_id) is not None

    def delete_task_artifacts(self, task_id: str) -> list[str]:
        """删除一个任务的全部产物，返回按扩展名顺序删掉的清单。

        非法任务号抛 ValueError（由 HTTP 层映射为 400）；命中 pending/running
        活跃任务抛 ArtifactActiveError（HTTP 映射 409，保护进行中文件）；
        单个文件删除失败记日志后继续向上抛 OSError（由 HTTP 层映射为 500）。
        已不存在的文件（例如成功任务预先删掉的 `.wav`）直接跳过，重复删除保持幂等。
        """
        name = self.validate_strict_task_id(task_id)
        if name in self._tasks.active_task_ids():
            raise ArtifactActiveError(name)
        deleted: list[str] = []
        for ext in AUDIO_EXTS:
            removed = self._delete_artifact_path(self.audio_dir / f"{name}{ext}", name)
            if removed is not None:
                deleted.append(removed)
        return deleted

    # ------------------------------------------------------------------
    # 磁盘清理
    # ------------------------------------------------------------------
    def _task_ids_by_status(self) -> tuple[set[str], set[str]]:
        """返回（失败任务, 活跃任务）两个集合，复用 TaskStore 的查询接口。

        活跃任务包含 pending 与 running：执行中的任务产物必须受清理保护，
        running 不能漏在保护集合之外。
        """
        return self._tasks.failed_task_ids(), self._tasks.active_task_ids()

    def _scan_artifacts(
        self, failed_ids: set[str], active_ids: set[str]
    ) -> list[_Artifact]:
        """枚举可清理的产物。

        活跃任务的文件一律不入候选：它们可能正被写入或尚未编码完成。
        TTS 单次请求超时按后端配置（默认最长 3600 秒），保留时间压到 5 分钟后，
        若把它们纳入候选，清理线程会删掉正在生成的音频与文本。
        """
        artifacts: list[_Artifact] = []
        with os.scandir(self._audio_dir) as entries:
            for entry in entries:
                stem, ext = os.path.splitext(entry.name)
                if ext not in AUDIO_EXTS or stem in active_ids:
                    continue
                try:
                    if not entry.is_file():
                        continue
                    stat = entry.stat()
                except OSError:
                    continue
                artifacts.append(
                    _Artifact(
                        path=entry.path,
                        name=entry.name,
                        task_id=stem,
                        size=stat.st_size,
                        mtime=stat.st_mtime,
                        failed=stem in failed_ids,
                    )
                )
        return artifacts

    def _remove(self, artifact: _Artifact) -> bool:
        """删一个文件。个别文件删不掉不中断本轮其余删除。"""
        try:
            os.remove(artifact.path)
        except OSError as exc:
            self._on_event(
                "cleanup_error", error=f"删除 {artifact.name} 失败：{exc}"
            )
            return False
        return True

    @staticmethod
    def _retention_label(seconds: float | None) -> str:
        return "keep" if seconds is None else f"{int(seconds)}s"

    def _disk_state(self, usage: float) -> str:
        if usage > self._retention.critical:
            return "critical"
        if usage >= self._retention.limit:
            return "limit"
        if usage > self._retention.start:
            return "pressure"
        return "normal"

    def cleanup_once(self) -> float:
        """跑一轮清理，返回本轮观测到的磁盘已用率。"""
        total, used, _free = self._disk_usage(self._audio_dir)
        if total <= 0:
            raise RuntimeError(f"无法读取 {self._audio_dir} 所在文件系统的容量")
        usage = used / total

        failed_ids, active_ids = self._task_ids_by_status()
        artifacts = self._scan_artifacts(failed_ids, active_ids)
        retention = self._retention.success_retention_seconds(usage)
        now = self._clock()

        candidates = [
            a for a in artifacts if is_expired(a.failed, a.mtime, now, retention)
        ]
        if candidates:
            # 扫描与删除之间可能有人用同一 task_id 重新提交，
            # 新任务会立刻写同名 .txt/.wav。删前重读一次在跑集合，缩小这个窗口。
            _, active_now = self._task_ids_by_status()
            candidates = [a for a in candidates if a.task_id not in active_now]
        candidates.sort(key=lambda a: a.mtime)

        removed = [a for a in candidates if self._remove(a)]
        freed = sum(a.size for a in removed)
        if removed:
            self._on_event(
                "cleanup_expired_files",
                usage=f"{usage:.1%}",
                retention=self._retention_label(retention),
                count=len(removed),
                freed_bytes=freed,
                sample=[a.name for a in removed[:5]],
            )

        target = self._retention.reclaim_target_bytes(total, used)
        if target <= 0:
            return usage

        # 强制回收：失败产物优先，同类里最旧的先删；不看保留时间。
        removed_paths = {a.path for a in removed}
        _, active_now = self._task_ids_by_status()
        remaining = sorted(
            (
                a
                for a in artifacts
                if a.path not in removed_paths and a.task_id not in active_now
            ),
            key=lambda a: (not a.failed, a.mtime),
        )
        forced_freed = 0
        forced: list[str] = []
        for artifact in remaining:
            if freed + forced_freed >= target:
                break
            if not self._remove(artifact):
                continue
            forced_freed += artifact.size
            forced.append(artifact.name)

        # 按实际剩余空间复核：被下载中的文件 unlink 后 inode 未释放，字节数会高估回收量。
        total_after, used_after, _free_after = self._disk_usage(self._audio_dir)
        usage_after = used_after / total_after
        self._on_event(
            "cleanup_forced_reclaim",
            usage=f"{usage:.1%}",
            target_bytes=target,
            expired_freed_bytes=freed,
            forced_count=len(forced),
            forced_freed_bytes=forced_freed,
            usage_after=f"{usage_after:.1%}",
            shortfall_bytes=max(
                0, used_after - int(total_after * self._retention.limit)
            ),
            sample=forced[:5],
        )
        return usage

    async def run_cleanup_loop(self) -> None:
        """按磁盘用量调节保留时间，并清理过期产物。"""
        while True:
            try:
                usage = self.cleanup_once()
                state = self._disk_state(usage)
                if state != self._last_disk_state:
                    event = (
                        "cleanup_disk_state"
                        if state == "normal"
                        else "cleanup_disk_pressure"
                    )
                    self._on_event(
                        event,
                        state=state,
                        usage=f"{usage:.1%}",
                        retention=self._retention_label(
                            self._retention.success_retention_seconds(usage)
                        ),
                    )
                    self._last_disk_state = state
            except Exception as exc:
                self._on_event("cleanup_error", error=str(exc))

            await asyncio.sleep(self._cleanup_interval)


__all__ = [
    "AUDIO_EXTS",
    "CLEANUP_INTERVAL_SECONDS",
    "ArtifactActiveError",
    "ArtifactDeleteError",
    "ArtifactStore",
    "normalize_submit_task_id",
]
