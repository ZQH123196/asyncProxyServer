"""TTS 上游透传适配层：不按模型名路由，不转换请求体。

asyncProxyServer 的定位是「提交 / 轮询 / 下载」异步代理。上游统一是
SGLang-Omni（或与其协议对齐的开发替代服务）的 `/v1/audio/speech`，本层
把收到的原始请求体原样转发到 SGLANG_URL，不关心请求里的 model 字段。

失败统一抛 TtsBackendError，error_code 由执行器写进任务表，调用方据此
区分超时与上游 HTTP 错误。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from requests.cookies import RequestsCookieJar

from tts_quality import DEFAULT_CEILING_MAX_ATTEMPTS

_EXCERPT_LIMIT = 500
DEFAULT_POOL_CONNECTIONS = 32
DEFAULT_POOL_MAXSIZE = 1024
NON_RETRYABLE_HTTP_STATUSES = frozenset({400, 401, 403, 404, 405, 410, 422})
"""确定性请求级拒绝：原样重发必然同样被拒，立即失败不浪费 GPU 重试。"""
NON_RETRYABLE_HTTP_ERROR_CODE = "tts_upstream_http_client_error"
"""不可重试的 4xx 确定性错误码；429/5xx/超时/连接中断仍走受控重试。"""


class _NoCookieJar(RequestsCookieJar):
    """丢弃一切 Cookie：共享 Session 不保存上游 Set-Cookie。

    `requests.Session` 在每次响应后把 Set-Cookie 写进 `self.cookies`；多线程共用同一
    Session 时该 CookieJar 是可变共享状态，会造成写入竞争并把 A 请求的 Cookie 串到 B 请求。
    上游 SGLang 不需要 Cookie，故显式忽略提取与写入，使共享 Session 保持无状态。
    """

    def extract_cookies(self, response, request):
        return None

    def set_cookie(self, cookie, *args, **kwargs):
        return None


def build_pooled_session(
    pool_maxsize: int = DEFAULT_POOL_MAXSIZE,
    pool_connections: int = DEFAULT_POOL_CONNECTIONS,
) -> requests.Session:
    """构造挂载大连接池 HTTPAdapter 的无状态共享 Session，复用上游 keep-alive 连接。"""
    session = requests.Session()
    session.cookies = _NoCookieJar()
    adapter = HTTPAdapter(
        pool_connections=pool_connections,
        pool_maxsize=pool_maxsize,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


class TtsBackendError(RuntimeError):
    """适配层向上游任务执行体报告的错误；error_code 是稳定分类。"""

    def __init__(
        self,
        message: str,
        error_code: str = "tts_backend_error",
        *,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retryable = retryable


def _response_excerpt(response: Any) -> str:
    text = getattr(response, "text", "") or ""
    return str(text).strip()[:_EXCERPT_LIMIT]


def _ensure_2xx(response: Any) -> None:
    status = getattr(response, "status_code", 0)
    if 200 <= status < 300:
        return
    excerpt = _response_excerpt(response)
    suffix = f": {excerpt}" if excerpt else ""
    if status in NON_RETRYABLE_HTTP_STATUSES:
        raise TtsBackendError(
            f"SGLANG 语音合成 返回 HTTP {status}{suffix}",
            NON_RETRYABLE_HTTP_ERROR_CODE,
            retryable=False,
        )
    raise TtsBackendError(
        f"SGLANG 语音合成 返回 HTTP {status}{suffix}",
        "tts_upstream_http_error",
        retryable=True,
    )


@dataclass
class SglangBackend:
    """把原始请求体原样转发到上游 `/v1/audio/speech`。"""

    url: str
    timeout_seconds: int
    max_attempts: int
    ceiling_max_attempts: int = DEFAULT_CEILING_MAX_ATTEMPTS
    name: str = field(default="sglang", init=False)
    http: Any = field(default_factory=build_pooled_session, repr=False, compare=False)

    def generate(self, raw_body: bytes) -> bytes:
        try:
            response = self.http.post(
                self.url,
                data=raw_body,
                headers={"Content-Type": "application/json"},
                timeout=self.timeout_seconds,
            )
        except requests.Timeout as exc:
            raise TtsBackendError(
                f"SGLANG 请求超时（{self.timeout_seconds}s）：{exc}",
                "tts_upstream_timeout",
            ) from exc
        except requests.RequestException as exc:
            raise TtsBackendError(
                f"SGLANG 请求失败：{exc}", "tts_upstream_http_error"
            ) from exc
        _ensure_2xx(response)
        return response.content

    def close(self) -> None:
        """关闭底层共享 Session 连接池。由应用运行期在关停时调用。"""
        close = getattr(self.http, "close", None)
        if callable(close):
            close()


def build_backend(env: Any) -> SglangBackend:
    """由 ServerEnv 构造透传后端，连接池上限对齐并发上限。"""
    raw_pool_size = getattr(env, "max_concurrent_tasks", DEFAULT_POOL_MAXSIZE)
    pool_maxsize = max(DEFAULT_POOL_MAXSIZE, int(raw_pool_size))
    return SglangBackend(
        url=env.sglang_url,
        timeout_seconds=env.sglang_timeout_seconds,
        max_attempts=env.sglang_max_attempts,
        ceiling_max_attempts=getattr(
            env, "sglang_ceiling_max_attempts", DEFAULT_CEILING_MAX_ATTEMPTS
        ),
        http=build_pooled_session(pool_maxsize=pool_maxsize),
    )
