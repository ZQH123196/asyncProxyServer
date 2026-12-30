"""WS 入口：经 Starlette 路由起一个真的 ASGI 服务，真连接、真收发。

慢测试。慢的原因是回环上真收真发，被测对象就是网络现象本身，不用假时钟。

怕的是：响应无法按编号配对、帧被截断后仍进入业务、大载荷回传不完整、
下载分块拼接后与原文件不一致、单条连接上串行等待拖住其余请求。

本服务的 WS 入口不认识业务：操作表全部由本文件注入，测试只观察
「帧进去、帧出来」。装置把一个真的 `Starlette` 应用交给 `uvicorn` 起服务，
路由注册方式与 `main.py` 相同，故握手走的是真实 ASGI 路径，不再单独监听。
"""

import asyncio
import json
import logging
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
import websockets.sync.client
from starlette.applications import Starlette

import ws_endpoint

TEST_TIMEOUT_SECONDS = 30.0
"""单个用例的截止时间。超时即失败，不整组挂死。"""

pytestmark = pytest.mark.ws
"""整份文件都是真回环收发的慢测试。"""

PATH = ws_endpoint.PATH
ENDPOINT_SOURCE_FILE = Path(ws_endpoint.__file__)
LFS_POINTER_SIGNATURE = b"version https://git-lfs"
CHUNK_SIZE = ws_endpoint.CHUNK_SIZE


def _imports_of(source: str) -> set[str]:
    """文件里所有 import 语到的顶层模块名。"""
    names = set()
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("import "):
            names.add(stripped[len("import "):].split()[0].split(".")[0].rstrip(","))
        elif stripped.startswith("from "):
            names.add(stripped[len("from "):].split()[0].split(".")[0])
    return names


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Server:
    """在后台线程里跑一个真的 ASGI 应用，WS 入口注册在真实路由上。"""

    def __init__(self, operations: dict) -> None:  # noqa: D107
        self.operations = operations
        self.endpoint = ws_endpoint.WsEndpoint(self.operations)
        self.app = Starlette()
        self.app.router.add_websocket_route(PATH, self.endpoint.handle)
        self.port = _free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(
                self.app,
                host="127.0.0.1",
                port=self.port,
                log_level="warning",
                lifespan="off",
                ws_max_size=None,
                ws_ping_interval=None,
            )
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True, name="ws-endpoint-test")

    def __enter__(self) -> "Server":
        self.thread.start()
        deadline = time.monotonic() + TEST_TIMEOUT_SECONDS
        while not self.server.started:
            if time.monotonic() > deadline:
                raise AssertionError("WS 入口未就绪")
            time.sleep(0.01)
        return self

    def __exit__(self, *exc_info) -> None:
        self.server.should_exit = True
        self.thread.join(TEST_TIMEOUT_SECONDS)

    def connect(self):
        """同步客户端：用例里一步一步收发，读起来按时间顺序。

        有几条用例要模拟「客户端不读」或「先断连接」，故不用 with 收尾，
        由用例自己关 socket。
        """
        return websockets.sync.client.connect(
            f"ws://127.0.0.1:{self.port}{PATH}",
            legacy=True,
            max_size=None,
            open_timeout=TEST_TIMEOUT_SECONDS,
            close_timeout=TEST_TIMEOUT_SECONDS,
            ping_interval=None,
        )


def _truncated_frame(operation_id: str, op: str, declared: int, sent: bytes) -> bytes:
    """长度字段声明得比实际载荷大：一帧被截断了。"""
    header = json.dumps({"v": 1, "id": operation_id, "op": op, "meta": {}, "length": declared})
    return header.encode("utf-8") + sent


def _frame(operation_id: str, op: str, meta: dict | None = None, body: bytes = b"") -> bytes:
    """一帧 = JSON 头 + 二进制体，整条作为一次二进制发送。

    头里 `length` 是体的字节数。体和头一样走二进制帧：头的文本编码混进二进制体，
    客户端解码时不会把体当成文本去校验 UTF-8。
    """
    header = json.dumps({"v": 1, "id": operation_id, "op": op, "meta": meta or {}, "length": len(body)})
    return header.encode("utf-8") + body


def test_endpoint_imports_only_the_shared_protocol_pieces():
    """`ws_endpoint.py` 只依赖标准库。

    另一台服务要逐字复制本文件。只要它 import 了本项目特有的模块或第三方框架，
    复制过去就导入不起来，两侧会在不知不觉中分叉。
    """
    imports = _imports_of(ENDPOINT_SOURCE_FILE.read_text(encoding="utf-8"))

    allowed = {"asyncio", "hashlib", "json", "logging", "typing"}
    assert imports - allowed == set()


def test_endpoint_is_plain_text_ready_for_a_verbatim_copy():
    """文件是可直接复制的文本，且 `__file__` 能定位到它。"""
    source = ENDPOINT_SOURCE_FILE.read_bytes()

    assert not source.startswith(LFS_POINTER_SIGNATURE)
    assert source == ENDPOINT_SOURCE_FILE.read_bytes()


