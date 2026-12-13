"""Queued offline Russian speech. Audio stays in memory and on this device.

Requires piper-tts==1.9.1 and an already downloaded Russian ONNX voice/config.
say() queues a bounded reply, wait(timeout) waits for playback and echo cooldown,
and close() drops pending replies and stops the current reply between PCM blocks.
The caller must discard microphone frames while speaking_event is set and reset
its speech recognizer afterwards. This intentionally does not implement barge-in.
"""

from __future__ import annotations

import json
from collections import OrderedDict
import logging
from pathlib import Path
import queue
import re
import threading
import time

ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger("codex-voice.speech")


def speech_text(value: str, max_chars: int = 700) -> str:
    """Keep a concise spoken explanation instead of reading Markdown/code aloud."""
    text = str(value)[:50_000]
    had_code = bool(re.search(r"```|~~~", text))
    text = re.sub(r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)", " ", text, flags=re.S)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", "ссылка", text)
    text = re.sub(r"(?m)^\s*\|.*$", " ", text)
    text = re.sub(r"(?m)^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)", "", text)
    text = re.sub(r"(?m)^\s*[-*_]{3,}\s*$", " ", text)
    text = re.sub(r"<[^>]{1,200}>", " ", text)
    text = text.replace("`", "").replace("**", "").replace("__", "")
    text = " ".join("".join(c if ord(c) >= 32 else " " for c in text).split())
    if not text and had_code:
        text = "В ответе есть фрагмент кода. Могу объяснить его словами."
    maximum = max(100, min(int(max_chars), 2000))
    if len(text) > maximum:
        ending = " Могу рассказать подробнее."
        limit = maximum - len(ending)
        boundary = max(text.rfind(". ", 0, limit), text.rfind("! ", 0, limit), text.rfind("? ", 0, limit))
        text = text[:boundary + 1] if boundary >= limit // 2 else text[:limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "."
        text += ending
    return text


