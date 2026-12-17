"""多后端 TTS 适配层：按请求 model 选择上游，并把请求转换成各上游的原生协议。

本模块不认识 HTTP 路由与任务表：输入是已解析的请求体（dict）与原始字节，
输出是上游返回的音频字节（WAV）。失败统一抛 TtsBackendError，error_code
由执行器写进任务表，调用方据此区分超时、上游 HTTP 错误与任务失败。

路由规则：
- model 为 ZONOS3-Mini：ZonosBackend，POST {ZONOS3_URL}/v2/generate（JSON，返回 WAV）。
- model 为 Ming-3.0-tts-0.5B：MingBackend，POST {MING_URL}/v1/jobs（multipart）
  提交 → 轮询 → 下载 audio.wav。
- 其余（含未携带 model 与 MOSS 模型）：SglangBackend，把原始请求体原样转发到
  SGLANG_URL，保持原有 MOSS 路径不变。
"""

from __future__ import annotations

import base64
import binascii
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote

import requests

ZONOS3_MODEL = "ZONOS3-Mini"
MING_MODEL = "Ming-3.0-tts-0.5B"

_MAX_HTTP_TIMEOUT_SECONDS = 30.0
"""Ming 单次提交/查询/下载的 HTTP 超时上限；总预算仍由 timeout_seconds 控制。"""

_EXCERPT_LIMIT = 500


class TtsBackendError(RuntimeError):
    """适配层向上游任务执行体报告的错误；error_code 是稳定分类。"""

    def __init__(self, message: str, error_code: str = "tts_backend_error") -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class ReferenceAudio:
    """请求体 references[0] 解码后的参考音频。"""

    audio_bytes: bytes
    extension: str
    mime_type: str
    text: str


@dataclass(frozen=True)
class MingSubmission:
    """Ming 提交所需的请求 JSON 与可选参考音频文件。"""

    payload: dict[str, Any]
    request_json: str
    filename: str | None = None
    audio_bytes: bytes | None = None
    mime_type: str | None = None


def _is_wav_bytes(data: bytes) -> bool:
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def _sniff_audio_format(data: bytes, declared_mime: str) -> tuple[str, str]:
    """按容器魔数判断扩展名与 MIME，避免信任请求里的错误声明。

    根源：trans_app 的参考音频超过 256 KB 时会先转成 opus，但 data URL 仍写
    `audio/wav`。Ming 用文件名后缀落盘，必须按真实容器给出 `.opus`/`.ogg`。
    """
    if _is_wav_bytes(data):
        return "wav", "audio/wav"
    if data[:4] == b"OggS":
        if b"OpusHead" in data[:256]:
            return "opus", "audio/opus"
        return "ogg", "audio/ogg"
    if data[:4] == b"fLaC":
        return "flac", "audio/flac"
    if data[:3] == b"ID3" or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return "mp3", "audio/mpeg"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return "m4a", "audio/mp4"

    mime = declared_mime.split(";", 1)[0].strip().lower()
    known = {
        "audio/wav": ("wav", "audio/wav"),
        "audio/x-wav": ("wav", "audio/wav"),
        "audio/wave": ("wav", "audio/wav"),
        "audio/ogg": ("ogg", "audio/ogg"),
        "audio/opus": ("opus", "audio/opus"),
        "audio/flac": ("flac", "audio/flac"),
        "audio/mpeg": ("mp3", "audio/mpeg"),
        "audio/mp4": ("m4a", "audio/mp4"),
        "audio/x-m4a": ("m4a", "audio/mp4"),
    }
    if mime in known:
        return known[mime]
    raise TtsBackendError(
        f"参考音频容器无法识别（声明 MIME={declared_mime or '空'}）",
        "tts_invalid_reference",
    )