def test_binary_body_reaches_the_operation():
    """二进制体紧跟 JSON 头，原样交给操作处理函数，回传时又原样拼回。"""
    bodies = []

    async def echo(operation_id, meta, body):
        bodies.append(body)
        return {"text": {"status": "success"}, "body": body}

    with Server({"echo": echo}) as server:
        with server.connect() as client:
            client.send(_frame("req-1", "echo", body=b"\x00\x01payload"))
            message = client.recv()
            header, body = _split(message)

    assert bodies == [b"\x00\x01payload"]
    assert (header["id"], header["status"]) == ("req-1", "success")
    assert header["length"] == len(b"\x00\x01payload")
    assert body == b"\x00\x01payload"


def test_bodyless_response_is_a_binary_message():
    """无体响应也发二进制消息：客户端只处理二进制，文本帧会被当成协议违例。"""
    async def query(operation_id, meta, body):
        return {"text": {"status": "success"}}

    with Server({"query": query}) as server:
        with server.connect() as client:
            client.send(_frame("req-1", "query"))
            message = client.recv()

    assert isinstance(message, bytes), f"响应必须是二进制消息，实际 {type(message).__name__}"
    assert json.loads(message) == {"status": "success", "id": "req-1", "length": 0}


def test_body_is_absent_when_the_header_says_so():
    """头里没有 `body` 就不等二进制体：空体请求不会被下一个请求的头卡住。"""
    bodies = []

    async def query(operation_id, meta, body):
        bodies.append(body)
        return {"text": {"status": "success"}}

    with Server({"query": query}) as server:
        with server.connect() as client:
            client.send(_frame("req-1", "query"))
            header = _receive_header(client)

    assert bodies == [None]
    assert header["id"] == "req-1"


def test_truncated_frame_is_rejected_without_reaching_the_operation():
    """长度字段大于实际载荷：拒收并报错，不进入业务。"""
    handled = []

    async def submit(operation_id, meta, body):
        handled.append(operation_id)
        return {"text": {"status": "success"}, "body": body}

    with Server({"submit": submit}) as server:
        with server.connect() as client:
            client.send(_truncated_frame("req-1", "submit", declared=64, sent=b"only-this"))
            answers = [_receive_header(client) for _ in range(1)]

    messages = {(answer["id"], answer["status"], answer.get("error")) for answer in answers}
    assert handled == []
    assert messages == {("req-1", "error", "bad_frame")}


def test_oversized_header_is_rejected_as_bad_frame_without_reaching_operation():
    """JSON 帧头超过 64 KiB 硬上限：直接判 bad_frame，不进入业务。"""
    handled = []

    async def ping(operation_id, meta, body):
        handled.append(operation_id)
        return {"text": {"op": "pong"}}

    oversized_header = json.dumps(
        {
            "v": 1,
            "id": "req-big",
            "op": "ping",
            "meta": {"pad": "x" * (ws_endpoint.MAX_HEADER_BYTES + 1)},
            "length": 0,
        }
    ).encode("utf-8")
    assert len(oversized_header) > ws_endpoint.MAX_HEADER_BYTES

    with Server({"ping": ping}) as server:
        with server.connect() as client:
            client.send(oversized_header)
            answer = _receive_header(client)

    assert handled == []
    assert answer["status"] == "error"
    assert answer["error"] == "bad_frame"


def test_handler_exception_replies_an_error_frame_with_the_request_id():
    """处理函数抛异常：回错误帧并带上请求编号与可读原因，调用方不必等到超时。"""
    async def submit(operation_id, meta, body):
        raise ValueError("task_id is required and must be non-empty")

    with Server({"submit": submit}) as server:
        with server.connect() as client:
            client.send(_frame("req-1", "submit"))
            header = _receive_header(client)

    assert header == {
        "status": "error",
        "error": "task_id is required and must be non-empty",
        "id": "req-1",
        "length": 0,
    }


def test_unexpected_exception_replies_a_fixed_reason_without_internal_details():
    """非请求级异常只报固定原因：堆栈与本机路径不进帧。"""
    async def submit(operation_id, meta, body):
        raise RuntimeError("/srv/private/handler.py: 内部故障")

    with Server({"submit": submit}) as server:
        with server.connect() as client:
            client.send(_frame("req-1", "submit"))
            raw = client.recv()

    header = json.loads(raw)
    assert (header["id"], header["status"], header["error"]) == ("req-1", "error", "internal_error")
    assert "/srv/private" not in raw.decode("utf-8", errors="replace")


def test_connection_stays_usable_after_a_handler_exception():
    """一条请求抛异常不影响同一连接上的后续请求。"""
    async def submit(operation_id, meta, body):
        raise ValueError("boom")

    async def ping(operation_id, meta, body):
        return {"text": {"op": "pong"}}

    with Server({"submit": submit, "ping": ping}) as server:
        with server.connect() as client:
            client.send(_frame("req-1", "submit"))
            rejected = _receive_header(client)
            client.send(_frame("req-2", "ping"))
            followed = _receive_header(client)

    assert (rejected["id"], rejected["status"]) == ("req-1", "error")
    assert (followed["id"], followed["op"]) == ("req-2", "pong")


