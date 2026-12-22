"""WS 入口挂进 `main`：操作集、启动期依赖检查、真实请求往返。

`main` 的导入会填充配置缓存、接管日志，副作用不可逆。故碰 `main` 的用例一律
起子进程跑，不去污染同进程的其他用例。
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = [pytest.mark.ws, pytest.mark.main_subprocess]

PROJECT_ROOT = Path(__file__).resolve().parent.parent

STARTUP_VARIABLES = (
    "HOST",
    "PORT",
    "SGLANG_URL",
    "SGLANG_TIMEOUT_SECONDS",
    "SGLANG_MAX_ATTEMPTS",
    "ZONOS3_URL",
    "ZONOS3_TIMEOUT_SECONDS",
    "ZONOS3_CONCURRENCY",
    "ZONOS3_MAX_ATTEMPTS",
    "WIN_AI_URL",
    "MING_URL",
    "MING_TIMEOUT_SECONDS",
    "MING_CONCURRENCY",
    "MING_POLL_INTERVAL_SECONDS",
    "MING_MAX_ATTEMPTS",
    "AUDIO_DIR",
    "DISK_USAGE_START",
    "DISK_USAGE_LIMIT",
    "DISK_USAGE_CRITICAL",
    "RETENTION_FLOOR_SECONDS",
    "RETENTION_MAX_SECONDS",
    "SUCCESS_TTL_SECONDS",
    "MAX_CONCURRENT_TASKS",
    "ENCODE_CONCURRENCY",
    "OPUS_COMPRESSION_LEVEL",
)
"""`main` 启动期会读的变量。子进程只按本文件给的值启动它们。

