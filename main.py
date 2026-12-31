"""FastAPI 装配层与启动入口。

导入本模块不再触发配置校验、不再起后台线程/线程池、不会 `sys.exit`。
所有运行期资源（任务表、执行器、互斥执行器、TTS 管线、产物存储、日志 sink、
线程池与上游连接池）收口在 `AppRuntime` 中，由 `create_runtime(env)` 构造；
`create_app(runtime)` 把 HTTP / WS 路由闭包绑定到该 runtime。

生产入口 `bootstrap()` 负责启动期前置检查并打印 `startup_config_error` 后
以退出码 1 终止；`lifespan` 统一接管后台协程、日志队列、线程池与上游
Session 的完整启停。
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.requests import ClientDisconnect

import executor
import task_duration
import task_store
import ws_endpoint
import ws_operations
from artifact_store import (
    ArtifactActiveError,
    ArtifactDeleteError,
    ArtifactStore,
    normalize_submit_task_id,
)
from env_config import StartupConfigError, check_lockfile, load_server_env
from log_sink import AsyncLineSink, format_event
from metrics import PROMETHEUS_CONTENT_TYPE, ProxyMetrics
from task_mutex import MAX_RERUN_ROUNDS, TaskMutexRunner
from tts_backends import build_backend
from tts_pipeline import TtsPipeline
from voices_proxy import (
    InvalidVoiceName,
    VoiceUpstreamResponse,
    VoicesProxyConnectionError,
    VoicesProxyTimeout,
    build_voices_proxy,
)

SNAPSHOT_INTERVAL = 30   # 运行中任务快照打印间隔：30秒
IDLE_HEARTBEAT_INTERVAL = 5 * 60  # 待机心跳打印间隔：5分钟

TASK_NOT_FOUND_RESULT = task_store.TASK_NOT_FOUND_RESULT
"""查询不到任务时的 result。原样取自应用层，保持对外响应不变。"""


def _now() -> str:
    return time.strftime("%H:%M:%S")


_HTTP_REQUEST_OPERATIONS = {
    ("POST", "/v1/audio/async/speech"): "submit",
    ("GET", "/v1/audio/async/status/{task_id}"): "status",
    ("POST", "/v1/audio/async/status/batch"): "status_batch",
    ("GET", "/download/{file_name}"): "download",
    ("DELETE", "/v1/audio/async/artifacts/{task_id}"): "delete_artifacts",
    ("GET", "/v1/audio/voices"): "voices_list",
    ("POST", "/v1/audio/voices"): "voices_upload",
    ("DELETE", "/v1/audio/voices/{name}"): "voices_delete",
}

_WS_OPERATION_NAMES = {
    "submit": "submit",
    "query": "status",
    "queryBatch": "status_batch",
    "download": "download",
    "delete": "delete_artifacts",
    "ping": "ping",
}


def _safe_record_request(metrics_registry: ProxyMetrics, op: str, status: str) -> None:
    try:
        metrics_registry.record_request(op, status)
    except Exception:
        # 指标计数失败不得影响请求与任务主流程。
        pass


def _http_operation(scope: dict) -> str:
    method = scope.get("method", "")
    route = scope.get("route")
    route_path = getattr(route, "path", None)
    operation = _HTTP_REQUEST_OPERATIONS.get((method, route_path))
    if operation is not None:
        return operation
    path = scope.get("path", "")
    if method == "POST" and path == "/v1/audio/async/speech":
        return "submit"
    if (
        method == "GET"
        and path.startswith("/v1/audio/async/status/")
        and path != "/v1/audio/async/status/batch"
        and len(path) > len("/v1/audio/async/status/")
    ):
        return "status"
    if method == "POST" and path == "/v1/audio/async/status/batch":
        return "status_batch"
    if method == "GET" and path.startswith("/download/") and len(path) > len("/download/"):
        return "download"
    if (
        method == "DELETE"
        and path.startswith("/v1/audio/async/artifacts/")
        and len(path) > len("/v1/audio/async/artifacts/")
    ):
        return "delete_artifacts"
    if method == "GET" and path == "/v1/audio/voices":
        return "voices_list"
    if method == "POST" and path == "/v1/audio/voices":
        return "voices_upload"
    if (
        method == "DELETE"
        and path.startswith("/v1/audio/voices/")
        and len(path) > len("/v1/audio/voices/")
    ):
        return "voices_delete"
    return "unknown"


class _RequestMetricsMiddleware:
    """直接按 ASGI 消息计数 HTTP 请求，不缓存也不改写请求体。"""

    def __init__(self, app, metrics_registry: ProxyMetrics) -> None:
        self.app = app
        self.metrics_registry = metrics_registry

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") == "/metrics":
            await self.app(scope, receive, send)
            return

        status_code: int | None = None

        async def send_with_status(message):
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = message.get("status")
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        except Exception:
            _safe_record_request(
                self.metrics_registry, _http_operation(scope), "error"
            )
            raise
        status = "success" if status_code is not None and status_code < 400 else "error"
        _safe_record_request(self.metrics_registry, _http_operation(scope), status)


def _instrument_ws_operations(
    operations: dict, metrics_registry: ProxyMetrics
) -> dict:
    """给 WS 操作表套上只读请求计数；操作名与 HTTP 同名操作合并。"""
    observed: dict = {}
    for name, handler in operations.items():
        operation = _WS_OPERATION_NAMES.get(name, name)

        async def run(operation_id, meta, body, _handler=handler, _operation=operation):
            try:
                result = await _handler(operation_id, meta, body)
            except Exception:
                _safe_record_request(metrics_registry, _operation, "error")
                raise
            _safe_record_request(metrics_registry, _operation, "success")
            return result

        observed[name] = run
    return observed


@dataclass
class AppRuntime:
    """一次运行期的全部资源。构造后由 `create_app` 绑定到路由。"""

    env: object
    tasks: task_store.TaskStore
    log_sink: AsyncLineSink
    thread_pool: ThreadPoolExecutor
    artifact_store: ArtifactStore
    mutex_runner: TaskMutexRunner
    tts_pipeline: TtsPipeline
    voices_proxy: object
    executor: executor.Executor
    ws_operations: dict
    ws_endpoint: ws_endpoint.WsEndpoint
    metrics: ProxyMetrics
    log_event: Callable[..., None]
    snapshot_interval: float = SNAPSHOT_INTERVAL
    idle_heartbeat_interval: float = IDLE_HEARTBEAT_INTERVAL
    _closed: bool = field(default=False, init=False, repr=False, compare=False)
    _close_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def query_task(self, task_id: str) -> dict:
        return self.tasks.query(task_id).as_mapping()

    def query_tasks(self, task_ids: list[str]) -> list[dict]:
        return [record.as_mapping() for record in self.tasks.query_many(task_ids)]

    async def run_blocking(self, task_id: str, raw_body: bytes) -> str | None:
        """把阻塞任务体交给专用线程池。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self.thread_pool, self.mutex_runner.run_blocking, task_id, raw_body
        )

    async def hard_tts_work(self, task_id: str, raw_body: bytes) -> str | None:
        """转发任务的异步入口，即应用层执行器注入的任务体。"""
        return await self.run_blocking(task_id, raw_body)

    async def run_snapshot_loop(self) -> None:
        """周期性查询任务字典，把执行中的任务以多行列表方式打印。

        执行中集合取自 `TaskStore.active_task_ids()`（pending 与 running），
        running 任务不会被漏掉。
        """
        while True:
            interval = self.snapshot_interval
            try:
                active_ids = self.tasks.active_task_ids()
                records = self.query_tasks(self.tasks.task_ids())
                tasks = [
                    {"task_id": r["task_id"], "status": r["status"]}
                    for r in records
                    if r["task_id"] in active_ids
                ]
                if tasks:
                    self.log_event("running_tasks_snapshot", count=len(tasks), tasks=tasks)
                else:
                    self.log_event("heartbeat", status="idle")
                    interval = self.idle_heartbeat_interval
            except Exception as exc:
                self.log_event("snapshot_error", error=str(exc))
            await asyncio.sleep(interval)

    def ensure_open(self) -> None:
        """确保运行期资源未被关闭，防止同一 runtime 在 lifespan 关闭后被复用。"""
        with self._close_lock:
            if self._closed:
                raise RuntimeError("AppRuntime is closed")

    def close(self) -> None:
        """关闭运行期持有的线程池、上游 Session 与日志队列（幂等）。

        先停并等线程池收尾，避免仍在跑的任务继续使用即将关闭的上游 Session。
        """
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self.thread_pool.shutdown(wait=True)
        finally:
            try:
                try:
                    self.tts_pipeline.close()
                finally:
                    self.voices_proxy.close()
            finally:
                self.log_sink.close()


