"""可选音频转写：ffmpeg + faster-whisper，未安装时不影响核心程序。"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
from typing import Any

from .content import ContentChunk


def available(cfg: Any) -> tuple[bool, str]:
    ffmpeg = getattr(cfg, "content_ffmpeg_bin", "ffmpeg") or "ffmpeg"
    if not shutil.which(ffmpeg):
        return False, "未找到 ffmpeg"
    if importlib.util.find_spec("faster_whisper") is None:
        return False, "当前 Python 环境未安装 faster-whisper"
    return True, ""


def _duration(ffmpeg: str, path: str) -> float:
    ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe") if os.path.dirname(ffmpeg) else "ffprobe"
    if not shutil.which(ffprobe):
        return 0.0
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if proc.returncode == 0:
            return float((json.loads(proc.stdout).get("format") or {}).get("duration") or 0)
    except (OSError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError):
        pass
    return 0.0


def transcribe_media(fetch_result: Any, cfg: Any, work_dir: str = "") -> tuple[str, list[ContentChunk]]:
    data = bytes(getattr(fetch_result, "data", b"") or b"")
    if not data:
        raise RuntimeError("没有可转写的音频数据")
    max_bytes = int(getattr(cfg, "content_media_max_bytes", 40 * 1024 * 1024))
    if len(data) > max_bytes:
        raise RuntimeError("媒体文件超过转写大小限制")
    ffmpeg = getattr(cfg, "content_ffmpeg_bin", "ffmpeg") or "ffmpeg"
    if not shutil.which(ffmpeg):
        raise RuntimeError("未找到 ffmpeg，无法转写这段媒体")
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError("当前 Python 环境未安装 faster-whisper") from exc

    max_seconds = max(30, int(getattr(cfg, "content_media_max_seconds", 1800)))
    if work_dir:
        os.makedirs(work_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bubblepost-asr-", dir=work_dir or None) as tmp:
        source = os.path.join(tmp, "source.media")
        audio = os.path.join(tmp, "audio.wav")
        with open(source, "wb") as f:
            f.write(data)
        duration = _duration(ffmpeg, source)
        if duration <= 0:
            raise RuntimeError("无法确认媒体时长，已停止转写以避免超出资源限制")
        if duration > max_seconds:
            raise RuntimeError(f"媒体时长超过 {max_seconds // 60} 分钟限制")
        try:
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", source,
                 "-t", str(max_seconds), "-vn", "-ac", "1", "-ar", "16000", audio],
                capture_output=True, timeout=max(60, min(max_seconds * 2, 7200)), check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("音频提取超时") from exc
        except OSError as exc:
            raise RuntimeError("无法启动 ffmpeg") from exc
        if proc.returncode != 0 or not os.path.isfile(audio):
            raise RuntimeError("无法从该媒体提取音频")
        model_name = getattr(cfg, "content_asr_model", "small") or "small"
        cache_dir = getattr(cfg, "content_asr_cache_dir", "data/asr-models")
        os.makedirs(cache_dir, exist_ok=True)
        try:
            model = WhisperModel(model_name, device="cpu", compute_type="int8", download_root=cache_dir)
            segments, _info = model.transcribe(audio, vad_filter=True)
            chunks: list[ContentChunk] = []
            buf = ""
            start_ms = 0
            end_ms = 0
            for segment in segments:
                text = str(segment.text or "").strip()
                if not text:
                    continue
                if not buf:
                    start_ms = int(float(segment.start) * 1000)
                buf += text + "\n"
                end_ms = int(float(segment.end) * 1000)
                if len(buf) >= 3000:
                    chunks.append(ContentChunk(len(chunks), buf.strip(), start_ms, end_ms))
                    buf = ""
            if buf.strip():
                chunks.append(ContentChunk(len(chunks), buf.strip(), start_ms, end_ms))
        except Exception as exc:
            raise RuntimeError(f"语音转写失败：{type(exc).__name__}") from exc
        text = "\n".join(c.text for c in chunks)
        if not text.strip():
            raise RuntimeError("没有识别到可用语音内容")
        return text, chunks
