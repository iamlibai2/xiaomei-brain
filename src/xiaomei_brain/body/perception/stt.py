"""STT — 语音转文字，基于 SenseVoice。

SenseVoice (阿里达摩院):
  - 中文 CER < 2%，超 Whisper
  - 非自回归架构，CPU 上毫秒级推理
  - 自带情感识别（高兴/悲伤/愤怒/中性）和声学事件检测
  - 仅从本机加载，模型由「本机 AI 能力」或 CLI 安装

用法：
    stt = STT()
    result = stt.transcribe(pcm_bytes, sample_rate=16000)
    # result = {"text": "...", "emotion": "happy", "events": ["applause"]}
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import threading
import urllib.request
import warnings
import wave
from pathlib import Path
from typing import Any

import numpy as np

from xiaomei_brain.runtime_services.catalog import (
    SENSEVOICE_SOURCE,
    cached_model_path,
    get_model_spec,
    sensevoice_model_path,
)

# pydub (funasr 依赖) 在 Python 3.13 下报 SyntaxWarning
warnings.filterwarnings("ignore", category=SyntaxWarning, module="pydub")

logger = logging.getLogger(__name__)

_EMOTION_MAP = {
    "HAPPY": "开心",
    "SAD": "悲伤",
    "ANGRY": "愤怒",
    "NEUTRAL": "中性",
    "FEARFUL": "恐惧",
    "DISGUSTED": "厌恶",
    "SURPRISED": "惊讶",
}


class STT:
    """语音转文字 + 情感识别。

    封装 SenseVoice-Small，懒加载模型，单例复用。
    """

    _model: Any = None
    _loaded: bool = False
    # Several bodies may request the first transcription concurrently.
    # Loading must be single-flight because initialization consumes substantial memory.
    _load_lock = threading.Lock()

    def __init__(self, model: str = SENSEVOICE_SOURCE, device: str = "cpu") -> None:
        self._model_name = model
        self._device = device
        self._server_url = os.environ.get(
            "STT_SERVER_URL",
            "http://127.0.0.1:18767",
        ).rstrip("/")

    # ── 懒加载 ────────────────────────────────────────────

    def _ensure_model(self) -> None:
        if STT._loaded:
            return
        with STT._load_lock:
            # Another caller may have completed initialization while this
            # caller was waiting for the single-flight lock.
            if STT._loaded:
                return
            self._load_model()

    def _load_model(self) -> None:
        if self._model_name == SENSEVOICE_SOURCE:
            path = cached_model_path(get_model_spec("stt", "sensevoice-small"))
        else:
            path = sensevoice_model_path(Path(self._model_name).expanduser())
        if not path:
            raise FileNotFoundError(
                f"本地 SenseVoice 模型缺失或不完整：{self._model_name}，"
                "请在「设置 → 本机 AI 能力」中下载语音识别模型。"
            )

        from funasr import AutoModel

        logger.info("加载本地 SenseVoice: %s (device=%s) ...", path, self._device)
        # FunASR 即使读取本地配置也会用 root.info 宣称正在下载。
        # 只过滤加载线程的 root 信息，保留告警及其他线程的日志。
        loader_thread = threading.get_ident()

        def keep_log(record: logging.LogRecord) -> bool:
            return record.thread != loader_thread or record.levelno >= logging.WARNING

        root = logging.getLogger()
        root.addFilter(keep_log)
        try:
            STT._model = AutoModel(
                model=path,
                model_path=path,
                device=self._device,
                disable_pbar=True,
                disable_update=True,
                disable_log=True,
            )
        finally:
            root.removeFilter(keep_log)
        STT._loaded = True
        logger.info("SenseVoice 就绪")

    # ── 公共 API ──────────────────────────────────────────

    # 静音阈值：peak < 100（16-bit audio max=32767，阈值约 0.3%）
    _SILENCE_PEAK = 100

    @staticmethod
    def is_silence(pcm: bytes) -> bool:
        """判断 PCM 是否近乎静音（峰值 < 100）。"""
        import numpy as np
        arr = np.frombuffer(pcm, dtype=np.int16)
        return np.max(np.abs(arr)) < STT._SILENCE_PEAK

    @staticmethod
    def is_speech(pcm: bytes, sample_rate: int = 16000) -> bool:
        """WebRTC VAD 预检：判断 PCM 中是否包含足够的人声。

        将音频拆成 20ms 帧，逐帧 VAD 分类。人声帧占比 >= 50% 返回 True。
        用于过滤空调、车流、电视等环境噪音，避免无效 STT 推理。
        """
        try:
            import webrtcvad
        except ImportError:
            return True  # 未安装则放行，不做过滤

        vad = webrtcvad.Vad(1)  # aggressiveness: 0~3，1=中等
        frame_ms = 20
        frame_size = sample_rate * 2 * frame_ms // 1000  # 640 bytes

        speech_frames = 0
        total_frames = 0
        for i in range(0, len(pcm) - frame_size + 1, frame_size):
            frame = pcm[i:i + frame_size]
            try:
                if vad.is_speech(frame, sample_rate):
                    speech_frames += 1
                total_frames += 1
            except Exception:
                logger.debug("VAD is_speech check failed for frame", exc_info=True)

        if total_frames == 0:
            return False
        return speech_frames / total_frames >= 0.5

    def transcribe(self, pcm: bytes, sample_rate: int = 16000) -> dict:
        """PCM → {text, emotion, events}。

        返回:
            { "text": "你好", "emotion": "开心", "events": [] }
        """
        if self.is_silence(pcm):
            return {"text": "", "emotion": "", "events": []}
        if os.environ.get("XIAOMEI_STT_LOCAL_ONLY") != "1":
            remote = self._transcribe_remote(pcm, sample_rate)
            if remote is not None:
                return remote
        self._ensure_model()
        wav_bytes = self._pcm_to_wav(pcm, sample_rate)
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            f.write(wav_bytes)
            wav_path = f.name

        try:
            result = STT._model.generate(
                input=wav_path,
                language="auto",
                use_itn=True,
            )
            return self._parse(result)
        except Exception:
            logger.exception("SenseVoice 推理失败")
            return {"text": "", "emotion": "", "events": []}
        finally:
            os.unlink(wav_path)

    def _transcribe_remote(self, pcm: bytes, sample_rate: int) -> dict | None:
        """Use the host-shared STT service when it is available.

        A failed probe is deliberately not cached: the Desktop may start the
        service after an Agent process is already alive.
        """
        payload = json.dumps({
            "pcm_base64": base64.b64encode(pcm).decode("ascii"),
            "sample_rate": sample_rate,
        }).encode("utf-8")
        request = urllib.request.Request(
            f"{self._server_url}/transcribe",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                value = json.loads(response.read())
            if isinstance(value, dict) and "text" in value:
                return {
                    "text": str(value.get("text") or ""),
                    "emotion": str(value.get("emotion") or ""),
                    "events": list(value.get("events") or []),
                }
        except Exception:
            logger.debug("Shared STT service unavailable, falling back in-process", exc_info=True)
        return None

    def listen(self, pcm: bytes, sample_rate: int = 16000) -> dict:
        """同 transcribe() 的别名，语义更匹配 Ears.listen()."""
        return self.transcribe(pcm, sample_rate)

    # ── 私有 ──────────────────────────────────────────────

    @staticmethod
    def _pcm_to_wav(pcm: bytes, sample_rate: int) -> bytes:
        """16-bit mono PCM → WAV bytes（内存）。"""
        buf = io.BytesIO()
        arr = np.frombuffer(pcm, dtype=np.int16)
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(arr.tobytes())
        return buf.getvalue()

    @staticmethod
    def _parse(result: list) -> dict:
        """解析 SenseVoice 原始输出。"""
        if not result:
            return {"text": "", "emotion": "", "events": []}

        item = result[0] if isinstance(result, list) else result
        raw_text = item.get("text", "")
        emotion_tag = item.get("emotion", "")

        # 提取 <|EMOTION|> 标签并映射中文名
        emotion = ""
        import re
        emo_match = re.search(r"<\|([A-Z]+)\|>", raw_text)
        if emo_match:
            tag = emo_match.group(1)
            emotion = _EMOTION_MAP.get(tag, tag)

        # 清理文本：移除 <|tag|> 标签、多余空格
        clean = re.sub(r"<\|[^|]+\|>", "", raw_text)
        clean = re.sub(r"\s+", " ", clean).strip()

        # 提取声学事件标签
        events = re.findall(r"<\|([A-Z_]+)\|>", raw_text)
        events = [e for e in events if e not in _EMOTION_MAP] or []

        return {"text": clean, "emotion": emotion, "events": events}
