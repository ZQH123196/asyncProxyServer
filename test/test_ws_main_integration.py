"""WS 入口挂进 `main`：进程内隔离构造 runtime 与 app，走真实 ASGI 往返。

`main` 导入期不再有副作用；每个用例用独立 `tmp_path` 构造 `create_runtime` 与
`create_app`，进程内运行真实 ASGI 服务，不再启动 Python 子进程。
"""

import asyncio
import json
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
import websockets.sync.client

import main
from tts_backends import TtsBackendError

pytestmark = [pytest.mark.ws]

TEST_TIMEOUT_SECONDS = 30.0


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _InProcessServer:
    """在后台线程里跑给定 ASGI app，并按需启用 lifespan。"""

    def __init__(self, app, *, lifespan: str = "off") -> None:
        self.app = app
        self.port = _free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=self.port,
                log_level="warning",
                lifespan=lifespan,
                ws_max_size=None,
                ws_ping_interval=None,
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True, name="ws-main-test")

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + TEST_TIMEOUT_SECONDS
        while not self.server.started:
            if time.monotonic() > deadline:
                raise AssertionError("ASGI 服务未在超时内就绪")
            time.sleep(0.01)
        return self

    def __exit__(self, *exc_info):
        self.server.should_exit = True
        self.thread.join(TEST_TIMEOUT_SECONDS)


def _frame(operation_id: str, op: str, meta: dict | None = None, body: bytes = b"") -> bytes:
    header = json.dumps({"v": 1, "id": operation_id, "op": op, "meta": meta or {}, "length": len(body)})
    return header.encode() + body


def _split(raw: bytes) -> tuple[dict, bytes]:
    depth, inside_string, escaped = 0, False, False
    for index, byte in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if inside_string:
            if byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                inside_string = False
        elif byte == 0x22:
            inside_string = True
        elif byte == 0x7B:
            depth += 1
        elif byte == 0x7D:
            depth -= 1
            if depth == 0:
                return json.loads(raw[: index + 1]), raw[index + 1 :]
    raise AssertionError("响应帧头不完整")


def _call(client, op: str, meta: dict, body: bytes = b"") -> tuple[bytes, dict, bytes]:
    client.send(_frame(op, op, meta, body))
    message = client.recv()
    raw = message if isinstance(message, bytes) else message.encode()
    header, rest = _split(raw)
    return raw, header, rest


def test_main_registers_the_websocket_route(isolated_runtime):
    """WS 路由挂在同一个 HTTP 应用的 `/ws` 上，不开第二个端口。"""
    routes = {
        getattr(route, "path", None) for route in isolated_runtime.app.routes
    }
    assert "/ws" in routes


def test_startup_fails_when_the_websocket_client_is_missing(isolated_runtime, monkeypatch, tmp_path):
    """缺 websockets 时 bootstrap 立即以退出码 1 终止并输出 startup_config_error。"""
    import sys

    monkeypatch.setattr(main, "load_server_env", lambda: isolated_runtime.env)
    monkeypatch.setattr(main, "check_lockfile", lambda problems: None)
    monkeypatch.setitem(sys.modules, "websockets", None)

    sink = isolated_runtime.sink
    with pytest.raises(SystemExit) as exc:
        main.bootstrap(log_sink=sink)

    assert exc.value.code == 1
    assert any("startup_config_error" in line for line in sink.lines)


def test_submit_then_query_over_a_real_connection(isolated_runtime, monkeypatch):
    """WS 上提交拿任务号，WS 上查得到终态与结果，全程经进程内 runtime 的装配操作集。"""

    async def fake_task(task_id, raw_body):
        return f"/download/{task_id}.opus"

    monkeypatch.setattr(isolated_runtime.runtime.mutex_runner, "run_blocking", lambda tid, body: f"/download/{tid}.opus")

    with _InProcessServer(isolated_runtime.app) as server:
        with websockets.sync.client.connect(
            f"ws://127.0.0.1:{server.port}/ws",
            max_size=None,
            ping_interval=None,
            open_timeout=TEST_TIMEOUT_SECONDS,
        ) as client:
            _, submitted, _ = _call(client, "submit", {"task_id": "t-1"}, b'{"input": "hi"}')
            for _ in range(200):
                _, queried, _ = _call(client, "query", {"task_id": "t-1"})
                if queried["status"] == "success":
                    break
                time.sleep(0.01)

    assert submitted == {"task_id": "t-1", "status": "pending", "id": "submit", "length": 0}
    assert queried == {
        "id": "query",
        "task_id": "t-1",
        "status": "success",
        "result": "/download/t-1.opus",
        "error": None,
        "error_code": None,
        "length": 0,
    }