def create_runtime(
    env,
    *,
    log_sink: AsyncLineSink | None = None,
    backend=None,
    on_event: Callable[..., None] | None = None,
    assess_wav=None,
    encode=None,
    disk_usage_fn=None,
    clock=None,
    metrics: ProxyMetrics | None = None,
) -> AppRuntime:
    """由已校验的 `ServerEnv` 构造一套独立运行期资源。不触碰启动检查与进程环境。"""
    sink = log_sink if log_sink is not None else AsyncLineSink()
    metrics_registry = metrics if metrics is not None else ProxyMetrics()

    def log_event(event: str, **payload) -> None:
        for line in format_event(event, payload, _now()):
            sink.write_line(line)

    event_sink = on_event or log_event
    tasks = task_duration.AudioDurationTaskStore(
        on_terminal=metrics_registry.record_task_terminal
    )
    artifact_store = ArtifactStore(
        env.audio_dir,
        env.retention,
        tasks,
        on_event=event_sink,
        disk_usage_fn=disk_usage_fn,
        clock=clock,
    )
    encode_semaphore = threading.Semaphore(env.encode_concurrency)
    resolved_backend = backend if backend is not None else build_backend(env)
    voices_proxy = build_voices_proxy(env)

    def pipeline_event(event: str, **payload) -> None:
        try:
            metrics_registry.record_event(event, **payload)
        except Exception:
            # 指标计数失败不得影响任务主流程。
            pass
        task_id = payload.get("task_id")
        if event == "task_done" and isinstance(task_id, str):
            duration_sec = payload.get("audio_duration_sec")
            if duration_sec is not None:
                tasks.record_audio_duration(task_id, duration_sec)
        event_sink(event, **payload)

    tts_pipeline = TtsPipeline(
        backend=resolved_backend,
        artifact_store=artifact_store,
        encode_semaphore=encode_semaphore,
        opus_compression_level=env.opus_compression_level,
        on_event=pipeline_event,
        assess_wav=assess_wav,
        encode=encode,
    )
    def execute_tts(task_id: str, raw_body: bytes) -> str:
        return tts_pipeline.execute(task_id, raw_body)

    mutex_runner = TaskMutexRunner(
        execute_tts,
        max_rerun_rounds=MAX_RERUN_ROUNDS,
        on_event=event_sink,
        on_rerun_start=tasks.mark_running,
    )
    thread_pool = ThreadPoolExecutor(
        max_workers=env.max_concurrent_tasks,
        thread_name_prefix="tts-task",
    )

    runtime_holder: dict[str, AppRuntime] = {}

    async def run_task(task_id: str, raw_body: bytes) -> str | None:
        runtime = runtime_holder.get("runtime")
        if runtime is None:
            return None
        return await runtime.run_blocking(task_id, raw_body)

    def log_task_failure(task_id: str, error: BaseException) -> None:
        event_sink("task_failed", task_id=task_id, status="failed", error=str(error))
        event_sink(
            "task_failed_trace",
            task_id=task_id,
            trace=executor.describe_error(error)[-4000:],
        )

    tasks_executor = executor.Executor(tasks, run_task, on_failure=log_task_failure)

    def ws_chunks(path: Path):
        return ws_operations.read_file_chunks(
            artifact_store.resolve_download_path(path)
        )

    def ws_delete_artifact(task_id: str) -> list[str]:
        try:
            deleted = artifact_store.delete_task_artifacts(task_id)
        except ArtifactActiveError:
            event_sink("artifact_delete_conflict", task_id=task_id)
            raise
        except ValueError as error:
            raise ValueError(f"400 Bad Request: {error}") from error
        if not deleted:
            event_sink("artifact_delete_missing", task_id=task_id)
            raise ValueError("404 Not Found: artifact not found")
        event_sink("artifact_deleted", task_id=task_id, files=deleted)
        return deleted

    raw_operations = ws_operations.build_operations(
        tasks_executor,
        ws_chunks,
        normalize_task_id=artifact_store.normalize_submit_task_id,
        delete_artifact=ws_delete_artifact,
    )
    operations = _instrument_ws_operations(raw_operations, metrics_registry)
    endpoint = ws_endpoint.WsEndpoint(operations)

    runtime = AppRuntime(
        env=env,
        tasks=tasks,
        log_sink=sink,
        thread_pool=thread_pool,
        artifact_store=artifact_store,
        mutex_runner=mutex_runner,
        tts_pipeline=tts_pipeline,
        voices_proxy=voices_proxy,
        executor=tasks_executor,
        ws_operations=operations,
        ws_endpoint=endpoint,
        metrics=metrics_registry,
        log_event=event_sink,
    )
    runtime_holder["runtime"] = runtime
    return runtime