def parse_reference_data_url(uri: Any) -> tuple[bytes, str, str]:
    """解析 references[0].audio_path 的 base64 data URL，返回（字节, 扩展名, MIME）。"""
    if not isinstance(uri, str) or not uri.startswith("data:"):
        raise TtsBackendError(
            "参考音频 audio_path 必须是 data:<mime>;base64,<data> 形式",
            "tts_invalid_reference",
        )
    header, separator, payload = uri[5:].partition(",")
    if not separator:
        raise TtsBackendError("参考音频 data URL 缺少逗号分隔的数据段", "tts_invalid_reference")
    segments = [part.strip().lower() for part in header.split(";")]
    mime = segments[0] if segments and segments[0] else "application/octet-stream"
    if "base64" not in segments[1:]:
        raise TtsBackendError("参考音频 data URL 未声明 base64 编码", "tts_invalid_reference")
    encoded = "".join(payload.split())
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TtsBackendError(f"参考音频 base64 解码失败：{exc}", "tts_invalid_reference") from exc
    if not raw:
        raise TtsBackendError("参考音频为空", "tts_invalid_reference")
    extension, mime_type = _sniff_audio_format(raw, mime)
    return raw, extension, mime_type


def extract_reference(body_json: dict[str, Any]) -> ReferenceAudio | None:
    """取 references[0]；没有 references 视为无参考音（由上游决定默认音色）。"""
    references = body_json.get("references")
    if references is None or references == []:
        return None
    if not isinstance(references, list):
        raise TtsBackendError("references 必须是数组", "tts_invalid_request")
    first = references[0]
    if not isinstance(first, dict):
        raise TtsBackendError("references[0] 必须是对象", "tts_invalid_request")
    audio_path = first.get("audio_path")
    if not isinstance(audio_path, str) or not audio_path:
        raise TtsBackendError("references[0].audio_path 必须是非空字符串", "tts_invalid_request")
    ref_text = first.get("text")
    if ref_text is None:
        ref_text = ""
    if not isinstance(ref_text, str):
        raise TtsBackendError("references[0].text 必须是字符串", "tts_invalid_request")
    raw, extension, mime_type = parse_reference_data_url(audio_path)
    return ReferenceAudio(audio_bytes=raw, extension=extension, mime_type=mime_type, text=ref_text)


def _require_text(body_json: dict[str, Any]) -> str:
    text = body_json.get("input")
    if not isinstance(text, str) or not text.strip():
        raise TtsBackendError("请求缺少非空 input 文本", "tts_invalid_request")
    return text


def _require_language(body_json: dict[str, Any]) -> str:
    language = body_json.get("language")
    if not isinstance(language, str) or not language.strip():
        raise TtsBackendError("请求缺少非空 language", "tts_invalid_request")
    return language


_ZONOS_LANGUAGE_ALIASES = {
    "zh-hans": "cmn",
    "zh-cn": "cmn",
    "zh": "cmn",
    "zh-tw": "cmn",
    "zh-hant": "cmn",
    "chinese": "cmn",
    "mandarin": "cmn",
    "cmn": "cmn",
    "en-us": "en_us",
    "en": "en_us",
    "english": "en_us",
}


def to_zonos_language(raw: str) -> str:
    """trans_app 的 RFC 5646 语言码 / 名称 → Zonos text normalization 语言码。"""
    key = raw.strip().lower()
    if key in _ZONOS_LANGUAGE_ALIASES:
        return _ZONOS_LANGUAGE_ALIASES[key]
    return key.replace("-", "_")


_MING_LANGUAGE_ALIASES = {
    "zh-hans": "zh",
    "zh-cn": "zh",
    "zh": "zh",
    "zh-tw": "zh",
    "chinese": "zh",
    "yue-hant-hk": "yue",
    "zh-yue": "yue",
    "yue": "yue",
    "cantonese": "yue",
    "en-us": "en",
    "en": "en",
    "english": "en",
    "ja-jp": "ja",
    "ja": "ja",
    "japanese": "ja",
    "ko-kr": "ko",
    "ko": "ko",
    "korean": "ko",
    "de-de": "de",
    "de": "de",
    "german": "de",
    "fr-fr": "fr",
    "fr": "fr",
    "french": "fr",
    "es-es": "es",
    "es": "es",
    "spanish": "es",
}


