"""Pure-Python WAV sound synthesizer, custom tune manager, volume scaler, and Windows audio player."""

from __future__ import annotations

import ctypes
import io
import logging
import math
import mimetypes
from pathlib import Path
import re
import struct
import threading
import time
import wave
import winsound

from app.config import ASSETS_DIR, ensure_dirs

log = logging.getLogger(__name__)

SOUNDS_DIR = ASSETS_DIR / "sounds"
CUSTOM_SOUNDS_DIR = SOUNDS_DIR / "custom"
SOUND_PACK_VERSION = "v2_soft"
SAMPLE_RATE = 22050
MAX_CUSTOM_BYTES = 5 * 1024 * 1024  # 5 MB limit per clip
ALLOWED_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".aac", ".wma"}

# Hold strong reference to active SND_MEMORY buffer while Windows plays asynchronously
_PLAY_LOCK = threading.Lock()
_ACTIVE_SOUND_BUF: bytes | None = None

SOUND_CATALOG: list[dict[str, str]] = [
    {"id": "goal_anthem", "label": "Goal Fanfare (Rising Triad)", "kind": "custom"},
    {"id": "red_card_buzzer", "label": "Red Card (Double Alert Whistle)", "kind": "custom"},
    {"id": "var_disallowed", "label": "VAR Disallowed (Descending Cancel)", "kind": "custom"},
    {"id": "whistle_kickoff", "label": "Referee Whistle (Kick-off / HT)", "kind": "custom"},
    {"id": "wicket_strike", "label": "Cricket Wicket (Strike + Ping)", "kind": "custom"},
    {"id": "milestone_fanfare", "label": "Milestone 50/100 (Golden Arpeggio)", "kind": "custom"},
    {"id": "triple_chime", "label": "Full-Time / Result (Triple Bell)", "kind": "custom"},
    {"id": "soft_ping", "label": "Soft Ping (Low-Key Pop)", "kind": "custom"},
    {"id": "win_notify", "label": "Windows Notify", "kind": "win", "path": r"C:\Windows\Media\Windows Notify.wav"},
    {"id": "win_msg", "label": "Windows Messaging", "kind": "win", "path": r"C:\Windows\Media\Windows Notify Messaging.wav"},
    {"id": "win_chimes", "label": "Windows Chimes", "kind": "win", "path": r"C:\Windows\Media\chimes.wav"},
    {"id": "win_ding", "label": "Windows Ding", "kind": "win", "path": r"C:\Windows\Media\ding.wav"},
    {"id": "win_default", "label": "Windows Default Toast Sound", "kind": "win_toast"},
    {"id": "silent", "label": "Silent (No Sound)", "kind": "silent"},
]


def _adsr(t: float, dur: float, attack: float = 0.015, release: float = 0.09) -> float:
    if t < attack:
        return t / max(1e-6, attack)
    if t > dur - release:
        return max(0.0, (dur - t) / max(1e-6, release))
    return 1.0


def _synth_notes(
    notes: list[tuple[float, float, float, float]],
    harmonics: tuple[float, ...] = (1.0, 0.25, 0.08),
    peak_gain: float = 0.34,
) -> bytes:
    """Synthesize smooth studio-level polyphonic/sequential notes."""
    total_dur = max(s + d for s, d, _, _ in notes) + 0.05
    n_samples = int(total_dur * SAMPLE_RATE)
    buf = [0.0] * n_samples

    for start_s, dur_s, freq, vol in notes:
        i0 = int(start_s * SAMPLE_RATE)
        i1 = min(n_samples, int((start_s + dur_s) * SAMPLE_RATE))
        for idx in range(i0, i1):
            t = (idx - i0) / SAMPLE_RATE
            env = _adsr(t, dur_s)
            val = 0.0
            for h_idx, h_amp in enumerate(harmonics, start=1):
                val += h_amp * math.sin(2.0 * math.pi * freq * h_idx * t)
            buf[idx] += val * env * vol

    peak = max((abs(x) for x in buf), default=1.0)
    scale = peak_gain / max(1e-6, peak)
    pcm = bytearray()
    for x in buf:
        s = max(-32767, min(32767, int(x * scale * 32767)))
        pcm.extend(struct.pack("<h", s))
    return bytes(pcm)


def _synth_whistle(segments: list[tuple[float, float, float]], peak_gain: float = 0.28) -> bytes:
    """Synthesize a warm, non-piercing referee trill whistle."""
    total_dur = max(s + d for s, d, _ in segments) + 0.05
    n_samples = int(total_dur * SAMPLE_RATE)
    buf = [0.0] * n_samples

    for start_s, dur_s, base_freq in segments:
        i0 = int(start_s * SAMPLE_RATE)
        i1 = min(n_samples, int((start_s + dur_s) * SAMPLE_RATE))
        for idx in range(i0, i1):
            t = (idx - i0) / SAMPLE_RATE
            env = _adsr(t, dur_s, attack=0.015, release=0.06)
            f = base_freq + 95.0 * math.sin(2.0 * math.pi * 34.0 * t)
            val = 0.78 * math.sin(2.0 * math.pi * f * t) + 0.14 * math.sin(2.0 * math.pi * (f * 2.0) * t)
            buf[idx] += val * env

    peak = max((abs(x) for x in buf), default=1.0)
    scale = peak_gain / max(1e-6, peak)
    pcm = bytearray()
    for x in buf:
        s = max(-32767, min(32767, int(x * scale * 32767)))
        pcm.extend(struct.pack("<h", s))
    return bytes(pcm)


