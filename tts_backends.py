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

_EXCERPT_LIMIT = 500
DEFAULT_POOL_CONNECTIONS = 32
DEFAULT_POOL_MAXSIZE = 1024


def build_pooled_session(
    pool_maxsize: int = DEFAULT_POOL_MAXSIZE,
    pool_connections: int = DEFAULT_POOL_CONNECTIONS,
) -> requests.Session:
    """构造挂载大连接池 HTTPAdapter 的共享 Session，复用上游 keep-alive 连接。"""
    session = requests.Session()
    adapter = HTTPAdapter(
        pool_connections=pool_connections,
        pool_maxsize=pool_maxsize,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


class TtsBackendError(RuntimeError):
    """适配层向上游任务执行体报告的错误；error_code 是稳定分类。"""

    def __init__(self, message: str, error_code: str = "tts_backend_error") -> None:
        super().__init__(message)
        self.error_code = error_code


def _response_excerpt(response: Any) -> str:
    text = getattr(response, "text", "") or ""
    return str(text).strip()[:_EXCERPT_LIMIT]


def _ensure_2xx(response: Any, backend_label: str, action: str) -> None:
    status = getattr(response, "status_code", 0)
    if 200 <= status < 300:
        return
    excerpt = _response_excerpt(response)
    suffix = f": {excerpt}" if excerpt else ""
    raise TtsBackendError(
        f"{backend_label} {action} 返回 HTTP {status}{suffix}",
        "tts_upstream_http_error",
    )


@dataclass
class SglangBackend:
    """把原始请求体原样转发到上游 `/v1/audio/speech`。"""

    url: str
    timeout_seconds: int
    max_attempts: int
    name: str = field(default="sglang", init=False)
    http: Any = field(default_factory=build_pooled_session, repr=False, compare=False)

    def generate(self, body_json: dict[str, Any], raw_body: bytes) -> bytes:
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
        _ensure_2xx(response, "SGLANG", "语音合成")
        return response.content


def build_backend(env: Any) -> SglangBackend:
    """由 ServerEnv 构造透传后端，连接池上限对齐并发上限。"""
    raw_pool_size = getattr(env, "max_concurrent_tasks", DEFAULT_POOL_MAXSIZE)
    pool_maxsize = max(DEFAULT_POOL_MAXSIZE, int(raw_pool_size))
    return SglangBackend(
        url=env.sglang_url,
        timeout_seconds=env.sglang_timeout_seconds,
        max_attempts=env.sglang_max_attempts,
        http=build_pooled_session(pool_maxsize=pool_maxsize),
    )
