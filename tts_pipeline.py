"""TTS 单任务执行管线：请求清洗 → 落盘 → 质检重试 → Opus 编码 → 删中间 wav → 返回下载路径。

全部依赖通过构造参数注入（上游后端、产物存储、编码并发信号量、压缩级别与
日志回调），不需要 FastAPI 或 `main` 即可驱动完整流程。

本模块不写任务状态：成功返回下载路径，失败让异常向上抛，由应用层执行器
写入终态与失败原因。
"""

from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Callable

from tts_quality import (
    DEFAULT_CEILING_MAX_ATTEMPTS,
    assess_wav_file,
    generate_with_quality_retry,
    strip_quality_ceiling,
)

OPUS_SAMPLE_RATE = 48000
"""opus 产物采样率：与仓库交付音轨一致，显式钉住，不靠 libopus 隐式行为。"""

OPUS_BITRATE = "48k"
"""Opus 目标码率：与本地最终成品实测均码率约 46.4 kbps 对齐，跨国传输流量减半。"""

FFMPEG_TIMEOUT_SECONDS = 300
"""单次 ffmpeg 编码超时（秒）。"""

BACKEND_NAME = "sglang"

EventCallback = Callable[..., None]
AssessFunction = Callable[[str, str, float | None], dict]


def encode_opus(
    raw_wav_path: str,
    opus_path: str,
    *,
    compression_level: int,
) -> None:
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
        "-b:a", OPUS_BITRATE,
        "-application", "audio",
        "-vbr", "on",
        "-compression_level", str(compression_level),
        opus_path,
    ]
    proc = subprocess.run(ffmpeg_cmd, capture_output=True, timeout=FFMPEG_TIMEOUT_SECONDS)
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg opus 编码失败 returncode={proc.returncode} "
            f"stderr={proc.stderr.decode('utf-8', errors='ignore')[:500]}"
        )
    if not os.path.exists(opus_path):
        raise RuntimeError("opus 产物未生成")


class TtsPipeline:
    """单任务 TTS 执行管线。全部依赖显式注入，不依赖模块级全局状态。"""

    def __init__(
        self,
        *,
        backend,
        artifact_store,
        encode_semaphore: threading.Semaphore,
        opus_compression_level: int,
        on_event: EventCallback | None = None,
        assess_wav: AssessFunction | None = None,
        encode: Callable[[str, str], None] | None = None,
    ) -> None:
        self._backend = backend
        self._artifacts = artifact_store
        self._encode_semaphore = encode_semaphore
        self._opus_compression_level = opus_compression_level
        self._on_event = on_event or (lambda event, **payload: None)
        self._assess_wav = assess_wav or assess_wav_file
        self._encode = encode or self._encode_with_level

    @property
    def backend_name(self) -> str:
        return getattr(self._backend, "name", BACKEND_NAME)

    def close(self) -> None:
        """释放上游连接池等后端资源（幂等由后端实现）。"""
        close = getattr(self._backend, "close", None)
        if callable(close):
            close()

    def _encode_with_level(self, wav_path: str, opus_path: str) -> None:
        encode_opus(
            wav_path,
            opus_path,
            compression_level=self._opus_compression_level,
        )

    def execute(self, task_id: str, raw_body: bytes) -> str:
        """跑一轮 TTS：生成 → 质检（带重试）→ 编码 opus → 删中间 wav，返回下载路径。"""
        self._on_event("task_start", task_id=task_id, status="running")

        parsed = strip_quality_ceiling(raw_body)
        input_text = parsed.input_text
        ceiling_sec = parsed.ceiling_sec
        upstream_raw_body = parsed.upstream_raw_body
        backend = self._backend
        backend_name = self.backend_name
        self._on_event("task_backend_selected", task_id=task_id, backend=backend_name)

        # 文本开跑即落盘：失败任务（质检不合格/请求异常）也要留文本供 debug
        self._artifacts.write_input_text(task_id, input_text)

        wav_path = str(self._artifacts.wav_path(task_id))

        def generate_audio() -> bytes:
            return backend.generate(upstream_raw_body)

        def validate_audio(audio_content: bytes) -> dict:
            self._artifacts.write_wav(task_id, audio_content)
            return self._assess_wav(wav_path, input_text, ceiling_sec)

        def on_quality_failure(
            attempt: int, quality: dict | None, error: Exception | None
        ) -> None:
            if error is not None:
                self._on_event(
                    "quality_check_error",
                    task_id=task_id,
                    attempt=attempt,
                    max_retries=backend.max_attempts,
                    error=str(error),
                )
                return
            self._on_event(
                "quality_check_failed",
                task_id=task_id,
                attempt=attempt,
                max_retries=backend.max_attempts,
                diag=quality.get("diag", "未知质量问题") if quality else "未知质量问题",
            )

        ceiling_max_attempts = getattr(
            backend, "ceiling_max_attempts", DEFAULT_CEILING_MAX_ATTEMPTS
        )
        audio_content, quality_result, attempt = generate_with_quality_retry(
            generate_audio,
            validate_audio,
            max_retries=backend.max_attempts,
            on_failure=on_quality_failure,
            ceiling_max_retries=ceiling_max_attempts,
        )
        self._on_event(
            "quality_check_passed",
            task_id=task_id,
            backend=backend_name,
            attempt=attempt,
            diag=quality_result["diag"],
        )

        opus_path = self._artifacts.opus_path(task_id)
        with self._encode_semaphore:
            self._encode(wav_path, str(opus_path))
        opus_bytes = int(os.path.getsize(opus_path))

        # 质检已通过且 .opus 非空才移除中间 .wav，只保留 .opus 与 .txt。
        # 转码前失败时不会走到这里，.wav 与 .txt 原样保留供排障；
        # 0 字节 .opus 或删除失败都保留 .wav 并记结构化警告，不让已产出的任务失败。
        if opus_bytes <= 0:
            self._on_event(
                "opus_empty_keep_wav",
                task_id=task_id,
                opus_bytes=opus_bytes,
            )
        else:
            try:
                self._artifacts.delete_wav(task_id)
            except OSError as error:
                self._on_event(
                    "wav_delete_failed",
                    task_id=task_id,
                    error=str(error),
                )

        download_path = self._artifacts.download_url(opus_path.name)
        done_payload = {
            "task_id": task_id,
            "status": "success",
            "backend": backend_name,
            "result": opus_path.name,
            "src_bytes": len(audio_content),
            "opus_bytes": opus_bytes,
        }
        duration_sec = quality_result.get("duration_sec")
        if isinstance(duration_sec, (int, float)) and not isinstance(duration_sec, bool):
            done_payload["audio_duration_sec"] = float(duration_sec)
        self._on_event("task_done", **done_payload)
        return download_path


__all__ = [
    "FFMPEG_TIMEOUT_SECONDS",
    "OPUS_BITRATE",
    "OPUS_SAMPLE_RATE",
    "TtsPipeline",
    "encode_opus",
]