def _write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm)


def ensure_sounds() -> Path:
    """Generate/refresh balanced .wav notification effects in assets/sounds/."""
    ensure_dirs()
    SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
    CUSTOM_SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
    ver_file = SOUNDS_DIR / ".pack_version"
    cur_ver = ver_file.read_text(encoding="utf-8").strip() if ver_file.exists() else ""
    rebuild = cur_ver != SOUND_PACK_VERSION

    recipes: dict[str, bytes] = {
        "goal_anthem": _synth_notes(
            [(0.00, 0.13, 523.25, 0.75), (0.11, 0.13, 659.25, 0.8), (0.22, 0.13, 783.99, 0.85), (0.33, 0.36, 1046.50, 0.9)],
            peak_gain=0.34,
        ),
        "red_card_buzzer": _synth_whistle([(0.00, 0.17, 1850.0), (0.23, 0.28, 1720.0)], peak_gain=0.26),
        "var_disallowed": _synth_notes(
            [(0.00, 0.15, 587.33, 0.8), (0.16, 0.15, 466.16, 0.8), (0.32, 0.30, 349.23, 0.85)],
            harmonics=(1.0, 0.15),
            peak_gain=0.32,
        ),
        "whistle_kickoff": _synth_whistle([(0.00, 0.32, 1950.0)], peak_gain=0.26),
        "wicket_strike": _synth_notes(
            [(0.00, 0.08, 190.0, 0.9), (0.04, 0.16, 880.00, 0.8), (0.15, 0.26, 1174.66, 0.85)],
            peak_gain=0.32,
        ),
        "milestone_fanfare": _synth_notes(
            [(0.00, 0.11, 587.33, 0.7), (0.10, 0.11, 739.99, 0.75), (0.20, 0.11, 880.00, 0.8), (0.30, 0.32, 1174.66, 0.88)],
            peak_gain=0.32,
        ),
        "triple_chime": _synth_notes(
            [(0.00, 0.18, 880.00, 0.75), (0.19, 0.18, 880.00, 0.75), (0.38, 0.36, 1046.50, 0.85)],
            harmonics=(1.0, 0.18),
            peak_gain=0.30,
        ),
        "soft_ping": _synth_notes(
            [(0.00, 0.16, 783.99, 0.65)],
            harmonics=(1.0, 0.10),
            peak_gain=0.26,
        ),
    }

    for sid, pcm in recipes.items():
        p = SOUNDS_DIR / f"{sid}.wav"
        if rebuild or not p.exists():
            _write_wav(p, pcm)
    if rebuild:
        ver_file.write_text(SOUND_PACK_VERSION, encoding="utf-8")
    return SOUNDS_DIR


def list_custom_sounds() -> list[dict[str, str]]:
    """Return user-uploaded custom tunes stored in assets/sounds/custom/."""
    ensure_sounds()
    items: list[dict[str, str]] = []
    for p in sorted(CUSTOM_SOUNDS_DIR.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_file() or p.suffix.lower() not in ALLOWED_EXTS:
            continue
        nice = p.stem.replace("_", " ").replace("-", " ").strip()
        items.append(
            {
                "id": f"custom:{p.name}",
                "filename": p.name,
                "label": f"Custom: {nice} ({p.suffix.lower().lstrip('.')})",
                "kind": "user_custom",
            }
        )
    return items


def list_all_sounds() -> list[dict[str, str]]:
    """Return user custom tunes first, followed by built-in catalog."""
    return list_custom_sounds() + list(SOUND_CATALOG)


def save_custom_sound(filename: str, data: bytes, custom_label: str = "") -> dict[str, str]:
    """Validate and save a user-uploaded notification audio clip."""
    ensure_sounds()
    orig = Path(filename)
    ext = orig.suffix.lower()
    if ext not in ALLOWED_EXTS:
        raise ValueError(f"Unsupported audio format '{ext}'. Use .mp3, .wav, .m4a, .ogg, .aac, or .wma.")
    if not data or len(data) > MAX_CUSTOM_BYTES:
        raise ValueError("Audio file must be non-empty and under 5 MB.")

    raw_stem = custom_label.strip() or orig.stem
    safe_stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_stem).strip("_")[:48] or "custom_tune"
    target = CUSTOM_SOUNDS_DIR / f"{safe_stem}{ext}"
    # Avoid unintended path escape
    if target.resolve().parent != CUSTOM_SOUNDS_DIR.resolve():
        raise ValueError("Invalid filename.")

    target.write_bytes(data)
    nice = safe_stem.replace("_", " ").replace("-", " ").strip()
    return {
        "id": f"custom:{target.name}",
        "filename": target.name,
        "label": f"Custom: {nice} ({ext.lstrip('.')})",
        "kind": "user_custom",
    }


