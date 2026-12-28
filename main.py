import json
import time
import os
import re
import shutil
import sys
import subprocess
import requests
import asyncio
import threading
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.requests import ClientDisconnect
from env_config import StartupConfigError, check_lockfile, load_server_env
from log_sink import AsyncLineSink, format_event
from retention import is_expired
import executor
import task_store
import ws_endpoint
import ws_operations
from tts_backends import build_backend
from tts_quality import (
    assess_tts_audio_duration,
    coerce_ceiling_sec,
    generate_with_quality_retry,
)

# 落盘缓冲由 AsyncLineSink 统一控制：日志经有界队列交给后台线程攒批写。
# 这里只保留编码设置；不设 line_buffering，否则每行一次 write 的系统调用开销
# 由业务线程承担（这正是要消灭的阻塞点）。
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.stderr.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)

SNAPSHOT_INTERVAL = 30   # 运行中任务快照打印间隔：30秒
IDLE_HEARTBEAT_INTERVAL = 5 * 60  # 待机心跳打印间隔：5分钟
MAX_RERUN_ROUNDS = 3     # 同一 task_id 因重复提交而接着跑的轮数上限：防调用方疯狂重试占住线程
OPUS_SAMPLE_RATE = 48000  # opus 产物采样率：与仓库交付音轨一致，显式钉住，不靠 libopus 隐式行为

TASK_NOT_FOUND_RESULT = task_store.TASK_NOT_FOUND_RESULT
"""查询不到任务时的 result。原样取自应用层，保持对外响应不变。"""

NOT_STARTED = "not_started"
"""`_begin_task` 的返回值：本次由调用方执行。"""

ALREADY_RUNNING = "already_running"
"""`_begin_task` 的返回值：已在跑，本次请求体已记为待重跑。"""

_TASKS = task_store.TaskStore()
"""任务表。应用层唯一实例，进程内共享。"""


def _query_task(task_id: str) -> dict:
    return _TASKS.query(task_id).as_mapping()


def _query_tasks(task_ids: list[str]) -> list[dict]:
    return [record.as_mapping() for record in _TASKS.query_many(task_ids)]


_running_task_ids: set[str] = set()
"""正在执行的 task_id。同一 task_id 同时只允许一个执行体。

提交接口把任务重置为待执行后立即派发，不会终止已在跑的旧线程；
两个执行体都写 `<id>.txt/.wav/.opus`，并发重入会让产物互相覆盖。
"""
_pending_rerun: dict[str, bytes] = {}
"""执行中又被提交的 task_id 及其最新请求体。

后到者不能直接丢弃：提交接口已经把任务重置成 pending，而先到者收尾时会写
自己的终态覆盖它。丢掉就等于「这次提交没人服务、库里却永远 pending」。
这里记下最新请求体，先到者结束后由它接着跑一轮。
"""
_running_lock = threading.Lock()


def _begin_task(task_id: str, raw_body: bytes) -> str:
    """占住 task_id。返回 NOT_STARTED（由本次执行）或 ALREADY_RUNNING（已排队待重跑）。"""
    with _running_lock:
        if task_id in _running_task_ids:
            _pending_rerun[task_id] = raw_body
            return ALREADY_RUNNING
        _running_task_ids.add(task_id)
        return NOT_STARTED


def _finish_round(task_id: str) -> bytes | None:
    """一轮正常跑完：原子地「取走待重跑 + 决定是否续占位」。

    有重跑则**保留占位**（同一个执行体接着跑下一轮，中间不放行其他人）；
    没有则释放。取走与释放必须在同一把锁内，否则会出现「已释放、新提交还没进来」的空窗。
    """
    with _running_lock:
        rerun = _pending_rerun.pop(task_id, None)
        if rerun is None:
            _running_task_ids.discard(task_id)
        return rerun


def _release_task(task_id: str) -> None:
    """无条件释放占位。异常退出路径必须走它。

    这里不能复用 `_finish_round`：那个函数在有重跑时不释放占位，是给「接着跑一轮」用的。
    异常路径若不释放，该 task_id 之后永远是 ALREADY_RUNNING，再也没人执行。
    队列里残留的重跑意图也一并清掉 —— 本轮已失败，让调用方重新提交更可预期。
    """
    with _running_lock:
        _pending_rerun.pop(task_id, None)
        _running_task_ids.discard(task_id)