别的用例改完 `os.environ` 未必还原干净，继承过来会让 `main` 带着别人的配置启动，
甚至直接拒绝启动。测启动检查的用例必须自己掌握这些值。
"""


def _run_in_child(body: str, audio_dir: Path) -> subprocess.CompletedProcess:
    """在子进程里跑一段用 `main` 的代码，返回它的输出。

    子进程沿用父进程的 sys.path：本项目的依赖装在跑测试的那套环境里。
    以 `-c` 下发脚本，故 `sys.path[0]` 是当前工作目录（项目根），模块可直接导入。
    """
    inherited = {
        name: value
        for name, value in os.environ.items()
        if "PYTEST" not in name and name not in STARTUP_VARIABLES
    }
    environment = dict(
        inherited,
        AUDIO_DIR=str(audio_dir),
        SGLANG_URL="http://127.0.0.1:1/v1/audio/speech",
    )
    # 先清掉首行空行再 dedent：首行为空时 dedent 找不到公共缩进，脚本会带着缩进下发。
    script = textwrap.dedent(body.strip("\n"))
    if os.environ.get("WS_SHOW_CHILD"):
        print(script)
    return subprocess.run(
        [sys.executable, "-u", "-c", script],
        cwd=PROJECT_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_main_registers_the_websocket_route(tmp_path):
    """WS 路由挂在同一个 HTTP 应用的 `/ws` 上，不开第二个端口。"""
    result = _run_in_child(
        """
        import main
        routes = {getattr(route, "path", None) for route in main.app.routes}
        print(sorted(path for path in routes if path))
        """,
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert "'/ws'" in result.stdout


def test_startup_fails_when_the_websocket_client_is_missing(tmp_path):
    """缺 websockets 时启动即失败，不留「服务起来了但 WS 不可用」。"""
    result = _run_in_child(
        """
        import sys
        sys.modules["websockets"] = None
        import main
        """,
        tmp_path,
    )

    assert result.returncode != 0


def test_submit_then_query_over_a_real_connection(tmp_path):
    """WS 上提交拿任务号，WS 上查得到终态与结果，全程走 main 装配的操作集。"""
    result = _run_in_child(
        """
        import json, threading, time
        import main, uvicorn, websockets.sync.client

        async def fake_task(task_id, raw_body):
            return f"/download/{task_id}.opus"

        main._TASKS_EXECUTOR._run = fake_task

        def _header_of(raw):
            # 头结束的位置：从左往右数括号深度，回到零处即头尾。
            depth, inside_string = 0, False
            for index, byte in enumerate(raw):
                if inside_string:
                    inside_string = byte != 0x22
                elif byte == 0x22:
                    inside_string = True
                elif byte == 0x7B:
                    depth += 1
                elif byte == 0x7D:
                    depth -= 1
                    if depth == 0:
                        return json.loads(raw[:index + 1])

        # 起真的 app：路由、握手、帧都由 ASGI 服务器处理，不经单独监听的入口。
        server = uvicorn.Server(uvicorn.Config(
            main.app, host="127.0.0.1", port=47101, log_level="warning", lifespan="off",
            ws_max_size=None, ws_ping_interval=None))
        threading.Thread(target=server.run, daemon=True).start()
        for _ in range(3000):
            if server.started:
                break
            time.sleep(0.01)
        assert server.started, "uvicorn 未在 30 秒内就绪"

        def call(client, op, meta, body=b""):
            header = json.dumps({"v": 1, "id": op, "op": op, "meta": meta, "length": len(body)})
            client.send(header.encode() + body)
            message = client.recv()
            raw = message if isinstance(message, bytes) else message.encode()
            return raw, _header_of(raw)

        try:
            with websockets.sync.client.connect("ws://127.0.0.1:47101/ws", max_size=None, ping_interval=None) as client:
                submitted = call(client, "submit", {"task_id": "t-1"}, b'{"input": "hi"}')
                # 等任务到终态再查：查询不看时序，只看最终状态与结果。
                for _ in range(200):
                    queried = call(client, "query", {"task_id": "t-1"})
                    if queried[1]["status"] == "success":
                        break
                    time.sleep(0.01)
        finally:
            server.should_exit = True
        print(json.dumps({"submitted": submitted[1], "queried": queried[1]}))
        """,
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    answer = json.loads(result.stdout.strip().splitlines()[-1])
    assert answer["submitted"] == {"task_id": "t-1", "status": "pending", "id": "submit", "length": 0}
    assert answer["queried"] == {
        "id": "query",
        "task_id": "t-1",
        "status": "success",
        "result": "/download/t-1.opus",
        "error": None,
        "error_code": None,
        "length": 0,
    }


def test_download_reads_a_percent_encoded_chinese_artifact(tmp_path):
    """下载按 `meta.path` 取产物；URL 里的中文百分号编码能解码到盘上文件名。"""
    payload = b"\x00\x01opus-bytes"
    (tmp_path / "中文.opus").write_bytes(payload)
    result = _run_in_child(
        """
        import json, threading, time
        import main, uvicorn, websockets.sync.client

        def _split(raw):
            raw = raw if isinstance(raw, bytes) else raw.encode()
            depth, inside_string = 0, False
            for index, byte in enumerate(raw):
                if inside_string:
                    inside_string = byte != 0x22
                elif byte == 0x22:
                    inside_string = True
                elif byte == 0x7B:
                    depth += 1
                elif byte == 0x7D:
                    depth -= 1
                    if depth == 0:
                        return json.loads(raw[:index + 1]), raw[index + 1:]

        server = uvicorn.Server(uvicorn.Config(
            main.app, host="127.0.0.1", port=47102, log_level="warning", lifespan="off",
            ws_max_size=None, ws_ping_interval=None))
        threading.Thread(target=server.run, daemon=True).start()
        for _ in range(3000):
            if server.started:
                break
            time.sleep(0.01)
        assert server.started, "uvicorn 未在 30 秒内就绪"

        chunks = []
        try:
            with websockets.sync.client.connect("ws://127.0.0.1:47102/ws", max_size=None, ping_interval=None) as client:
                header = json.dumps({
                    "v": 1,
                    "id": "req-download",
                    "op": "download",
                    "meta": {"path": "/download/%E4%B8%AD%E6%96%87.opus"},
                    "length": 0,
                })
                client.send(header.encode())
                while True:
                    frame_header, chunk = _split(client.recv())
                    chunks.append(chunk)
                    if frame_header["end"]:
                        break
        finally:
            server.should_exit = True
        print(json.dumps({"bytes": b"".join(chunks).hex(), "end": frame_header["end"]}))
        """,
        tmp_path,
    )

    assert result.returncode == 0, result.stderr
    answer = json.loads(result.stdout.strip().splitlines()[-1])
    assert answer == {"bytes": payload.hex(), "end": True}
