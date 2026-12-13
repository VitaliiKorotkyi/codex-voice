"""Offline Russian Silero adapter. Only preinstalled, SHA-256 pinned assets load.

No torch.hub, download, cloud service, arbitrary SSML or output file is used.
The official Silero package includes Python model code; its exact hash must be
configured after fetching it from the official models.silero.ai source.
"""
from __future__ import annotations

import hashlib
from html import escape
from pathlib import Path
import re
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent
SPEAKERS = frozenset({'aidar', 'baya', 'kseniya', 'xenia', 'eugene'})
RATES = frozenset({'slow', 'medium', 'fast'})


class SpeechChunk(NamedTuple):
    sample_rate: int
    audio_int16_bytes: bytes
    sample_width: int = 2
    sample_channels: int = 1


def phrases(text, maximum=180):
    """Keep first playback fast without cutting words or flattening punctuation."""
    maximum = max(80, min(int(maximum), 400))
    for sentence in re.split(r'(?<=[.!?…])\s+', str(text).strip()):
        while len(sentence) > maximum:
            boundary = max(sentence.rfind(', ', 0, maximum), sentence.rfind('; ', 0, maximum),
                           sentence.rfind(': ', 0, maximum))
            if boundary < maximum // 2:
                boundary = sentence.rfind(' ', 0, maximum)
            if boundary < 1:
                boundary = maximum
            else:
                boundary += 1
            yield sentence[:boundary].strip()
            sentence = sentence[boundary:].strip()
        if sentence:
            yield sentence


class SileroVoice:
    def __init__(self, config):
        path = Path(config.get('tts_silero_model_path', 'models/silero-v5_6-ru.pt'))
        if not path.is_absolute():
            path = ROOT / path
        expected = str(config.get('tts_silero_sha256', '')).lower()
        if not re.fullmatch(r'[0-9a-f]{64}', expected):
            raise ValueError('The installed official Silero model must have a pinned SHA-256')
        if not path.is_file():
            raise FileNotFoundError('The installed local Silero model is missing')
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest != expected:
            raise ValueError('Local Silero model does not match the reviewed SHA-256')
        self.speaker = str(config.get('tts_speaker', 'eugene'))
        if self.speaker not in SPEAKERS:
            raise ValueError('Unknown installed Russian Silero speaker')
        self.rate = str(config.get('tts_speech_rate', 'medium'))
        if self.rate not in RATES:
            raise ValueError('Use slow, medium or fast for local speech rate')
        self.sample_rate = int(config.get('tts_sample_rate', 24000))
        if self.sample_rate not in {24000, 48000}:
            raise ValueError('Use 24000 or 48000 Hz for this Russian voice')
        self.chunk_chars = int(config.get('tts_chunk_chars', 180))
        import torch
        torch.set_num_threads(max(1, min(int(config.get('tts_threads', 2)), 4)))
        self.torch = torch
        self.model = torch.package.PackageImporter(str(path)).load_pickle('tts_models', 'model')
        self.model.to(torch.device('cpu'))

    def synthesize(self, text):
        for part in phrases(text, self.chunk_chars):
            options = {'speaker': self.speaker, 'sample_rate': self.sample_rate,
                       'put_accent': True, 'put_yo': True}
            # Only a fixed, validated rate is interpolated; the reply cannot
            # inject pauses, URLs, external resources or arbitrary SSML tags.
            if self.rate == 'medium':
                options['text'] = part
            else:
                options['ssml_text'] = '<speak><prosody rate="' + self.rate + '">' + escape(part) + '</prosody></speak>'
            with self.torch.inference_mode():
                audio = self.model.apply_tts(**options)
                pcm = (audio.detach().cpu().clamp(-1, 1) * 32767).to(self.torch.int16).numpy().tobytes()
            yield SpeechChunk(self.sample_rate, pcm)