def _now() -> str:
    return time.strftime("%H:%M:%S")


_LOG_SINK = AsyncLineSink()


def log_event(event: str, **payload) -> None:
    """结构化日志：标量字段压缩成一行，多值字段折成一行附在其后。

    渲染在调用线程完成，落盘经有界队列交给后台线程批量写。
    业务线程永不阻塞在 write() 上：下游慢只让队列积压，满则丢并计数。
    """
    for line in format_event(event, payload, _now()):
        _LOG_SINK.write_line(line)


# ==========================================
# 启动配置与运行前置检查：不通过即拒绝启动，不留到某个 TTS 任务中途才炸
# ==========================================
try:
    SERVER_ENV = load_server_env()
    _startup_problems: list[str] = []
    # 依赖锁比对读的是已装环境，故与配置校验分开调用、汇总报错：
    # 混进 load_server_env 会让该函数的单测依赖完整安装。
    check_lockfile(_startup_problems)
    try:
        import websockets  # noqa: F401  只用于确认依赖在位
    except ModuleNotFoundError:
        # WS 入口是长期接口，缺依赖时宁可启动失败，也不留「服务起来了但 WS 不可用」。
        _startup_problems.append("缺少 websockets 依赖，WS 入口无法提供；请执行 `uv sync --frozen`")
    if _startup_problems:
        raise StartupConfigError(_startup_problems)
except StartupConfigError as config_error:
    for problem in config_error.problems:
        log_event("startup_config_error", problem=problem)
    sys.exit(1)

AUDIO_DIR = SERVER_ENV.audio_dir
SGLANG_URL = SERVER_ENV.sglang_url
RETENTION = SERVER_ENV.retention
MAX_CONCURRENT_TASKS = SERVER_ENV.max_concurrent_tasks
ENCODE_CONCURRENCY = SERVER_ENV.encode_concurrency
OPUS_COMPRESSION_LEVEL = SERVER_ENV.opus_compression_level
_encode_semaphore = threading.Semaphore(ENCODE_CONCURRENCY)
_TTS_BACKEND = build_backend(SERVER_ENV)
"""上游透传客户端：原始请求体原样转发到 SGLANG_URL，不按 model 路由。"""
"""同时转发的任务上限。

转发端不设 64 这类人工小上限：容量必须高于上游准入，排队才会发生在模型侧。
真正的并发限制在上游 sglang 的容量准入，不是这里。"""
_TASK_EXECUTOR = ThreadPoolExecutor(
    max_workers=MAX_CONCURRENT_TASKS, thread_name_prefix="tts-task"
)
"""阻塞任务专用执行器。

任务体是 requests 与 ffmpeg 的阻塞调用，只能跑在线程里；放到独立执行器上，
事件循环不被占，并发也不再受 anyio 默认线程池（40）约束。"""
CLEANUP_INTERVAL = 60  # 清理巡检间隔：60 秒
AUDIO_EXTS = (".wav", ".opus", ".txt")
"""产物目录中受清理策略管辖的扩展名。

清理时它与同名 .txt 一样按任务 status 判定（见 _scan_artifacts）。
"""
log_event("startup_config", config=SERVER_ENV.describe())


def _sanitize_task_id(raw: str) -> str:
    """剥除路径分隔符与 .wav 后缀，避免写入 AUDIO_DIR 之外。

    客户端可上送与本地产出同名的标识用作任务键与落盘文件名前缀，方便端到端调试。
    这里仅做最小防御：取最后一段截断路径穿越，剔 .wav 后缀（落盘时再统一拼回）。
    """
    if not raw:
        return ""
    value = raw.replace("\\", "/").split("/")[-1]
    value = re.sub(r"\.wav$", "", value, flags=re.IGNORECASE)
    value = value.strip()
    return value


# ==========================================
# 清理后台守护任务（只读任务字典，不修改任务状态）
# ==========================================
@dataclass(frozen=True)
class _Artifact:
    """一个可清理的产物文件。"""

    path: str
    name: str
    task_id: str
    size: int
    mtime: float
    failed: bool