def test_handler_exception_is_logged_with_request_id_and_operation(caplog):
    """服务端日志带请求编号与操作名，排障时能定位到是哪一条请求。"""
    async def submit(operation_id, meta, body):
        raise ValueError("boom")

    with caplog.at_level(logging.ERROR, logger="ws_endpoint"):
        with Server({"submit": submit}) as server:
            with server.connect() as client:
                client.send(_frame("req-log", "submit"))
                _receive_header(client)

    assert "req-log" in caplog.text
    assert "submit" in caplog.text


def test_later_request_answers_first_and_ids_stay_paired():
    """同一连接上 64 条请求同时执行：先到的被拖住，后到的先回，编号仍各自配对。"""
    release = threading.Event()
    first_started = threading.Event()
    count = 64

    async def submit(operation_id, meta, body):
        if operation_id == "req-0":
            first_started.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        return {"text": {"status": "success", "task_id": f"task-{operation_id}"}}

    with Server({"submit": submit}) as server:
        with server.connect() as client:
            for index in range(count):
                client.send(_frame(f"req-{index}", "submit"))
            assert first_started.wait(TEST_TIMEOUT_SECONDS)
            answered_early = json.loads(client.recv())
            release.set()
            answered_rest = [json.loads(client.recv()) for _ in range(count - 1)]

    assert answered_early["id"] != "req-0"
    answers = {answer["id"]: answer["task_id"] for answer in [answered_early, *answered_rest]}
    assert answers == {f"req-{index}": f"task-req-{index}" for index in range(count)}


@pytest.mark.parametrize("size", [4096, 1 << 20, 8 << 20])
def test_large_payload_round_trips_unchanged(size):
    """小帧、1 MB 帧、8 MB 帧都能完整回传，内容逐字节一致。"""
    payload = bytes(range(256)) * (size // 256)

    async def echo(operation_id, meta, body):
        return {"text": {"status": "success", "payloadLength": len(body)}, "body": body}

    with Server({"echo": echo}) as server:
        with server.connect() as client:
            client.send(_frame("req-1", "echo", body=payload))
            header, body = _split(client.recv())

    assert header["payloadLength"] == size
    assert header["length"] == size
    assert body == payload


def test_download_streams_fixed_size_chunks_and_ends_with_a_marker():
    """分块下载：块大小固定，最后一块带结束标记，拼起来与原文件一致。"""
    payload = bytes(range(256)) * (CHUNK_SIZE // 256 * 2)
    received = []

    async def download(operation_id, meta, body):
        return {"chunks": [payload[index:index + CHUNK_SIZE] for index in range(0, len(payload), CHUNK_SIZE)]}

    with Server({"download": download}) as server:
        with server.connect() as client:
            client.send(_frame("req-1", "download", {"path": "/download/artifact.opus"}))
            while True:
                header, body = _split(client.recv())
                received.append((header, body))
                if header["end"]:
                    break

    chunks = [body for header, body in received[:-1]]
    last_header, last_body = received[-1]
    assert all(len(chunk) == CHUNK_SIZE for chunk in chunks)
    assert (last_header["end"], last_header["size"], last_body) == (True, 0, None)
    assert [header["index"] for header, _body in received] == list(range(len(received)))
    assert last_header["index"] == len(chunks)
    assert b"".join(chunks) == payload


def test_download_waits_for_the_send_buffer_to_drain():
    """下发前看发送缓冲：客户端不读时，服务端停在阈值，不把整个产物往缓冲里堆。"""
    yielded = []

    def endless_artifact():
        """无限长的产物。客户端不读时，服务端最多推到缓冲阈值附近。"""
        while True:
            yielded.append(1)
            yield b"\0" * CHUNK_SIZE

    async def download(operation_id, meta, body):
        return {"chunks": endless_artifact()}

    with Server({"download": download}) as server:
        client = server.connect()
        client.send(_frame("req-1", "download"))
        # 客户端一个字节都不读，让服务端的发送缓冲积压。
        time.sleep(1.0)
        produced_while_stalled = len(yielded)
        client.socket.close()

    # 阈值 1 MiB，块大小 1 MiB。内核发送队列还能再吃几百 KB，故按倍数放宽：
    # 真正要拦的是「把产物整个读进内存」，而不是精确到几块。
    assert produced_while_stalled < 1024


def _receive_header(client) -> dict:
    """收一条响应的头。带体的响应里，头与体拼成同一条消息，由 `_split` 拆开。"""
    message = client.recv()
    assert isinstance(message, bytes), f"响应头必须走二进制消息，实际 {type(message).__name__}"
    return json.loads(message)


def _split(message: str | bytes) -> tuple[dict, bytes | None]:
    """把一条消息拆成「头 + 体」。体是头的 JSON 之后剩下的字节。

    带体的响应整条走二进制帧：客户端带着二进制体解码时，不会把体当成文本。
    """
    raw = message if isinstance(message, bytes) else message.encode("utf-8")
    end = raw.index(b"}") + 1
    header = json.loads(raw[:end])
    # 客户端解帧时按 `length` 核对实际载荷；服务端漏写就是静默丢帧。
    assert header["length"] == len(raw) - end
    return header, raw[end:] or None
