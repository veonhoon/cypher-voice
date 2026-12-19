"""Pluggable speech-to-text and text-to-speech.

STT: local faster-whisper (GPU if present, CPU otherwise), any
OpenAI-compatible transcription endpoint, or the browser's own recognizer.
TTS: any OpenAI-compatible speech endpoint, a local command (e.g. Piper),
or the browser's speechSynthesis.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

import aiohttp

from .config import Config, resolve_key
from .sessions import UserError

log = logging.getLogger("cypher.speech")


# --------------------------------------------------------------------------
# STT
# --------------------------------------------------------------------------

def faster_whisper_available() -> bool:
    return importlib.util.find_spec("faster_whisper") is not None


class LocalWhisper:
    """faster-whisper, loaded lazily on first use."""

    def __init__(self, cfg: dict):
        self.model_name = str(cfg.get("model", "base"))
        self.device_pref = str(cfg.get("device", "auto")).lower()
        self.compute_pref = str(cfg.get("compute_type", "auto")).lower()
        self.language = str(cfg.get("language") or "") or None
        self._model = None
        self.device: str | None = None
        self._lock = threading.Lock()

    def _cuda_count(self) -> int:
        try:
            import ctranslate2
            return int(ctranslate2.get_cuda_device_count())
        except Exception:
            return 0

    def _load(self):
        from faster_whisper import WhisperModel

        attempts: list[tuple[str, str]] = []
        want_gpu = self.device_pref == "cuda" or (self.device_pref == "auto" and self._cuda_count() > 0)
        if want_gpu:
            attempts.append(("cuda", "float16" if self.compute_pref == "auto" else self.compute_pref))
        attempts.append(("cpu", "int8" if self.compute_pref == "auto" else self.compute_pref))
        last: Exception | None = None
        for device, compute in attempts:
            try:
                model = WhisperModel(self.model_name, device=device, compute_type=compute)
                self.device = device
                log.info("faster-whisper %s loaded on %s (%s)", self.model_name, device, compute)
                return model
            except Exception as e:  # missing CUDA libs etc. -> fall back to CPU
                log.warning("faster-whisper on %s failed (%s); trying next option", device, e)
                last = e
        raise RuntimeError(f"could not load faster-whisper: {last}")

    def _transcribe_file(self, path: str) -> str:
        with self._lock:
            if self._model is None:
                self._model = self._load()
            segments, _info = self._model.transcribe(path, language=self.language, vad_filter=True,
                                                     beam_size=1)
            return " ".join(s.text.strip() for s in segments).strip()

    async def transcribe(self, audio: bytes, mime: str) -> str:
        suffix = _suffix_for(mime)
        fd, path = tempfile.mkstemp(suffix=suffix, prefix="cv-stt-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(audio)
            return await asyncio.to_thread(self._transcribe_file, path)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass


class OpenAISTT:
    def __init__(self, cfg: dict):
        self.base = str(cfg.get("base_url", "https://api.openai.com/v1")).rstrip("/")
        self.model = str(cfg.get("model", "whisper-1"))
        self.key = resolve_key(cfg)
        self.language = cfg.get("language") or None

    async def transcribe(self, audio: bytes, mime: str) -> str:
        form = aiohttp.FormData()
        form.add_field("file", audio, filename="speech" + _suffix_for(mime), content_type=mime or "application/octet-stream")
        form.add_field("model", self.model)
        if self.language:
            form.add_field("language", str(self.language))
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as http:
            async with http.post(f"{self.base}/audio/transcriptions", data=form, headers=headers) as r:
                if r.status >= 400:
                    raise UserError(f"Transcription service returned HTTP {r.status}.", 502)
                data = await r.json(content_type=None)
        return str(data.get("text", "")).strip()


def _suffix_for(mime: str) -> str:
    m = (mime or "").lower()
    for key, suf in (("webm", ".webm"), ("ogg", ".ogg"), ("mp4", ".mp4"), ("m4a", ".m4a"),
                     ("mpeg", ".mp3"), ("mp3", ".mp3"), ("wav", ".wav")):
        if key in m:
            return suf
    return ".webm"


def make_stt(config: Config):
    """Returns (provider_name, backend or None). None means the client handles it."""
    sec = config.section("stt")
    provider = str(sec.get("provider", "auto")).lower()
    if provider == "auto":
        provider = "local" if faster_whisper_available() else "browser"
    if provider == "local":
        if not faster_whisper_available():
            log.warning("stt.provider = local but faster-whisper is not installed; using browser STT")
            return "browser", None
        return "local", LocalWhisper(config.section("stt", "local"))
    if provider == "openai":
        return "openai", OpenAISTT(config.section("stt", "openai"))
    if provider in ("browser", "none"):
        return provider, None
    raise ValueError(f"unknown stt.provider {provider!r}")


# --------------------------------------------------------------------------
# TTS
# --------------------------------------------------------------------------

_CODE_BLOCK = re.compile(r"```.*?```", re.S)


def speakable(text: str, max_chars: int = 1200) -> str:
    """Make agent markdown pleasant to listen to."""
    t = _CODE_BLOCK.sub(" (code omitted) ", text or "")
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)
    t = re.sub(r"[*_]{1,3}([^*_]+)[*_]{1,3}", r"\1", t)
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.M)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > max_chars:
        cut = t[:max_chars]
        dot = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        t = (cut[:dot + 1] if dot > max_chars // 2 else cut) + " ... (reply trimmed)"
    return t


class OpenAITTS:
    def __init__(self, cfg: dict):
        self.base = str(cfg.get("base_url", "https://api.openai.com/v1")).rstrip("/")
        self.model = str(cfg.get("model", "gpt-4o-mini-tts"))
        self.voice = str(cfg.get("voice", "alloy"))
        self.format = str(cfg.get("format", "mp3"))
        self.key = resolve_key(cfg)

    async def synth(self, text: str) -> tuple[bytes, str]:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        body = {"model": self.model, "voice": self.voice, "input": text, "response_format": self.format}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as http:
            async with http.post(f"{self.base}/audio/speech", json=body, headers=headers) as r:
                if r.status >= 400:
                    raise UserError(f"Speech service returned HTTP {r.status}.", 502)
                data = await r.read()
        mime = {"mp3": "audio/mpeg", "wav": "audio/wav", "opus": "audio/ogg", "aac": "audio/aac",
                "flac": "audio/flac"}.get(self.format, "application/octet-stream")
        return data, mime


class CommandTTS:
    """Run a local program: text on stdin, audio written to {out}."""

    def __init__(self, cfg: dict):
        self.command = str(cfg.get("command", ""))
        self.args = [str(a) for a in cfg.get("args", [])]
        self.mime = str(cfg.get("mime", "audio/wav"))
        self.suffix = str(cfg.get("suffix", ".wav"))

    def _run(self, text: str) -> bytes:
        import shutil

        exe = shutil.which(self.command)
        if not exe:
            raise UserError(f"TTS command not found: {self.command}", 500)
        fd, out = tempfile.mkstemp(suffix=self.suffix, prefix="cv-tts-")
        os.close(fd)
        try:
            args = [a.replace("{out}", out) for a in self.args]
            proc = subprocess.run([exe, *args], input=text.encode("utf-8"), capture_output=True, timeout=120)
            if proc.returncode != 0:
                raise UserError(f"TTS command failed (exit {proc.returncode}).", 500)
            return Path(out).read_bytes()
        finally:
            try:
                os.unlink(out)
            except OSError:
                pass

    async def synth(self, text: str) -> tuple[bytes, str]:
        data = await asyncio.to_thread(self._run, text)
        return data, self.mime


def make_tts(config: Config):
    sec = config.section("tts")
    provider = str(sec.get("provider", "browser")).lower()
    if provider == "openai":
        return "openai", OpenAITTS(config.section("tts", "openai"))
    if provider == "command":
        return "command", CommandTTS(config.section("tts", "command"))
    if provider in ("browser", "none"):
        return provider, None
    raise ValueError(f"unknown tts.provider {provider!r}")