def _task_ids_by_status() -> tuple[set[str], set[str]]:
    """返回（失败任务, 执行中任务）两个集合。

    执行中任务取自 `TaskStore.active_task_ids()`（pending 与 running），
    失败任务取自 `TaskStore.failed_task_ids()`；不再自行比对状态字符串。
    """
    return _TASKS.failed_task_ids(), _TASKS.active_task_ids()


def _scan_artifacts(failed_ids: set[str], active_ids: set[str]) -> list[_Artifact]:
    """枚举可清理的产物。

    pending/running 任务的文件一律不入候选：它们可能正被写入或尚未编码完成。
    TTS 单次请求超时按后端配置（默认最长 3600 秒），保留时间压到 5 分钟后，
    若把它们纳入候选，清理线程会删掉正在生成的音频与文本。
    """
    artifacts: list[_Artifact] = []
    with os.scandir(AUDIO_DIR) as entries:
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


def _remove(artifact: _Artifact) -> bool:
    """删一个文件。个别文件删不掉（如 Windows 下正被下载占用）不中断本轮其余删除。"""
    try:
        os.remove(artifact.path)
    except OSError as e:
        log_event("cleanup_error", error=f"删除 {artifact.name} 失败：{e}")
        return False
    return True


def _retention_label(seconds: float | None) -> str:
    return "keep" if seconds is None else f"{int(seconds)}s"


def _disk_state(usage: float) -> str:
    if usage > RETENTION.critical:
        return "critical"
    if usage >= RETENTION.limit:
        return "limit"
    if usage > RETENTION.start:
        return "pressure"
    return "normal"


def _cleanup_once() -> float:
    """跑一轮清理，返回本轮观测到的磁盘已用率。"""
    total, used, _free = shutil.disk_usage(AUDIO_DIR)
    if total <= 0:
        raise RuntimeError(f"无法读取 {AUDIO_DIR} 所在文件系统的容量")
    usage = used / total

    failed_ids, active_ids = _task_ids_by_status()
    artifacts = _scan_artifacts(failed_ids, active_ids)
    retention = RETENTION.success_retention_seconds(usage)
    now = time.time()

    candidates = [a for a in artifacts if is_expired(a.failed, a.mtime, now, retention)]
    if candidates:
        # 扫描与删除之间可能有人用同一 task_id 重新提交，
        # 新任务会立刻写同名 .txt/.wav。删前重读一次在跑集合，缩小这个窗口。
        _, active_now = _task_ids_by_status()
        candidates = [a for a in candidates if a.task_id not in active_now]
    candidates.sort(key=lambda a: a.mtime)

    removed = [a for a in candidates if _remove(a)]
    freed = sum(a.size for a in removed)
    if removed:
        log_event(
            "cleanup_expired_files",
            usage=f"{usage:.1%}",
            retention=_retention_label(retention),
            count=len(removed),
            freed_bytes=freed,
            sample=[a.name for a in removed[:5]],
        )

    target = RETENTION.reclaim_target_bytes(total, used)
    if target <= 0:
        return usage

    # 强制回收：失败产物优先，同类里最旧的先删；不看保留时间。
    removed_paths = {a.path for a in removed}
    _, active_now = _task_ids_by_status()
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
        if not _remove(artifact):
            continue
        forced_freed += artifact.size
        forced.append(artifact.name)

    # 按实际剩余空间复核：被下载中的文件 unlink 后 inode 未释放，字节数会高估回收量。
    total_after, used_after, _free_after = shutil.disk_usage(AUDIO_DIR)
    usage_after = used_after / total_after
    log_event(
        "cleanup_forced_reclaim",
        usage=f"{usage:.1%}",
        target_bytes=target,
        expired_freed_bytes=freed,
        forced_count=len(forced),
        forced_freed_bytes=forced_freed,
        usage_after=f"{usage_after:.1%}",
        shortfall_bytes=max(0, used_after - int(total_after * RETENTION.limit)),
        sample=forced[:5],
    )
    return usage


_last_disk_state: str | None = None