def create_app(runtime: AppRuntime) -> FastAPI:
    """把 HTTP / WS 路由闭包绑定到指定 runtime。"""
    artifacts = runtime.artifact_store

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime.ensure_open()
        cleanup_task = asyncio.create_task(artifacts.run_cleanup_loop())
        snapshot_task = asyncio.create_task(runtime.run_snapshot_loop())
        try:
            yield
        finally:
            cleanup_task.cancel()
            snapshot_task.cancel()
            await asyncio.gather(cleanup_task, snapshot_task, return_exceptions=True)
            runtime.close()

    app = FastAPI(title="TTS 异步代理服务", lifespan=lifespan)
    app.add_middleware(_RequestMetricsMiddleware, metrics_registry=runtime.metrics)

    @app.get("/metrics")
    def metrics_endpoint():
        """只读导出 Prometheus 文本指标；采集异常不向外抛错。"""
        try:
            content = runtime.metrics.render(
                tasks=runtime.tasks,
                artifact_store=artifacts,
            )
        except Exception:
            content = ""
        return Response(
            content=content,
            headers={"Content-Type": PROMETHEUS_CONTENT_TYPE},
        )

    @app.get("/download/{file_name}")
    def download_artifact(file_name: str):
        """下载 `.opus` 产物；其余后缀与路径穿越一律 404。"""
        try:
            path = artifacts.resolve_download_opus(file_name)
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
        try:
            name = artifacts.validate_strict_task_id(task_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid task_id")
        try:
            deleted = artifacts.delete_task_artifacts(name)
        except ArtifactActiveError:
            runtime.log_event("artifact_delete_conflict", task_id=name)
            raise HTTPException(status_code=409, detail="task is active")
        except ArtifactDeleteError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"failed to delete artifact {exc.file_name}",
            ) from exc
        if not deleted:
            runtime.log_event("artifact_delete_missing", task_id=name)
            raise HTTPException(status_code=404, detail="artifact not found")
        runtime.log_event("artifact_deleted", task_id=name, files=deleted)
        return {"task_id": name, "deleted": deleted}

    @app.get("/v1/audio/async/status/{task_id}")
    def check_tts_status(task_id: str):
        """提供给客户端轮询查询状态的接口"""
        return runtime.query_task(task_id)

    @app.post("/v1/audio/async/status/batch")
    def batch_check_status(body: dict):
        task_ids = body.get("task_ids", [])
        runtime.log_event("batch_status_lookup", count=len(task_ids), task_ids=task_ids)

        if not isinstance(task_ids, list):
            raise HTTPException(status_code=400, detail="task_ids must be a list")
        if len(task_ids) == 0:
            return {"results": []}

        return {"results": runtime.query_tasks(task_ids)}

    @app.post("/v1/audio/async/speech")
    async def proxy_start_tts(request: Request, task_id: str):
        try:
            raw_body = await request.body()
        except ClientDisconnect:
            # 客户端在请求体读完前断开（如上游 submit timeout 自动重试），
            # 任务未登记，重试会以同 task_id 重新提交；明确记日志而非 500 崩栈
            runtime.log_event(
                "submit_aborted",
                task_id=task_id,
                reason="client disconnected before body received",
            )
            raise HTTPException(
                status_code=499,
                detail="client disconnected before body received",
            )
        final_task_id = normalize_submit_task_id(task_id)
        if not final_task_id:
            raise HTTPException(
                status_code=400, detail="task_id is required and must be non-empty"
            )

        # 同 task_id 的重试/重复运行重置为 pending 并重新派发。任务状态只在内存。
        record = await runtime.executor.submit(final_task_id, raw_body)
        runtime.log_event(
            "task_submitted",
            task_id=final_task_id,
            status="pending",
            body_bytes=len(raw_body),
        )
        return {"task_id": record.task_id, "status": record.status}

    def _voice_error_response(status_code: int, code: str, message: str) -> JSONResponse:
        return JSONResponse(
            status_code=status_code,
            content={"error": {"message": message, "type": code, "code": code}},
        )

    def _voice_upstream_response(upstream: VoiceUpstreamResponse) -> Response:
        headers = {}
        if upstream.content_type:
            headers["Content-Type"] = upstream.content_type
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            headers=headers,
        )

    async def _run_voices_operation(
        operation: str, call: Callable[[], VoiceUpstreamResponse]
    ):
        loop = asyncio.get_running_loop()
        try:
            upstream = await loop.run_in_executor(runtime.thread_pool, call)
        except VoicesProxyTimeout:
            runtime.log_event("voices_upstream_timeout", operation=operation)
            return _voice_error_response(
                504, "upstream_timeout", "upstream voices service timed out"
            )
        except VoicesProxyConnectionError:
            runtime.log_event("voices_upstream_unavailable", operation=operation)
            return _voice_error_response(
                502, "upstream_unavailable", "upstream voices service is unavailable"
            )
        except InvalidVoiceName:
            runtime.log_event("voices_invalid_name", operation=operation)
            return _voice_error_response(
                400, "invalid_voice_name", "invalid voice name"
            )
        return _voice_upstream_response(upstream)

    @app.get("/v1/audio/voices")
    async def list_voices(request: Request):
        """透传上游音色列表请求与 query string。"""
        query = request.scope.get("query_string", b"").decode("latin-1")
        return await _run_voices_operation(
            "list", lambda: runtime.voices_proxy.list_voices(query)
        )

    @app.post("/v1/audio/voices")
    async def upload_voice(request: Request):
        """原样透传音色上传的 multipart 原始请求体与 Content-Type。"""
        try:
            raw_body = await request.body()
        except ClientDisconnect:
            runtime.log_event(
                "voices_upload_aborted",
                operation="upload",
                reason="client disconnected before body received",
            )
            raise HTTPException(
                status_code=499,
                detail="client disconnected before body received",
            )
        content_type = request.headers.get("content-type")
        return await _run_voices_operation(
            "upload",
            lambda: runtime.voices_proxy.upload_voice(raw_body, content_type),
        )

    @app.delete("/v1/audio/voices/{name}")
    async def delete_voice(name: str):
        """按路径段安全编码音色名后透传删除请求。"""
        return await _run_voices_operation(
            "delete", lambda: runtime.voices_proxy.delete_voice(name)
        )

    app.router.add_websocket_route(ws_endpoint.PATH, runtime.ws_endpoint.handle)
    app.state.runtime = runtime
    app.state.artifact_store = artifacts
    app.state.metrics_endpoint = metrics_endpoint
    app.state.proxy_start_tts = proxy_start_tts
    app.state.download_artifact = download_artifact
    app.state.delete_artifacts = delete_artifacts
    app.state.list_voices = list_voices
    app.state.upload_voice = upload_voice
    app.state.delete_voice = delete_voice
    return app