class SpeechOutput:
    def __init__(self, config, speaking_event, *, on_error=None, on_status=None):
        self.config = dict(config)
        self.speaking_event = speaking_event
        self.on_error, self.on_status = on_error, on_status
        self.last_error = None
        self._stop = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._lifecycle = threading.Lock()
        self._queue = queue.Queue(maxsize=max(1, min(int(config.get("tts_queue_size", 8)), 20)))
        self._voice = None
        self._cache = OrderedDict()
        self._cache_phrases = frozenset(str(item) for item in config.get('tts_cache_phrases', [
            'Я на связи. Позови меня: Кодекс.', 'Привет! Как проходит твой день?',
            'Привет! Чем займёмся?', 'Да, я здесь. Слушаю.', 'Хорошо, разберусь.',
            'Голосовой помощник готов.', 'Слушаю вас.', 'Я здесь. Как проходит твой день?',
            'Принял. Начинаю.', 'Секунду.']))
        self._cache_size = 0
        self._thread = threading.Thread(target=self._run, name="local-russian-tts", daemon=True)
        self._thread.start()

    def _status(self, **values):
        if self.on_status:
            try:
                self.on_status(**values)
            except Exception:
                LOGGER.warning("Speech status callback failed")

    def _error(self, message):
        self.last_error = message
        LOGGER.error("%s", message)
        self._status(tts_state="error", tts_last_error=message)
        if self.on_error:
            try:
                self.on_error(message)
            except Exception:
                LOGGER.warning("Speech error callback failed")

    def say(self, text):
        prepared = speech_text(text, self.config.get("tts_max_chars", 700))
        if not prepared:
            return False
        with self._lifecycle:
            if self._stop.is_set():
                return False
            try:
                self._queue.put_nowait(prepared)
            except queue.Full:
                full = True
            else:
                # Gate capture before say() returns, including the time spent
                # waiting for synthesis/playback or an earlier queued reply.
                self.speaking_event.set()
                self._idle.clear()
                return True
        if full:
            self._error("Speech queue is full; reply was not spoken")
        return False

    def wait(self, timeout=None):
        return self._idle.wait(timeout)

    def close(self):
        with self._lifecycle:
            self._stop.set()
            while True:
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                except queue.Empty:
                    break
        self._thread.join(timeout=5)
        return not self._thread.is_alive()

    def _load_voice(self):
        # Imports never download packages/models. Only CPU inference is enabled.
        engine = self.config.get('tts_engine', 'piper')
        if engine == 'silero':
            from silero_voice import SileroVoice
            return SileroVoice(self.config)
        if engine != 'piper':
            raise ValueError('Unknown configured local TTS engine')
        import onnxruntime as ort
        from piper_tts import PiperVoice
        from piper_tts.config import PiperConfig
        model = Path(self.config.get("tts_model_path", "models/ru_RU-irina-medium.onnx"))
        if not model.is_absolute():
            model = ROOT / model
        voice_config = Path(str(model) + ".json")
        if not model.is_file() or not voice_config.is_file():
            raise FileNotFoundError("Local Russian Piper model/config is missing")
        with voice_config.open(encoding="utf-8-sig") as stream:
            model_config = json.load(stream)
        if model_config.get("espeak", {}).get("voice") != "ru":
            raise ValueError("This adapter expects a local Russian Piper voice")
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, min(int(self.config.get("tts_threads", 2)), 2))
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        session = ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
        return PiperVoice(session=session, config=PiperConfig.from_dict(model_config), download_dir=model.parent)

    def _chunks(self, text):
        if text in self._cache:
            self._cache.move_to_end(text)
            yield from self._cache[text]
            return
        cached, total = [], 0
        for chunk in self._voice.synthesize(text):
            if text in self._cache_phrases:
                total += len(chunk.audio_int16_bytes)
                if total <= 2_000_000:
                    cached.append(chunk)
            yield chunk
        # Cache only known utility phrases, never private user/model replies.
        if cached and total <= 2_000_000 and text in self._cache_phrases:
            while self._cache and (self._cache_size + total > 8_000_000 or len(self._cache) >= 12):
                _, removed = self._cache.popitem(last=False)
                self._cache_size -= sum(len(item.audio_int16_bytes) for item in removed)
            self._cache[text] = tuple(cached)
            self._cache_size += total

    def _speak(self, text):
        import sounddevice as sd
        started = time.monotonic()
        if self._voice is None:
            self._status(tts_state="loading")
            self._voice = self._load_voice()
        self._status(tts_state="speaking", tts_last_error=None)
        self.last_error = None
        # Streaming sentence-by-sentence avoids creating a WAV file or waiting
        # for the entire answer before playback starts. No system volume changes.
        first, wrote_audio = True, False
        for chunk in self._chunks(text):
            if self._stop.is_set():
                break
            if chunk.sample_width != 2 or chunk.sample_channels != 1:
                raise ValueError("Unexpected Piper PCM format")
            pcm = chunk.audio_int16_bytes
            if not pcm:
                continue
            with sd.RawOutputStream(samplerate=chunk.sample_rate, channels=1, dtype="int16",
                                    device=self.config.get("tts_output_device")) as output:
                for offset in range(0, len(pcm), 4096):
                    if self._stop.is_set():
                        break
                    output.write(pcm[offset:offset + 4096])
                    wrote_audio = True
                    if first:
                        self._status(tts_first_audio_ms=round((time.monotonic() - started) * 1000),
                                     tts_engine=self.config.get('tts_engine', 'piper'))
                        first = False
        if not wrote_audio and not self._stop.is_set():
            raise ValueError('Local synthesis produced no playable audio')
        self._status(tts_total_ms=round((time.monotonic() - started) * 1000))

    def _run(self):
        try:
            if self.config.get('tts_preload', False):
                try:
                    self._status(tts_state='loading')
                    self._voice = self._load_voice()
                    # The model loads alongside Vosk/backend startup. Synthesis
                    # here is silent and has no interaction with system volume.
                    for phrase in ('Я на связи. Позови меня: Кодекс.', 'Привет! Как проходит твой день?', 'Слушаю вас.'):
                        if self._stop.is_set():
                            break
                        list(self._chunks(phrase))
                    self._status(tts_state='ready')
                except Exception as error:
                    self._error(f'Local speech preloading failed ({type(error).__name__})')
            while not self._stop.is_set():
                try:
                    text = self._queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                if self._stop.is_set():
                    self._queue.task_done()
                    break
                self.speaking_event.set()
                try:
                    self._speak(text)
                except Exception as error:
                    # Do not log the reply, phonemes or audio on a failure.
                    self._error(f"Local speech synthesis/playback failed ({type(error).__name__})")
                finally:
                    cooldown = max(0, min(float(self.config.get("tts_cooldown_seconds", 0.4)), 2))
                    self._stop.wait(cooldown)
                    self._queue.task_done()
                    with self._lifecycle:
                        pending = not self._queue.empty()
                        if not pending:
                            self.speaking_event.clear()
                            self._idle.set()
                    self._status(tts_state="queued" if pending else "idle", tts_queue_depth=self._queue.qsize())
        finally:
            with self._lifecycle:
                self._stop.set()
                self.speaking_event.clear()
                self._idle.set()