def to_ming_language(raw: str) -> str:
    """trans_app 的 RFC 5646 语言码 / 名称 → Win_AI_Server 的语言 id。"""
    key = raw.strip().lower()
    return _MING_LANGUAGE_ALIASES.get(key, key)


def build_zonos_payload(body_json: dict[str, Any]) -> dict[str, Any]:
    """把异步代理请求体转成 ZONOS3 `/v2/generate` 的 JSON 请求体。"""
    payload: dict[str, Any] = {
        "text": _require_text(body_json),
        "language": to_zonos_language(_require_language(body_json)),
        "stream": False,
        "format": "wav",
        "text_normalization": True,
    }
    # 本机 ggml 部署只带 spk-encoder.gguf，未带 raw-reference 的 encoder/teacher；
    # 必须显式选 embedding 模式（无参考音时也显式声明，避免走默认 reference 模式 400）。
    payload["speaker_mode"] = "embedding"
    reference = extract_reference(body_json)
    if reference is not None:
        encoded = base64.b64encode(reference.audio_bytes).decode("ascii")
        payload["speaker_audio_base64"] = f"data:{reference.mime_type};base64,{encoded}"
        payload["speaker_audio_name"] = f"reference.{reference.extension}"
    return payload


def build_ming_submission(body_json: dict[str, Any]) -> MingSubmission:
    """把异步代理请求体转成 Win_AI_Server `/v1/jobs` 的 type=tts 提交。"""
    options: dict[str, Any] = {
        "text": _require_text(body_json),
        "language": to_ming_language(_require_language(body_json)),
    }
    reference = extract_reference(body_json)
    if reference is not None and reference.text.strip():
        options["reference_texts"] = [reference.text]
    payload = {"type": "tts", "options": options}
    request_json = json.dumps(payload, ensure_ascii=False)
    if reference is None:
        return MingSubmission(payload=payload, request_json=request_json)
    return MingSubmission(
        payload=payload,
        request_json=request_json,
        filename=f"reference.{reference.extension}",
        audio_bytes=reference.audio_bytes,
        mime_type=reference.mime_type,
    )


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