def bootstrap(log_sink: AsyncLineSink | None = None):
    """生产启动入口：启动期前置检查一次报完，不通过即打印并退出。"""
    sink = log_sink if log_sink is not None else AsyncLineSink()

    def emit(event: str, **payload) -> None:
        for line in format_event(event, payload, _now()):
            sink.write_line(line)

    try:
        env = load_server_env()
        problems: list[str] = []
        # 依赖锁比对读的是已装环境，故与配置校验分开调用、汇总报错：
        # 混进 load_server_env 会让该函数的单测依赖完整安装。
        check_lockfile(problems)
        try:
            import websockets  # noqa: F401  只用于确认依赖在位
        except ModuleNotFoundError:
            # WS 入口是长期接口，缺依赖时宁可启动失败，也不留「服务起来了但 WS 不可用」。
            problems.append("缺少 websockets 依赖，WS 入口无法提供；请执行 `uv sync --frozen`")
        if problems:
            raise StartupConfigError(problems)
    except StartupConfigError as config_error:
        for problem in config_error.problems:
            emit("startup_config_error", problem=problem)
        sink.close()
        sys.exit(1)

    for line in format_event("startup_config", {"config": env.describe()}, _now()):
        sink.write_line(line)
    return env, sink


def _configure_stdio() -> None:
    """生产入口的输出编码设置；不放在 import 期，避免导入模块就改写进程流。"""
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)


def build_production_app():
    """构造生产应用（供 `python main.py` 使用，不在 import 期执行）。"""
    _configure_stdio()
    env, sink = bootstrap()
    runtime = create_runtime(env, log_sink=sink)
    return create_app(runtime), env


__all__ = [
    "AppRuntime",
    "IDLE_HEARTBEAT_INTERVAL",
    "MAX_RERUN_ROUNDS",
    "SNAPSHOT_INTERVAL",
    "TASK_NOT_FOUND_RESULT",
    "bootstrap",
    "build_production_app",
    "create_app",
    "create_runtime",
]


if __name__ == "__main__":
    import uvicorn

    app, env = build_production_app()
    # 传 app 对象而非 "main:app"：避免本模块被二次导入，重复跑一遍启动检查
    # ws_max_size=None：帧大小不设上限，与网络层「体是任意字节」的约定一致。
    # ws_ping_interval=None：服务端不主动心跳，心跳由客户端发起。
    uvicorn.run(
        app,
        host=env.host,
        port=env.port,
        proxy_headers=True,
        ws_max_size=None,
        ws_ping_interval=None,
    )