def test_download_reads_a_percent_encoded_chinese_artifact(isolated_runtime):
    """下载按 `meta.path` 取产物；URL 里的中文百分号编码能解码到盘上文件名。"""
    payload = b"\x00\x01opus-bytes"
    audio_dir = Path(isolated_runtime.runtime.artifact_store.audio_dir)
    (audio_dir / "中文.opus").write_bytes(payload)

    with _InProcessServer(isolated_runtime.app) as server:
        with websockets.sync.client.connect(
            f"ws://127.0.0.1:{server.port}/ws",
            max_size=None,
            ping_interval=None,
            open_timeout=TEST_TIMEOUT_SECONDS,
        ) as client:
            client.send(
                _frame(
                    "req-download",
                    "download",
                    {"path": "/download/%E4%B8%AD%E6%96%87.opus"},
                )
            )
            chunks = []
            while True:
                raw = client.recv()
                raw = raw if isinstance(raw, bytes) else raw.encode()
                frame_header, chunk = _split(raw)
                chunks.append(chunk)
                if frame_header["end"]:
                    break

    assert b"".join(chunks) == payload
    assert frame_header["end"] is True


def test_ws_delete_removes_task_artifacts(isolated_runtime):
    audio_dir = Path(isolated_runtime.runtime.artifact_store.audio_dir)
    (audio_dir / "t-ws.wav").write_bytes(b"RIFF")
    (audio_dir / "t-ws.opus").write_bytes(b"OggS")
    (audio_dir / "t-ws.txt").write_text("hi", encoding="utf-8")

    with _InProcessServer(isolated_runtime.app) as server:
        with websockets.sync.client.connect(
            f"ws://127.0.0.1:{server.port}/ws",
            max_size=None,
            ping_interval=None,
            open_timeout=TEST_TIMEOUT_SECONDS,
        ) as client:
            _, header, _ = _call(client, "delete", {"task_id": "t-ws"})

    assert header == {
        "id": "delete",
        "task_id": "t-ws",
        "deleted": ["t-ws.wav", "t-ws.opus", "t-ws.txt"],
        "length": 0,
    }
    assert not (audio_dir / "t-ws.wav").exists()
    assert not (audio_dir / "t-ws.opus").exists()
    assert not (audio_dir / "t-ws.txt").exists()


def test_ws_delete_missing_artifacts_replies_not_found_error(isolated_runtime):
    with _InProcessServer(isolated_runtime.app) as server:
        with websockets.sync.client.connect(
            f"ws://127.0.0.1:{server.port}/ws",
            max_size=None,
            ping_interval=None,
            open_timeout=TEST_TIMEOUT_SECONDS,
        ) as client:
            _, header, _ = _call(client, "delete", {"task_id": "t-missing"})

    assert header["status"] == "error"
    assert "404" in header["error"]


def test_ws_delete_rejects_active_task_with_409_and_keeps_files(isolated_runtime):
    runtime = isolated_runtime.runtime
    audio_dir = Path(runtime.artifact_store.audio_dir)
    artifact = audio_dir / "t-active.opus"
    artifact.write_bytes(b"OggS")
    runtime.tasks.submit("t-active", b"{}")
    runtime.tasks.mark_running("t-active")

    with _InProcessServer(isolated_runtime.app) as server:
        with websockets.sync.client.connect(
            f"ws://127.0.0.1:{server.port}/ws",
            max_size=None,
            ping_interval=None,
            open_timeout=TEST_TIMEOUT_SECONDS,
        ) as client:
            _, header, _ = _call(client, "delete", {"task_id": "t-active"})

    assert header["status"] == "error"
    assert "409" in header["error"]
    assert artifact.exists()


def test_submit_through_http_succeeds_and_writes_artifact(isolated_runtime, monkeypatch):
    """进程内 create_app 的 HTTP 路由与同一 runtime 绑定：提交后任务表记录 pending。"""
    runtime = isolated_runtime.runtime
    seen = []

    async def fake_execute(task_id, raw_body):
        seen.append((task_id, raw_body))
        return "unused"

    from executor import Executor

    monkeypatch.setattr(runtime, "executor", Executor(runtime.tasks, fake_execute))

    class _FakeRequest:
        async def body(self):
            return b'{"input": "hello"}'

    async def scenario():
        response = await isolated_runtime.app.state.proxy_start_tts(_FakeRequest(), "t-http")
        await runtime.executor.drain()
        return response

    response = asyncio.run(scenario())

    assert response == {"task_id": "t-http", "status": "pending"}
    assert seen == [("t-http", b'{"input": "hello"}')]


def test_failed_task_through_ws_reports_error_code(isolated_runtime, monkeypatch):
    """WS 上查询失败任务能拿到结构化 error_code，验证执行器与管线错误分类贯通。"""
    runtime = isolated_runtime.runtime

    def boom(task_id, raw_body):
        raise TtsBackendError("upstream timeout", "tts_upstream_timeout")

    monkeypatch.setattr(runtime.mutex_runner, "run_blocking", boom)

    with _InProcessServer(isolated_runtime.app) as server:
        with websockets.sync.client.connect(
            f"ws://127.0.0.1:{server.port}/ws",
            max_size=None,
            ping_interval=None,
            open_timeout=TEST_TIMEOUT_SECONDS,
        ) as client:
            _call(client, "submit", {"task_id": "t-fail"}, b'{"input": "hi"}')
            for _ in range(200):
                _, queried, _ = _call(client, "query", {"task_id": "t-fail"})
                if queried["status"] in ("success", "failed"):
                    break
                time.sleep(0.01)

    assert queried["status"] == "failed"
    assert queried["error_code"] == "tts_upstream_timeout"