def _json_object(response: Any, backend_label: str, action: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise TtsBackendError(
            f"{backend_label} {action} 响应不是合法 JSON：{exc}",
            "tts_upstream_invalid_response",
        ) from exc
    if not isinstance(data, dict):
        raise TtsBackendError(
            f"{backend_label} {action} 响应不是 JSON 对象",
            "tts_upstream_invalid_response",
        )
    return data


@dataclass
class SglangBackend:
    """原 MOSS 路径：把 raw_body 原样转发到 SGLANG_URL。"""

    url: str
    timeout_seconds: int
    max_attempts: int
    name: str = field(default="sglang", init=False)
    http: Any = field(default=requests, repr=False, compare=False)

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
            raise TtsBackendError(f"SGLANG 请求失败：{exc}", "tts_upstream_http_error") from exc
        _ensure_2xx(response, "SGLANG", "语音合成")
        return response.content


class ZonosBackend:
    """ZONOS3-Mini 官方 HTTP 服务适配。"""

    name = "zonos3"

    def __init__(
        self,
        *,
        url: str,
        timeout_seconds: int,
        concurrency: int,
        max_attempts: int,
        http: Any = requests,
    ) -> None:
        self.url = url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max_attempts
        self._http = http
        self._semaphore = threading.BoundedSemaphore(concurrency)

    def generate(self, body_json: dict[str, Any], raw_body: bytes) -> bytes:
        payload = build_zonos_payload(body_json)
        endpoint = f"{self.url}/v2/generate"
        with self._semaphore:
            try:
                response = self._http.post(
                    endpoint,
                    json=payload,
                    timeout=self.timeout_seconds,
                )
            except requests.Timeout as exc:
                raise TtsBackendError(
                    f"ZONOS3 请求超时（{self.timeout_seconds}s）：{exc}",
                    "tts_upstream_timeout",
                ) from exc
            except requests.RequestException as exc:
                raise TtsBackendError(f"ZONOS3 请求失败：{exc}", "tts_upstream_http_error") from exc
        _ensure_2xx(response, "ZONOS3", "语音合成")
        content = response.content
        if not _is_wav_bytes(content):
            content_type = getattr(response, "headers", {}).get("Content-Type", "")
            excerpt = bytes(content[:200]).decode("utf-8", errors="replace").strip()
            raise TtsBackendError(
                f"ZONOS3 返回的不是 WAV 音频（Content-Type={content_type!r}）：{excerpt}",
                "tts_upstream_invalid_response",
            )
        return content


class MingBackend:
    """Win_AI_Server（Ming-3.0-tts-0.5B）异步 Job 适配。"""

    name = "ming"

    def __init__(
        self,
        *,
        url: str,
        timeout_seconds: int,
        concurrency: int,
        max_attempts: int,
        poll_interval_seconds: float,
        http: Any = requests,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.url = url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max_attempts
        self.poll_interval_seconds = poll_interval_seconds
        self._http = http
        self._sleep = sleep
        self._monotonic = monotonic
        self._semaphore = threading.BoundedSemaphore(concurrency)

    def generate(self, body_json: dict[str, Any], raw_body: bytes) -> bytes:
        submission = build_ming_submission(body_json)
        with self._semaphore:
            deadline = self._monotonic() + self.timeout_seconds
            job_id = self._submit(submission, deadline)
            detail = self._wait_for_terminal(job_id, deadline)
            return self._download(job_id, detail, deadline)

    def _remaining_timeout(self, deadline: float, job_id: str | None = None, last_status: str | None = None) -> float:
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            location = f"job_id={job_id}" if job_id else "提交前"
            status = f" last_status={last_status}" if last_status else ""
            raise TtsBackendError(
                f"Ming TTS 任务超时（{self.timeout_seconds}s，{location}{status}）",
                "tts_upstream_timeout",
            )
        return max(0.1, min(_MAX_HTTP_TIMEOUT_SECONDS, remaining))

    def _call_http(self, action: str, request: Callable[[float], Any], timeout: float, job_id: str | None = None):
        location = f" job_id={job_id}" if job_id else ""
        try:
            return request(timeout)
        except requests.Timeout as exc:
            raise TtsBackendError(
                f"Ming TTS {action}{location} 超时：{exc}",
                "tts_upstream_timeout",
            ) from exc
        except requests.RequestException as exc:
            raise TtsBackendError(
                f"Ming TTS {action}{location} 请求失败：{exc}",
                "tts_upstream_http_error",
            ) from exc

    def _submit(self, submission: MingSubmission, deadline: float) -> str:
        jobs_url = f"{self.url}/v1/jobs"
        timeout = self._remaining_timeout(deadline)
        if submission.audio_bytes is not None:
            files = {
                "reference_audio": (
                    submission.filename,
                    submission.audio_bytes,
                    submission.mime_type,
                )
            }
            response = self._call_http(
                "提交任务",
                lambda call_timeout: self._http.post(
                    jobs_url,
                    data={"request": submission.request_json},
                    files=files,
                    timeout=call_timeout,
                ),
                timeout,
            )
        else:
            response = self._call_http(
                "提交任务",
                lambda call_timeout: self._http.post(
                    jobs_url,
                    json=submission.payload,
                    timeout=call_timeout,
                ),
                timeout,
            )
        _ensure_2xx(response, "Ming", "提交任务")
        data = _json_object(response, "Ming", "提交任务")
        job_id = data.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise TtsBackendError(
                f"Ming 提交任务响应缺少 job_id：{_response_excerpt(response)}",
                "tts_upstream_invalid_response",
            )
        return job_id

    def _job_url(self, job_id: str) -> str:
        return f"{self.url}/v1/jobs/{quote(job_id, safe='')}"

    def _wait_for_terminal(self, job_id: str, deadline: float) -> dict[str, Any]:
        last_status: str | None = None
        while True:
            timeout = self._remaining_timeout(deadline, job_id, last_status)
            response = self._call_http(
                "查询任务",
                lambda call_timeout: self._http.get(self._job_url(job_id), timeout=call_timeout),
                timeout,
                job_id,
            )
            _ensure_2xx(response, "Ming", f"查询任务 job_id={job_id}")
            detail = _json_object(response, "Ming", "查询任务")
            status = detail.get("status")
            if not isinstance(status, str):
                raise TtsBackendError(
                    f"Ming 查询任务响应缺少 status（job_id={job_id}）",
                    "tts_upstream_invalid_response",
                )
            if status == "succeeded":
                return detail
            if status in ("failed", "cancelled", "interrupted"):
                error = detail.get("error")
                if isinstance(error, dict):
                    code = error.get("code") or "UNKNOWN"
                    message = error.get("message") or ""
                    stage = error.get("stage") or ""
                    detail_text = f"code={code} stage={stage} message={message}"
                else:
                    detail_text = str(error or "")
                raise TtsBackendError(
                    f"Ming TTS 任务失败 job_id={job_id} status={status} {detail_text}".strip(),
                    "tts_upstream_job_failed",
                )
            if status not in ("queued", "running"):
                raise TtsBackendError(
                    f"Ming 查询任务返回未知 status={status!r}（job_id={job_id}）",
                    "tts_upstream_invalid_response",
                )
            last_status = status
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                self._remaining_timeout(deadline, job_id, last_status)
            self._sleep(min(self.poll_interval_seconds, remaining))

    def _download(self, job_id: str, detail: dict[str, Any], deadline: float) -> bytes:
        links = detail.get("links")
        artifacts = links.get("artifacts") if isinstance(links, dict) else None
        link = artifacts.get("audio.wav") if isinstance(artifacts, dict) else None
        if not isinstance(link, str) or not link:
            link = f"/v1/jobs/{quote(job_id, safe='')}/artifacts/audio.wav"
        if link.startswith("http://") or link.startswith("https://"):
            download_url = link
        else:
            download_url = f"{self.url}/{link.lstrip('/')}"
        timeout = self._remaining_timeout(deadline, job_id, "succeeded")
        response = self._call_http(
            "下载 audio.wav",
            lambda call_timeout: self._http.get(download_url, timeout=call_timeout),
            timeout,
            job_id,
        )
        _ensure_2xx(response, "Ming", f"下载 audio.wav job_id={job_id}")
        content = response.content
        if not _is_wav_bytes(content):
            excerpt = bytes(content[:200]).decode("utf-8", errors="replace").strip()
            raise TtsBackendError(
                f"Ming 下载结果不是 WAV 音频（job_id={job_id}）：{excerpt}",
                "tts_upstream_invalid_response",
            )
        return content


@dataclass
class BackendSet:
    """按 model 名称路由到三个后端之一。"""

    sglang: Any
    zonos3: Any
    ming: Any

    def for_model(self, model: object) -> Any:
        if model == ZONOS3_MODEL:
            return self.zonos3
        if model == MING_MODEL:
            return self.ming
        return self.sglang


def build_backends(env: Any) -> BackendSet:
    """由 ServerEnv 构造后端集合。"""
    return BackendSet(
        sglang=SglangBackend(
            url=env.sglang_url,
            timeout_seconds=env.sglang_timeout_seconds,
            max_attempts=env.sglang_max_attempts,
        ),
        zonos3=ZonosBackend(
            url=env.zonos3_url,
            timeout_seconds=env.zonos3_timeout_seconds,
            concurrency=env.zonos3_concurrency,
            max_attempts=env.zonos3_max_attempts,
        ),
        ming=MingBackend(
            url=env.ming_url,
            timeout_seconds=env.ming_timeout_seconds,
            concurrency=env.ming_concurrency,
            max_attempts=env.ming_max_attempts,
            poll_interval_seconds=env.ming_poll_interval_seconds,
        ),
    )
