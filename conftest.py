"""测试公共夹具：项目根路径与进程内独立 runtime。

- 把项目根补进 `sys.path`，让 `pytest`、`uv run pytest` 与 `python -m pytest`
  在任意 cwd 下都能导入平铺模块。
- `isolated_runtime`：每个用例用独立 `tmp_path` 构造 `AppRuntime` 与
  `create_app(runtime)`，进程内隔离，不共享目录、不污染全局环境变量。
- `isolated_main`：薄代理，把旧测试对 `main` 模块级符号的引用转发到当前用例
  runtime 与 app 上，供既有单测平滑迁移。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

_PROJECT_ROOT = str(Path(__file__).resolve().parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from env_config import ServerEnv  # noqa: E402
from retention import RetentionPolicy  # noqa: E402


class _CapturingSink:
    """进程内测试用日志 sink：只收集行，不起后台线程。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def write_line(self, line: str) -> None:
        self.lines.append(line)

    def close(self) -> None:
        pass


def _server_env(tmp_path: Path) -> ServerEnv:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    return ServerEnv(
        host="127.0.0.1",
        port=6006,
        sglang_url="http://127.0.0.1:1/v1/audio/speech",
        sglang_timeout_seconds=60,
        sglang_max_attempts=3,
        audio_dir=str(audio_dir),
        retention=RetentionPolicy(
            start=0.80,
            limit=0.90,
            critical=0.95,
            floor_seconds=300,
            max_seconds=1800,
            success_ttl_seconds=3600,
        ),
        max_concurrent_tasks=256,
        encode_concurrency=4,
        opus_compression_level=5,
    )


@dataclass
class IsolatedRuntime:
    runtime: object
    app: object
    env: ServerEnv
    sink: _CapturingSink


@pytest.fixture()
def isolated_runtime(tmp_path):
    """进程内独立 runtime + app：独立 tmp 目录、独立任务表、无导入期副作用。"""
    import main

    env = _server_env(tmp_path)
    sink = _CapturingSink()
    runtime = main.create_runtime(env, log_sink=sink)
    app = main.create_app(runtime)
    yield IsolatedRuntime(runtime=runtime, app=app, env=env, sink=sink)
    runtime.close()


class _MainProxy:
    """旧测试对 `main` 模块符号的访问转发到当前用例 runtime / app。

    属性仅在读取时绑定，因此 monkeypatch 替换 `main._TTS_BACKEND` 之类的符号
    会落到本对象上；测试里直接调用的入口（如 `_run_tts_task`）也一并暴露。
    """

    def __init__(self, isolated: IsolatedRuntime) -> None:
        runtime = isolated.runtime
        env = isolated.env
        from fastapi import HTTPException

        self._runtime = runtime
        self._isolated = isolated
        self.app = isolated.app
        self.HTTPException = HTTPException
        self.AUDIO_DIR = env.audio_dir
        self.SERVER_ENV = env
        self.MAX_CONCURRENT_TASKS = env.max_concurrent_tasks
        self.ENCODE_CONCURRENCY = env.encode_concurrency
        self.OPUS_COMPRESSION_LEVEL = env.opus_compression_level
        self._LOG_SINK = isolated.sink
        self._TASKS = runtime.tasks
        self._TASKS_EXECUTOR = runtime.executor
        self._ARTIFACTS = runtime.artifact_store
        self._MUTEX = runtime.mutex_runner
        self._TTS_BACKEND = runtime.tts_pipeline._backend
        self._TASK_EXECUTOR = runtime.thread_pool

    # --- 查询 ----------------------------------------------------------
    def _query_task(self, task_id: str) -> dict:
        return self._runtime.query_task(task_id)

    def _query_tasks(self, task_ids: list[str]) -> list[dict]:
        return self._runtime.query_tasks(task_ids)

    # --- 执行入口 ------------------------------------------------------
    async def hard_tts_work(self, task_id: str, raw_body: bytes) -> str | None:
        return await self._runtime.hard_tts_work(task_id, raw_body)

    def _hard_tts_work_blocking(self, task_id: str, raw_body: bytes) -> str | None:
        return self._MUTEX.run_blocking(task_id, raw_body)

    def _run_tts_task(self, task_id: str, raw_body: bytes) -> str:
        return self._runtime.tts_pipeline.execute(task_id, raw_body)

    def _validate_tts_audio_quality(
        self, wav_path: str, text: str, ceiling_sec: float | None = None
    ) -> dict:
        from tts_quality import assess_wav_file

        return assess_wav_file(wav_path, text, ceiling_sec=ceiling_sec)

    # --- 产物与清理 ----------------------------------------------------
    def _artifact_path(self, path: Path) -> Path:
        return self._ARTIFACTS.resolve_download_path(path)

    def _download_path(self, file_name: str) -> Path:
        return self._ARTIFACTS.resolve_download_opus(file_name)

    def _cleanup_once(self) -> float:
        return self._ARTIFACTS.cleanup_once()

    def delete_artifacts(self, task_id: str):
        return self._isolated.app.state.delete_artifacts(task_id)

    def download_artifact(self, file_name: str):
        return self._isolated.app.state.download_artifact(file_name)

    async def proxy_start_tts(self, request, task_id: str):
        return await self._isolated.app.state.proxy_start_tts(request, task_id)


@pytest.fixture()
def isolated_main(isolated_runtime) -> _MainProxy:
    """兼容旧测试的 `main` 视图，绑定到当前用例独享的 runtime。"""
    return _MainProxy(isolated_runtime)