async def cleanup_loop():
    """按磁盘用量调节保留时间，并清理过期产物。

    保留时间见 retention.py 的映射。用量越过 start/limit/critical 时各记一行。
    每轮重新读容量：同一块盘上还有模型、数据库等其他写入方。
    """
    global _last_disk_state
    while True:
        try:
            usage = _cleanup_once()
            state = _disk_state(usage)
            if state != _last_disk_state:
                event = "cleanup_disk_state" if state == "normal" else "cleanup_disk_pressure"
                log_event(
                    event,
                    state=state,
                    usage=f"{usage:.1%}",
                    retention=_retention_label(RETENTION.success_retention_seconds(usage)),
                )
                _last_disk_state = state
        except Exception as e:
            log_event("cleanup_error", error=str(e))

        await asyncio.sleep(CLEANUP_INTERVAL)


async def snapshot_running_tasks_loop():
    """周期性查询任务字典，把执行中的任务 (pending/running) 以多行列表方式打印。

    执行中集合取自 `TaskStore.active_task_ids()`，running 任务不会被漏掉。
    每个任务一个对象，整体作为数组输出，绝不叠在一行，方便像列表一样浏览。
    只读任务字典，不修改状态。
    """
    while True:
        interval = SNAPSHOT_INTERVAL
        try:
            active_ids = _TASKS.active_task_ids()
            records = _query_tasks(_TASKS.task_ids())
            tasks = [
                {"task_id": r["task_id"], "status": r["status"]}
                for r in records
                if r["task_id"] in active_ids
            ]
            if tasks:
                log_event("running_tasks_snapshot", count=len(tasks), tasks=tasks)
            else:
                log_event("heartbeat", status="idle")
                interval = IDLE_HEARTBEAT_INTERVAL
        except Exception as e:
            log_event("snapshot_error", error=str(e))
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cleanup_task = asyncio.create_task(cleanup_loop())
    snapshot_task = asyncio.create_task(snapshot_running_tasks_loop())
    yield
    cleanup_task.cancel()
    snapshot_task.cancel()
    _LOG_SINK.close()


app = FastAPI(title="TTS 异步代理服务", lifespan=lifespan)


def _download_path(file_name: str) -> Path:
    """下载请求的文件名 → 盘上路径。仅允许 `AUDIO_DIR` 下的 `.opus` 文件。

    拒绝路径穿越、`.wav` 源素材与 `.txt` 请求文本：它们不是对外产物。
    """
    name = _sanitize_task_id(file_name)
    if not name or name != file_name or name in (".", ".."):
        raise ValueError("invalid artifact file name")
    if not name.lower().endswith(".opus"):
        raise ValueError("only .opus artifacts are downloadable")
    return Path(AUDIO_DIR, name)


@app.get("/download/{file_name}")
def download_artifact(file_name: str):
    """下载 `.opus` 产物；其余后缀与路径穿越一律 404。"""
    try:
        path = _download_path(file_name)
    except ValueError:
        raise HTTPException(status_code=404, detail="only .opus artifacts are downloadable")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="artifact not found")
    return FileResponse(path, media_type="audio/opus", filename=path.name)


@app.delete("/v1/audio/async/artifacts/{task_id}")
def delete_artifacts(task_id: str):
    """显式删除任务产物（`.opus` / `.wav` / `.txt`）。

    幂等口径：删到至少一个文件返回 200 与删除清单；产物已不存在返回 404
    （重复删除得到同样的 404，不产生副作用）；非法任务号返回 400。
    """
    name = _sanitize_task_id(task_id)
    if not name or name != task_id or name in (".", ".."):
        raise HTTPException(status_code=400, detail="invalid task_id")
    deleted: list[str] = []
    for ext in AUDIO_EXTS:
        file_path = Path(AUDIO_DIR, f"{name}{ext}")
        try:
            os.remove(file_path)
        except FileNotFoundError:
            continue
        except OSError as e:
            log_event("artifact_delete_error", task_id=name, file=str(file_path), error=str(e))
            raise HTTPException(
                status_code=500,
                detail=f"failed to delete artifact {file_path.name}",
            ) from e
        deleted.append(file_path.name)
    if not deleted:
        log_event("artifact_delete_missing", task_id=name)
        raise HTTPException(status_code=404, detail="artifact not found")
    log_event("artifact_deleted", task_id=name, files=deleted)
    return {"task_id": name, "deleted": deleted}



@app.get("/v1/audio/async/status/{task_id}")
def check_tts_status(task_id: str):
    """
    提供给客户端轮询查询状态的接口
    """
    return _query_task(task_id)


