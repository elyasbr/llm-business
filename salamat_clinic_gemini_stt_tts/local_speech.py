"""Local speech models, turn detection and voice-specific text normalization."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from math import ceil
from pathlib import Path
import re
from threading import Lock
from urllib.request import urlopen
import shutil

from clinic_i18n import LANGUAGE_PROMPT, normalize_digits, normalize_persian_text

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512
FRAME_BYTES = FRAME_SAMPLES * 2
FRAME_MS = FRAME_SAMPLES * 1000 // SAMPLE_RATE
VOICES = {"fa": "fa_IR-amir-medium", "en": "en_US-ljspeech-medium"}
VOICE_ROOTS = {"fa": "fa/fa_IR/amir/medium", "en": "en/en_US/ljspeech/medium"}
SILERO_URL = "https://raw.githubusercontent.com/snakers4/silero-vad/v6.2.1/src/silero_vad/data/silero_vad.onnx"


def download_vad(vad: Path) -> None:
    if vad.is_file():
        return
    vad.parent.mkdir(parents=True, exist_ok=True)
    partial = vad.with_suffix(".part")
    try:
        with urlopen(SILERO_URL, timeout=60) as response, partial.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        partial.replace(vad)
    finally:
        partial.unlink(missing_ok=True)


def download_models(folder: Path, whisper_size: str) -> None:
    """Prepare files explicitly on a machine with access to the model hosts."""
    from huggingface_hub import hf_hub_download, snapshot_download

    folder.mkdir(parents=True, exist_ok=True)
    snapshot_download(
        f"Systran/faster-whisper-{whisper_size}", local_dir=folder / "whisper",
        allow_patterns=["*.json", "model.bin", "vocabulary.*", "README.md"],
    )
    for lang, voice in VOICES.items():
        for filename in (f"{voice}.onnx", f"{voice}.onnx.json", "MODEL_CARD"):
            hf_hub_download("rhasspy/piper-voices", f"{VOICE_ROOTS[lang]}/{filename}", local_dir=folder / "voices")

    download_vad(folder / "silero_vad.onnx")


class SpeechUnavailable(RuntimeError):
    def __init__(self, stage: str, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.stage = stage
        self.status_code = status_code


@dataclass(frozen=True)
class Turn:
    pcm: bytes
    during_playback: bool
    truncated: bool


class TurnDetector:
    """Frame-based speech detection with stricter thresholds during playback."""

    def __init__(self, *, barge_ms: int = 416, noise_floor: float = 0.004, end_silence_ms: int = 544) -> None:
        self.start_frames = ceil(128 / FRAME_MS)
        self.barge_frames = ceil(barge_ms / FRAME_MS)
        self.end_frames = ceil(end_silence_ms / FRAME_MS)
        self.max_frames = ceil(16000 / FRAME_MS)
        self.noise_floor = noise_floor
        self.reset()

    def reset(self) -> None:
        self.preroll = deque(maxlen=max(self.barge_frames, self.start_frames) + 5)
        self.frames: list[bytes] = []
        self.consecutive = 0
        self.trailing = 0
        self.overlap = False

    def force_commit(self) -> Turn | None:
        if not self.frames:
            return None
        turn = Turn(b"".join(self.frames), self.overlap, False)
        self.reset()
        return turn

    def push(self, pcm: bytes, probability: float, rms: float, playback: bool) -> tuple[bool, Turn | None]:
        if not self.frames:
            self.preroll.append(pcm)
            audible = probability >= (0.75 if playback else 0.55) and rms >= self.noise_floor * (3 if playback else 1)
            if audible:
                self.consecutive += 1
                self.overlap = self.overlap or playback
            else:
                self.consecutive = 0
                self.overlap = False
            required = self.barge_frames if self.overlap else self.start_frames
            if self.consecutive < required:
                return False, None
            frames = list(self.preroll)
            self.frames = frames[-(self.consecutive + 5):]
            return True, None

        self.frames.append(pcm)
        if probability < 0.30 or rms < self.noise_floor:
            self.trailing += 1
        elif probability >= 0.40:
            self.trailing = 0
        truncated = len(self.frames) >= self.max_frames and self.trailing < self.end_frames
        if self.trailing < self.end_frames and not truncated:
            return False, None
        tail = max(0, self.trailing - 3)
        frames = self.frames[:-tail] if tail else self.frames
        turn = Turn(b"".join(frames), self.overlap, truncated)
        self.reset()
        return False, turn


class SileroStream:
    """Recurrent ONNX state and 64-sample context belong to one caller."""

    def __init__(self, session, np) -> None:
        self.session, self.np = session, np
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.context = np.zeros((1, 64), dtype=np.float32)
        self.rate = np.asarray(SAMPLE_RATE, dtype=np.int64)

    def __call__(self, pcm: bytes) -> tuple[float, float]:
        samples = self.np.frombuffer(pcm, dtype="<i2").astype(self.np.float32) / 32768
        source = self.np.concatenate((self.context, samples[None, :]), axis=1)
        output, self.state = self.session.run(None, {"input": source, "state": self.state, "sr": self.rate})
        self.context = source[:, -64:]
        return float(output.item()), float(self.np.sqrt(self.np.mean(samples * samples)))


def load_silero(path: Path):
    import onnxruntime as ort

    if not path.is_file():
        raise FileNotFoundError(f"Prepare or copy the Silero model first. Missing {path}")
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
    if {entry.name for entry in session.get_inputs()} != {"input", "state", "sr"}:
        raise ValueError("Use the Silero ONNX model installed by the preparation command.")
    return session


# Preserve leading zeros when Whisper spells a phone or national ID digit by digit.
_DIGITS = {
    "صفر": "0", "یک": "1", "دو": "2", "سه": "3", "چهار": "4", "پنج": "5", "شش": "6",
    "هفت": "7", "هشت": "8", "نه": "9", "zero": "0", "oh": "0", "one": "1",
    "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
    "eight": "8", "nine": "9",
}
_DIGIT_RUN = re.compile(r"(?<!\w)(?:\d+|" + "|".join(_DIGITS) + r")(?:[\s,،.-]+(?:\d+|" + "|".join(_DIGITS) + r"))*(?!\w)", re.I)
_CODE_PREFIX_RE = re.compile(
    r"(?<!\w)(nobat|نوبت|کد پیگیری|شماره|slot|اسلات)[\s-]+((?:\d+|"
    + "|".join(_DIGITS)
    + r")(?:[\s,،.-]+(?:\d+|"
    + "|".join(_DIGITS)
    + r"))*)(?!\w)",
    re.I,
)


def normalize_transcript(text: str) -> str:
    text = normalize_digits(text)

    def join_digits(match: re.Match[str]) -> str:
        parts = re.findall(r"\w+", match[0].lower())
        joined = "".join(_DIGITS.get(part, part) for part in parts)
        return joined if len(joined) in (10, 11) and joined.isascii() and joined.isdigit() else match[0]

    def join_code(match: re.Match[str]) -> str:
        prefix, raw_digits = match[1], match[2]
        parts = re.findall(r"\w+", raw_digits.lower())
        joined = "".join(_DIGITS.get(part, part) for part in parts)
        if not (joined.isascii() and joined.isdigit()):
            return match[0]
        p_low = prefix.lower()
        if p_low in {"slot", "اسلات"} and 3 <= len(joined) <= 7:
            return f"SLOT-{joined}"
        if p_low == "شماره" and not (4 <= len(joined) <= 7 and re.search(r"\b(?:cancel|cancellation)\b|لغو|کنسل", text, re.I)):
            return match[0]
        if p_low in {"nobat", "نوبت", "کد پیگیری", "شماره"} and 4 <= len(joined) <= 7:
            return f"NOBAT-{joined}"
        return match[0]

    text = _DIGIT_RUN.sub(join_digits, text)
    text = _CODE_PREFIX_RE.sub(join_code, text)
    text = re.sub(r"\b(slot|nobat)[\s-]+(\d{3,7})\b", r"\1-\2", text, flags=re.I)
    text = re.sub(r"(?:کد پیگیری|نوبت)[\s-]+(\d{4,7})\b", r"NOBAT-\1", text)
    if re.search(r"\b(?:cancel|cancellation)\b|لغو|کنسل", text, re.I):
        text = re.sub(r"شماره\s+(\d{4,7})\b", r"NOBAT-\1", text)
    return text.strip()


def voice_confirmation(text: str, language: str | None) -> str | None:
    value = normalize_persian_text(re.sub(r"[^\w\s‌]", " ", text))
    if language == "en":
        if value in {"yes i confirm", "yes confirm the booking", "i confirm the booking"}:
            return "Yes, I confirm"
        if value in {"no", "no thank you", "do not book"}:
            return "No"
    else:
        value = value.replace("تأیید", "تایید")
        if value in {"بله تایید می کنم", "بله تایید میکنم", "بله نوبت را ثبت کنید"}:
            return "بله، تأیید می‌کنم"
        if value in {"خیر", "نه", "خیر ثبت نکنید"}:
            return "خیر"
    return None


def speech_lines(text: str):
    for line in re.split(r"[\n|]+", text):
        line = re.sub(r"^[^\w]+", "", line.strip()).replace("*", "")
        line = re.sub(r"\b\d{10,11}\b", lambda m: " ".join(m[0]), line)
        if line:
            yield line


class LocalSpeech:
    def __init__(
        self, folder: Path, device: str = "cpu", threads: int = 4,
        *, fa_voice: Path | None = None, en_voice: Path | None = None,
    ) -> None:
        import numpy as np
        from faster_whisper import WhisperModel
        from piper import PiperVoice

        self.np = np
        whisper = folder / "whisper"
        paths = {
            "fa": fa_voice or folder / "voices" / VOICE_ROOTS["fa"] / f"{VOICES['fa']}.onnx",
            "en": en_voice or folder / "voices" / VOICE_ROOTS["en"] / f"{VOICES['en']}.onnx",
        }
        vad = folder / "silero_vad.onnx"
        required = [whisper / name for name in ("model.bin", "tokenizer.json", "config.json")]
        required += [vad, *paths.values(), *(Path(f"{path}.json") for path in paths.values())]
        missing = [str(path) for path in required if not path.is_file()]
        if missing:
            raise FileNotFoundError("Prepare or copy the models first. Missing " + ", ".join(missing))

        self.whisper = WhisperModel(str(whisper), device=device, cpu_threads=threads,
                                    compute_type="int8" if device == "cpu" else "float16", local_files_only=True)
        self.voices = {lang: PiperVoice.load(str(path)) for lang, path in paths.items()}
        self.tts_lock = Lock()
        self.vad = load_silero(vad)
        self.opening = [
            self.synthesize(line, lang) for lang, line in zip(("fa", "en"), LANGUAGE_PROMPT.splitlines())
        ]

    def new_vad(self) -> SileroStream:
        return SileroStream(self.vad, self.np)

    async def transcribe_turn(self, audio: bytes, language: str | None) -> str:
        return await asyncio.to_thread(self.transcribe, audio, language)

    async def speak(self, text: str, language: str | None):
        if language is None and text == LANGUAGE_PROMPT:
            for chunk in self.opening:
                yield chunk
            return
        for line in speech_lines(text):
            yield await asyncio.to_thread(self.synthesize, line, language or "fa")

    def transcribe(self, audio: bytes, language: str | None) -> str:
        samples = self.np.frombuffer(audio, dtype="<i2").astype(self.np.float32) / 32768
        segments, _ = self.whisper.transcribe(
            samples, language=language, beam_size=1, temperature=0,
            condition_on_previous_text=False, no_speech_threshold=0.6,
        )
        return normalize_transcript(" ".join(
            segment.text.strip() for segment in segments if not (
                segment.no_speech_prob > 0.6 and segment.avg_logprob < -0.75
            )
        ))

    def synthesize(self, text: str, language: str) -> tuple[int, bytes]:
        with self.tts_lock:
            chunks = list(self.voices[language].synthesize(text))
        if not chunks:
            return 22050, b""
        return chunks[0].sample_rate, b"".join(chunk.audio_int16_bytes for chunk in chunks)
