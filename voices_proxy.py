"""音色管理接口 HTTP 透传层：原样代理上游 `/v1/audio/voices`。

上游 sglang-omni 提供持久化音色管理接口（列表 / 上传 / 删除）；本层只做
普通 HTTP 透明转发，不解析 multipart、不重编解码音频、不把音频落盘或写日志。
上游异常统一转换为稳定的超时 / 连接错误，由 HTTP 路由映射为 504 / 502
结构化 JSON，避免 requests 内部异常泄漏成裸 500。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote

import requests

from env_config import derive_sglang_base_url
from tts_backends import build_pooled_session

VOICES_PATH = "/v1/audio/voices"
"""上游音色管理路由前缀（拼在 SGLANG_BASE_URL 后）。"""

DEFAULT_CONNECT_TIMEOUT_SECONDS = 10
DEFAULT_READ_TIMEOUT_SECONDS = 60
DEFAULT_UPLOAD_READ_TIMEOUT_SECONDS = 300
"""连接 / 读取超时（秒）：上传体最大可达数十 MiB，读取单独放宽。"""


class VoicesProxyError(RuntimeError):
    """音色透传上游异常的基类。"""


class InvalidVoiceName(ValueError):
    """音色名会被 URL 路径归一化或无法安全编码时抛出的客户端输入错误。"""


class VoicesProxyTimeout(VoicesProxyError):
    """上游音色接口超时。"""


class VoicesProxyConnectionError(VoicesProxyError):
    """上游音色接口连接失败或其它请求异常。"""


@dataclass(frozen=True)
class VoiceUpstreamResponse:
    """上游响应的最小透传视图：状态码、原始响应体与 Content-Type。"""

    status_code: int
    content: bytes
    content_type: str | None = None


def validate_voice_name(name: str) -> None:
    """拒绝会被路径归一化或解码后沦为 `.` / `..` 路径段的音色名。

    requests/urllib3 在发送前会对路径做点段归一化，且部分服务端会再次
    percent-decode 路径；因此含 `.` / `..` 段（包括经一层或多层解码后）
    的名字不能靠编码绕过，必须在转发前明确拒绝。
    """
    if not name:
        raise InvalidVoiceName("voice name must be non-empty")
    seen: set[str] = set()
    current = name
    while current not in seen:
        seen.add(current)
        segments = current.replace("\\", "/").split("/")
        if any(segment in (".", "..") for segment in segments):
            raise InvalidVoiceName("voice name must not contain dot path segments")
        decoded = unquote(current)
        if decoded == current:
            return
        current = decoded
    raise InvalidVoiceName("invalid voice name")


def encode_voice_name(name: str) -> str:
    """校验并编码为单个 URL 路径段；不改变合法名（如 `v-abc.def`）的字符。

    合法名按 `quote(name, safe="")` 仅编码 `/`、空格、非 ASCII 等特殊字符，
    保证出站 request-target 始终停留在 `/v1/audio/voices/` 前缀下；
    会被路径归一化的 `.` / `..` 路径段直接拒绝，不发起上游请求。
    """
    validate_voice_name(name)
    return quote(name, safe="")


def _to_upstream_response(response: Any) -> VoiceUpstreamResponse:
    headers = getattr(response, "headers", None)
    content_type = None
    if headers is not None:
        getter = getattr(headers, "get", None)
        if callable(getter):
            content_type = getter("Content-Type") or getter("content-type")
    content = getattr(response, "content", b"")
    if content is None:
        content = b""
    return VoiceUpstreamResponse(
        status_code=int(getattr(response, "status_code", 0)),
        content=content,
        content_type=content_type,
    )


@dataclass
class VoicesProxy:
    """复用共享 `requests.Session` 透传上游音色管理接口。"""

    base_url: str
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    read_timeout_seconds: float = DEFAULT_READ_TIMEOUT_SECONDS
    upload_read_timeout_seconds: float = DEFAULT_UPLOAD_READ_TIMEOUT_SECONDS
    http: Any = field(default_factory=build_pooled_session, repr=False, compare=False)

    def __post_init__(self) -> None:
        # 末尾斜杠归一化，保证拼接 `/v1/audio/voices` 不会出现双斜杠。
        self.base_url = self.base_url.rstrip("/")

    def _voices_url(self, suffix: str = "") -> str:
        return f"{self.base_url}{VOICES_PATH}{suffix}"

    def _send(self, method: str, url: str, *, timeout: Any, **kwargs) -> Any:
        sender = getattr(self.http, method)
        try:
            return sender(url, timeout=timeout, allow_redirects=False, **kwargs)
        except requests.Timeout as exc:
            raise VoicesProxyTimeout("上游音色接口请求超时") from exc
        except requests.RequestException as exc:
            raise VoicesProxyConnectionError("上游音色接口请求失败") from exc

    def list_voices(self, query: str = "") -> VoiceUpstreamResponse:
        """`GET /v1/audio/voices`：原样透传 query string。"""
        url = self._voices_url(f"?{query}" if query else "")
        response = self._send(
            "get",
            url,
            timeout=(self.connect_timeout_seconds, self.read_timeout_seconds),
        )
        return _to_upstream_response(response)

    def upload_voice(
        self, raw_body: bytes, content_type: str | None = None
    ) -> VoiceUpstreamResponse:
        """`POST /v1/audio/voices`：原样转发原始请求体与 Content-Type。"""
        headers: dict[str, str] = {}
        if content_type:
            headers["Content-Type"] = content_type
        response = self._send(
            "post",
            self._voices_url(),
            data=raw_body,
            headers=headers,
            timeout=(self.connect_timeout_seconds, self.upload_read_timeout_seconds),
        )
        return _to_upstream_response(response)

    def delete_voice(self, name: str) -> VoiceUpstreamResponse:
        """`DELETE /v1/audio/voices/{name}`：危险名直接拒绝，合法名编码为单路径段。"""
        encoded = encode_voice_name(name)
        response = self._send(
            "delete",
            self._voices_url(f"/{encoded}"),
            timeout=(self.connect_timeout_seconds, self.read_timeout_seconds),
        )
        return _to_upstream_response(response)

    def close(self) -> None:
        """关闭底层共享 Session 连接池（由运行期关停时调用）。"""
        close = getattr(self.http, "close", None)
        if callable(close):
            close()


def build_voices_proxy(env: Any) -> VoicesProxy:
    """由 `ServerEnv` 构造音色透传代理；未显式配置时从 SGLANG_URL 推导 origin。"""
    base_url = (getattr(env, "sglang_base_url", "") or "").strip()
    if not base_url:
        base_url = derive_sglang_base_url(getattr(env, "sglang_url", "")) or ""
    if not base_url:
        raise ValueError("SGLANG_BASE_URL 未配置且无法从 SGLANG_URL 推导上游 origin")
    return VoicesProxy(base_url=base_url, http=build_pooled_session())