@app.post("/v1/audio/async/status/batch")
def batch_check_status(body: dict):
    task_ids = body.get("task_ids", [])
    log_event("batch_status_lookup", count=len(task_ids), task_ids=task_ids)

    if not isinstance(task_ids, list):
        raise HTTPException(status_code=400, detail="task_ids must be a list")
    if len(task_ids) == 0:
        return {"results": []}

    return {"results": _query_tasks(task_ids)}


def _validate_tts_audio_quality(
    wav_path: str,
    text: str,
    ceiling_sec: float | None = None,
) -> dict:
    """读取 WAV 时长并交给 `tts_quality.assess_tts_audio_duration` 统一裁决。

    这里不做任何按时长前置放行：空音频、触顶上限、挤碎与拉伸都按同一套规则判断。
    """
    import soundfile as sf

    duration = sf.info(wav_path).duration
    return assess_tts_audio_duration(duration, text, ceiling_sec=ceiling_sec)


def _encode_opus(raw_wav_path: str, opus_path: str) -> None:
    """直接把原始 TTS WAV 编码为 Opus，不做任何音频裁剪或补静音。

    **这是本服务的边界，不是遗漏。** 本服务只做「异步中转 + 编码」，职责单一。
    模型对音频有自己的习性（例如某些模型在标点后插入长静音），这类习性随上游模型变化。
    把它们放进中转层，等于让一个与模型无关的服务跟着每个模型漂。
    调用方已有各自的音频管线，同一特例在多个项目各实现一遍，维护成本随项目数相乘。
    故模型习性归调用方的音频管线，本服务只保证「字节进、素材出」，不改变时长。

    采样率显式钉 OPUS_SAMPLE_RATE（48 kHz）。Ogg 容器只会声明 48000，
    但不写 -ar 时 ffmpeg 按源采样率喂 libopus，窄带源会走窄带编码分支，
    产物码率分配随上游采样率漂移。显式钉住后该行为与源无关。
    """
    ffmpeg_cmd = [
        "ffmpeg", "-y", "-i", raw_wav_path,
        "-ar", str(OPUS_SAMPLE_RATE),
        "-c:a", "libopus",
        "-b:a", "96k",
        "-application", "audio",
        "-vbr", "on",
        "-compression_level", str(OPUS_COMPRESSION_LEVEL),
        opus_path,
    ]
    proc = subprocess.run(ffmpeg_cmd, capture_output=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg opus 编码失败 returncode={proc.returncode} "
            f"stderr={proc.stderr.decode('utf-8', errors='ignore')[:500]}"
        )
    if not os.path.exists(opus_path):
        raise RuntimeError("opus 产物未生成")


async def hard_tts_work(task_id: str, raw_body: bytes) -> str | None:
    """转发任务的异步入口，即应用层执行器注入的任务体。

    任务体是阻塞调用（requests + ffmpeg），这里交给专用执行器等它跑完。
    这样事件循环不被占住，同时不再有任何 64 这类人工并发上限。

    返回产物路径时由执行器写入 success；返回 None 表示本次执行体未取得任务
    所有权（同 task_id 已在执行，请求体已排队待重跑），执行器据此跳过终态写入。
    执行体抛出的异常照常向上抛，由执行器把原因写进 error。
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _TASK_EXECUTOR, _hard_tts_work_blocking, task_id, raw_body
    )


def _log_task_failure(task_id: str, error: BaseException) -> None:
    """执行体抛错时的日志。原因已由执行器写进任务表的 error，这里补定位信息。"""
    log_event("task_failed", task_id=task_id, status="failed", error=str(error))
    log_event("task_failed_trace", task_id=task_id, trace=executor.describe_error(error)[-4000:])


_TASKS_EXECUTOR = executor.Executor(_TASKS, hard_tts_work, on_failure=_log_task_failure)
"""应用层执行器。任务体是 hard_tts_work，阻塞部分跑在 _TASK_EXECUTOR 上。