def delete_custom_sound(sound_id: str) -> bool:
    """Delete a user-uploaded custom tune by its `custom:<filename>` ID."""
    if not sound_id.startswith("custom:"):
        return False
    fname = Path(sound_id[7:]).name
    target = CUSTOM_SOUNDS_DIR / fname
    if target.exists() and target.is_file() and target.resolve().parent == CUSTOM_SOUNDS_DIR.resolve():
        target.unlink()
        return True
    return False


def resolve_sound_file(sound_id: str) -> tuple[Path, str] | None:
    """Return (Path, mime_type) for built-in or custom uploaded sounds, or None for win_default/silent."""
    ensure_sounds()
    if sound_id.startswith("custom:"):
        fname = Path(sound_id[7:]).name
        p = CUSTOM_SOUNDS_DIR / fname
        if p.exists() and p.is_file() and p.suffix.lower() in ALLOWED_EXTS:
            mime, _ = mimetypes.guess_type(str(p))
            return p, (mime or "application/octet-stream")
        return None

    for item in SOUND_CATALOG:
        if item["id"] == sound_id:
            if item["kind"] == "custom":
                p = SOUNDS_DIR / f"{sound_id}.wav"
                return (p, "audio/wav") if p.exists() else None
            if item["kind"] == "win":
                p = Path(item["path"])
                return (p, "audio/wav") if p.exists() else None
            return None
    return None


def resolve_sound_wav(sound_id: str) -> Path | None:
    res = resolve_sound_file(sound_id)
    if not res:
        return None
    return res[0]


def _scale_wav_bytes(wav_bytes: bytes, volume_pct: int) -> bytes:
    """Scale 16-bit PCM WAV bytes cleanly in memory according to volume_pct (5..100)."""
    vol = max(0.05, min(1.0, volume_pct / 100.0))
    if vol >= 0.99:
        return wav_bytes
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as rf:
            params = rf.getparams()
            if params.sampwidth != 2:
                return wav_bytes
            frames = rf.readframes(params.nframes)
        count = len(frames) // 2
        samples = struct.unpack(f"<{count}h", frames)
        scaled = struct.pack(f"<{count}h", *(max(-32767, min(32767, int(s * vol))) for s in samples))
        out = io.BytesIO()
        with wave.open(out, "wb") as wf:
            wf.setparams(params)
            wf.writeframes(scaled)
        return out.getvalue()
    except Exception:
        return wav_bytes


def _play_mci_clip(path: Path, volume_pct: int) -> None:
    """Play MP3/M4A/OGG/WMA via Windows winmm MCI with volume control."""
    winmm = ctypes.windll.winmm
    alias = f"fn_{threading.get_ident()}_{int(time.time() * 1000) % 100000}"
    buf = ctypes.create_unicode_buffer(64)
    vol_val = max(50, min(1000, int(volume_pct) * 10))
    try:
        err = winmm.mciSendStringW(f'open "{path}" type mpegvideo alias {alias}', buf, 63, 0)
        if err != 0:
            return
        winmm.mciSendStringW(f"setaudio {alias} volume to {vol_val}", buf, 63, 0)
        winmm.mciSendStringW(f"play {alias} wait", buf, 63, 0)
    except Exception as exc:
        log.debug("MCI playback error: %s", exc)
    finally:
        winmm.mciSendStringW(f"close {alias}", buf, 63, 0)


def play_sound_async(sound_id: str, volume: int = 40, delay_sec: float = 0.0) -> None:
    """Play a WAV or MP3/M4A sound asynchronously at the configured volume."""
    global _ACTIVE_SOUND_BUF
    if sound_id in ("silent", "win_default"):
        return
    resolved = resolve_sound_file(sound_id)
    if not resolved:
        return
    path, _ = resolved
    if delay_sec > 0:
        time.sleep(delay_sec)

    if path.suffix.lower() == ".wav":
        try:
            raw = path.read_bytes()
            scaled = _scale_wav_bytes(raw, volume)
            with _PLAY_LOCK:
                _ACTIVE_SOUND_BUF = scaled
                winsound.PlaySound(_ACTIVE_SOUND_BUF, winsound.SND_MEMORY | winsound.SND_ASYNC)
        except Exception as exc:
            log.debug("winsound playback failed for %s: %s", sound_id, exc)
    else:
        threading.Thread(target=_play_mci_clip, args=(path, volume), daemon=True).start()