执行器负责状态机与终态；它不认识的只有「执行什么」这一处，由构造参数注入。
"""

def _audio_file_path(task_id: str, extension: str) -> str:
    """拼接 `AUDIO_DIR` 下的产物路径，并校验解析后的绝对路径仍在目录边界内。

    `task_id` 经过 `_sanitize_task_id` 只是第一层防御；写盘前再按解析后的
    路径确认父目录就是 `AUDIO_DIR`，任何越界路径直接拒绝，绝不写穿目录。
    """
    root = Path(AUDIO_DIR).resolve()
    candidate = (root / f"{task_id}{extension}").resolve()
    if candidate.parent != root:
        raise ValueError(f"task_id 解析后的路径越出 AUDIO_DIR：{task_id!r}")
    return str(candidate)


def _artifact_path(path: Path) -> Path:
    """下载请求里的产物路径 → 盘上路径。只认 `AUDIO_DIR` 下的 `.opus` 文件。

    `ws_operations` 已把 URL 路径里的百分号编码解开。这里拒绝路径穿越与非 `.opus`
    后缀（`.wav` 源素材、`.txt` 文本），与 HTTP `/download` 同一套判据。
    """
    return _download_path(path.name)


def _ws_download_chunks(path: Path):
    return ws_operations.read_file_chunks(_artifact_path(path))


WS_OPERATIONS = ws_operations.build_operations(
    _TASKS_EXECUTOR,
    _ws_download_chunks,
    normalize_task_id=_sanitize_task_id,
)
"""WS 操作集。与 HTTP 端点共用同一个应用层执行器，不另写业务。"""

WS_ENDPOINT = ws_endpoint.WsEndpoint(WS_OPERATIONS)
"""WS 入口。挂在同一个应用上，跟随 HTTP 的 host 与 port。"""

app.router.add_websocket_route(ws_endpoint.PATH, WS_ENDPOINT.handle)


def _hard_tts_work_blocking(task_id: str, raw_body: bytes) -> str | None:
    """执行一个 TTS 任务：生成 → 质检（带重试）→ 编码 opus → 回写状态。

    同一 task_id 同时只允许一个执行体：提交接口把任务重置为待执行后立即派发，
    先后两个执行体都在写 `<id>.wav/.opus`。执行中又被提交时，把最新请求体记为待重跑，
    由当前执行体跑完后接着跑，而不是丢弃。

    返回值是本轮终态结果（产物路径）。已在跑被拒时返回 None。
    """
    if _begin_task(task_id, raw_body) == ALREADY_RUNNING:
        # 已在跑：请求体已记为待重跑，先到者结束后会接着跑这一份。
        # 这里不能直接返回而不留痕迹——否则调用方提交的这次就无人服务。
        log_event(
            "task_queued_after_running",
            task_id=task_id,
            reason="same task_id is running, queued to rerun after it finishes",
        )
        return None

    # 正常跑完：_finish_round 原子地「取走待重跑 + 决定续占位」；有重跑就用最新请求体
    # 再跑一轮。异常退出：_release_task 无条件释放，绝不把占位留在集合里。
    rounds = 0
    while True:
        rounds += 1
        try:
            result = _run_tts_task(task_id, raw_body)
        except BaseException:
            _release_task(task_id)
            raise
        rerun = _finish_round(task_id)
        if rerun is None:
            return result
        if rounds >= MAX_RERUN_ROUNDS:
            # 调用方在持续重复提交同一个 task_id。再跑下去等于替它做无限重试，
            # 会一直占住一个线程和编码信号量。停下并释放，下一次提交重新排队即可。
            _release_task(task_id)
            log_event(
                "task_rerun_capped",
                task_id=task_id,
                rounds=rounds,
                reason="repeated submissions exceeded MAX_RERUN_ROUNDS",
            )
            return result
        log_event("task_rerun", task_id=task_id, reason="submitted again while running")
        raw_body = rerun


def _run_tts_task(task_id: str, raw_body: bytes) -> str:
    """跑一轮 TTS：生成 → 质检（带重试）→ 编码 opus，返回产物下载路径。

    任务状态归应用层执行器写：这里成功就返回结果，失败就让异常向上抛，
    由执行器把原因写进 error。本函数不写 status，避免两处各写一份终态。
    """
    log_event("task_start", task_id=task_id, status="running")
    txt_path = _audio_file_path(task_id, ".txt")
    wav_path = _audio_file_path(task_id, ".wav")
    opus_path = _audio_file_path(task_id, ".opus")
    _TASKS.mark_running(task_id)

    try:
        body_json = json.loads(raw_body)
        input_text = body_json.get("input", "")
        ceiling_sec = coerce_ceiling_sec(body_json.get("quality_ceiling_sec"))
        backend = _TTS_BACKEND
        log_event(
            "task_backend_selected",
            task_id=task_id,
            backend=backend.name,
        )

        # quality_ceiling_sec 是调用方与本服务之间的质检元数据，不转发上游。
        # 未带该字段时保持原始字节透传；带字段时安全重建不含它的请求体。
        upstream_body_json = body_json
        upstream_raw_body = raw_body
        if "quality_ceiling_sec" in body_json:
            upstream_body_json = {
                key: value
                for key, value in body_json.items()
                if key != "quality_ceiling_sec"
            }
            upstream_raw_body = json.dumps(
                upstream_body_json, ensure_ascii=False
            ).encode("utf-8")

        # 文本开跑即落盘：失败任务（质检不合格/请求异常）也要留文本供 debug
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(input_text)

        wav_name = f"{task_id}.wav"

        def generate_audio() -> bytes:
            return backend.generate(upstream_body_json, upstream_raw_body)

        def validate_audio(audio_content: bytes) -> dict:
            with open(wav_path, "wb") as f:
                f.write(audio_content)
            return _validate_tts_audio_quality(
                wav_path, input_text, ceiling_sec=ceiling_sec
            )

        def on_quality_failure(attempt: int, quality: dict | None, error: Exception | None) -> None:
            if error is not None:
                log_event(
                    "quality_check_error",
                    task_id=task_id,
                    attempt=attempt,
                    max_retries=backend.max_attempts,
                    error=str(error),
                )
                return

            log_event(
                "quality_check_failed",
                task_id=task_id,
                attempt=attempt,
                max_retries=backend.max_attempts,
                diag=quality.get("diag", "未知质量问题") if quality else "未知质量问题",
            )

        audio_content, quality_result, attempt = generate_with_quality_retry(
            generate_audio,
            validate_audio,
            max_retries=backend.max_attempts,
            on_failure=on_quality_failure,
        )
        log_event(
            "quality_check_passed",
            task_id=task_id,
            backend=backend.name,
            attempt=attempt,
            diag=quality_result["diag"],
        )

        opus_name = f"{task_id}.opus"
        with _encode_semaphore:
            _encode_opus(wav_path, opus_path)

        download_path = f"/download/{quote(opus_name)}"

        log_event(
            "task_done",
            task_id=task_id,
            status="success",
            backend=backend.name,
            result=opus_name,
            src_bytes=len(audio_content),
            opus_bytes=int(os.path.getsize(opus_path)),
        )
        return download_path

    except Exception as e:
        log_event("task_failed", task_id=task_id, status="failed", error=str(e))
        raise


@app.post("/v1/audio/async/speech")
async def proxy_start_tts(request: Request, task_id: str):
    try:
        raw_body = await request.body()
    except ClientDisconnect:
        # 客户端在请求体读完前断开（如上游 submit timeout 自动重试），
        # 任务未登记，重试会以同 task_id 重新提交；明确记日志而非 500 崩栈
        log_event(
            "submit_aborted",
            task_id=task_id,
            reason="client disconnected before body received",
        )
        raise HTTPException(status_code=499, detail="client disconnected before body received")
    final_task_id = _sanitize_task_id(task_id)
    if not final_task_id:
        raise HTTPException(status_code=400, detail="task_id is required and must be non-empty")

    # 同 task_id 的重试/重复运行重置为 pending 并重新派发。任务状态只在内存。
    record = await _TASKS_EXECUTOR.submit(final_task_id, raw_body)
    log_event("task_submitted", task_id=final_task_id, status="pending", body_bytes=len(raw_body))
    return {"task_id": record.task_id, "status": record.status}


if __name__ == "__main__":
    import uvicorn
    # 传 app 对象而非 "main:app"：避免本模块被二次导入，重复跑一遍启动检查
    # ws_max_size=None：帧大小不设上限，与网络层「体是任意字节」的约定一致。
    # ws_ping_interval=None：服务端不主动心跳，心跳由客户端发起。
    uvicorn.run(
        app,
        host=SERVER_ENV.host,
        port=SERVER_ENV.port,
        proxy_headers=True,
        ws_max_size=None,
        ws_ping_interval=None,
    )
