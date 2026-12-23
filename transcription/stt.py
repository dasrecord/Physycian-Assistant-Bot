"""
transcription/stt.py
Local speech-to-text — uses mlx-whisper on Apple Silicon (GPU, 3-5x faster)
and falls back to faster-whisper on CPU automatically.

Speaker diarization: pause-based heuristic labels turns as Dr: / Pt:
so the LLM can accurately attribute speech to the correct SOAP sections.
"""

import os
import shutil
import subprocess
import platform
import threading
import numpy as np
from config import WHISPER_MODEL, ENABLE_TRANSCRIPT_CORRECTION
from vocab.prompts import build_whisper_prompt
from vocab.corrector import correct_transcript

# ── Ensure ffmpeg is on PATH (static-ffmpeg provides a pre-built binary) ─────
try:
    import static_ffmpeg
    static_ffmpeg.add_paths()
except ImportError:
    pass  # fall back to system ffmpeg if static-ffmpeg not installed

# ── Speaker-diarization settings ─────────────────────────────────────────────
_SPEAKER_GAP_S      = 0.6   # pause ≥ this → candidate for speaker change
_MIN_SPEAKER_HOLD_S = 3.0   # stay on same speaker for at least this long before flipping
_START_SPEAKER      = "Dr"  # doctor typically opens the consultation

# ── Medical vocabulary priming prompt (built dynamically per visit_type) ─────
# Default fallback prompt used when no visit_type is passed in.
_MEDICAL_PROMPT = build_whisper_prompt(visit_type=None)


_SR = 16000
_LIVE_COMMIT_S = 30.0  # min uncommitted audio before live segments are committed
_LIVE_TAIL_S   = 5.0   # never commit segments ending this close to the live edge

# Repos that don't follow the "whisper-{size}-mlx" naming convention.
_MLX_REPOS = {
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    "turbo":          "mlx-community/whisper-large-v3-turbo",
}


def _summarize_ffmpeg_error(exc: Exception) -> str:
    """Keep the actionable tail of ffmpeg stderr, not the long banner."""
    msg = str(exc)
    lines = [ln.strip() for ln in msg.splitlines() if ln.strip()]
    if not lines:
        return msg

    banner_prefixes = (
        "ffmpeg version",
        "copyright",
        "built with",
        "configuration:",
        "libav",
    )
    filtered = []
    for ln in lines:
        low = ln.lower()
        if low.startswith(banner_prefixes):
            continue
        filtered.append(ln)

    if not filtered:
        return lines[-1]
    return " | ".join(filtered[-3:])


def _correction_callback_holder():
    """Module-level slot for an optional callback invoked with the corrections
    log after each transcribe() call. Wired by main.py to emit a socket event."""
    return _correction_callback_holder.cb if hasattr(_correction_callback_holder, "cb") else None


def set_correction_callback(cb):
    _correction_callback_holder.cb = cb


def _ffmpeg() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def _load_audio(audio_path: str) -> np.ndarray:
    """Decode once to 16 kHz float32, shape (2, n). Mono sources come back with identical channels."""
    r = subprocess.run(
        [_ffmpeg(), "-nostdin", "-threads", "0", "-i", audio_path,
         "-f", "f32le", "-ac", "2", "-ar", str(_SR), "-"],
        capture_output=True, stdin=subprocess.DEVNULL,
    )
    if r.returncode == 0 and r.stdout:
        return np.frombuffer(r.stdout, np.float32).reshape(-1, 2).T
    ffmpeg_err = r.stderr.decode("utf-8", "replace")
    # PyAV (bundled with faster-whisper) tolerates some truncated webm files ffmpeg rejects.
    try:
        from faster_whisper.audio import decode_audio
        left, right = decode_audio(audio_path, sampling_rate=_SR, split_stereo=True)
        return np.stack([left, right]).astype(np.float32, copy=False)
    except Exception:
        raise RuntimeError(f"Failed to decode audio: {_summarize_ffmpeg_error(Exception(ffmpeg_err))}")


def _is_stereo(audio: np.ndarray) -> bool:
    """True only when L/R genuinely differ (phone-call capture), not an upmixed mono source."""
    return audio.shape[1] > 0 and not np.allclose(audio[0], audio[1], atol=1e-4)


def _diarize(segments, get_start, get_end, get_text):
    """
    Apply pause-based speaker heuristic to a list of segments.
    Switches Dr:/Pt: when a pause >= _SPEAKER_GAP_S occurs AND the current
    speaker has been talking for at least _MIN_SPEAKER_HOLD_S (prevents
    flipping mid-sentence on a natural breath pause).
    """
    lines = []
    speaker = _START_SPEAKER
    prev_end = None
    last_switch_at = 0.0
    for seg in segments:
        text = get_text(seg).strip()
        if not text:
            continue
        start = get_start(seg)
        if prev_end is not None:
            gap = start - prev_end
            held_for = start - last_switch_at
            if gap >= _SPEAKER_GAP_S and held_for >= _MIN_SPEAKER_HOLD_S:
                speaker = "Pt" if speaker == "Dr" else "Dr"
                last_switch_at = start
        lines.append(f"{speaker}: {text}")
        prev_end = get_end(seg)
    return "\n".join(lines)


class WhisperTranscriber:
    """
    Wraps mlx-whisper (Apple Silicon Metal GPU) with automatic fallback
    to faster-whisper (CPU int8) on non-Apple or missing mlx-whisper.
    """

    def __init__(self, model_size: str = WHISPER_MODEL):
        self._model_size = model_size
        self._use_mlx = False
        self._lock = threading.Lock()  # one decode at a time on the GPU/CPU
        self._live = None              # incremental live-transcription state
        self._finalized = set()        # live keys already finalized; ignore late live requests
        if platform.machine() == "arm64" and platform.system() == "Darwin":
            try:
                import mlx_whisper  # noqa — test import only
                self._use_mlx  = True
                self._mlx_repo = _MLX_REPOS.get(model_size, f"mlx-community/whisper-{model_size}-mlx")
                print(f"[Whisper] Apple Silicon — MLX model '{model_size}' (GPU).")
                return
            except ImportError:
                print("[Whisper] mlx-whisper not installed — falling back to faster-whisper CPU.")
                print("[Whisper] Run:  pip install mlx-whisper  for 3-5x speedup on this Mac.")

        from faster_whisper import WhisperModel
        print(f"[Whisper] Loading '{model_size}' on CPU (int8)…")
        self._model = WhisperModel(model_size, device="cpu", compute_type="int8",
                                   cpu_threads=os.cpu_count() or 4)
        print("[Whisper] Ready.")

    def _ensure_faster_model(self):
        """Lazy-load the CPU model when the MLX path fails."""
        if getattr(self, "_model", None) is not None:
            return
        from faster_whisper import WhisperModel
        print(f"[Whisper] Loading '{self._model_size}' on CPU fallback (int8)…")
        self._model = WhisperModel(self._model_size, device="cpu", compute_type="int8",
                                   cpu_threads=os.cpu_count() or 4)

    def warmup(self):
        """Load weights and compile kernels so the first real transcription isn't slow."""
        with self._lock:
            self._prompt = _MEDICAL_PROMPT
            self._segments(np.zeros(_SR, np.float32))

    def transcribe(self, audio_path: str, diarize: bool = True, visit_type: str = None,
                   live_key: str = None) -> str:
        """Full transcription. If live_key matches an in-progress live session, only the
        audio after the last committed live segment is transcribed."""
        if not audio_path or not os.path.exists(audio_path):
            raise FileNotFoundError(f"Audio file not found: {audio_path}")

        with self._lock:
            live = self._live if (live_key and self._live and self._live["key"] == live_key) else None
            self._live = None
            if live_key:
                self._finalized.add(live_key)
            self._prompt = build_whisper_prompt(visit_type=visit_type) or _MEDICAL_PROMPT
            audio = _load_audio(audio_path)

            # Phone call mode: L channel is doctor's mic, R is patient's audio
            if _is_stereo(audio):
                print("[Whisper] Stereo detected — phone call mode: channel-based diarization.")
                text = self._transcribe_stereo(audio)
            else:
                mono = audio[0]
                if live and live["offset"] <= len(mono):
                    print(f"[Whisper] Reusing live transcript; decoding last {(len(mono) - live['offset']) / _SR:.1f}s.")
                    segs = live["segs"] + self._segments(mono[live["offset"]:], live["offset"] / _SR)
                else:
                    segs = self._segments(mono)
                if diarize:
                    text = _diarize(segs, lambda s: s[0], lambda s: s[1], lambda s: s[2])
                else:
                    print("[Whisper] Diarization disabled — returning raw transcript.")
                    text = " ".join(t for _, _, t in segs if t)

        return self._correct(text)

    def transcribe_live(self, audio_path: str, live_key: str, visit_type: str = None):
        """Incremental preview of a growing recording. Returns None if skipped
        (GPU busy, recording already finalized, or phone-call stereo)."""
        if live_key in self._finalized or not self._lock.acquire(blocking=False):
            return None
        try:
            audio = _load_audio(audio_path)
            if _is_stereo(audio):
                return None
            mono = audio[0]
            st = self._live if (self._live and self._live["key"] == live_key) else None
            if st is None or st["offset"] > len(mono):
                st = {"key": live_key, "offset": 0, "segs": []}
            self._live = st
            self._prompt = build_whisper_prompt(visit_type=visit_type) or _MEDICAL_PROMPT

            t0 = st["offset"] / _SR
            new = self._segments(mono[st["offset"]:], t0)
            # Only commit once there's a full Whisper window of context, and never the
            # trailing segments (may be cut mid-word). Next pass resumes in the pause gap.
            end_s = len(mono) / _SR
            keep = [s for s in new[:-1] if s[1] <= end_s - _LIVE_TAIL_S]
            if end_s - t0 >= _LIVE_COMMIT_S and keep:
                nxt = new[len(keep)]
                st["segs"].extend(keep)
                st["offset"] = int(max((keep[-1][1] + nxt[0]) / 2, keep[-1][0]) * _SR)
                tentative = new[len(keep):]
            else:
                tentative = new
            text = _diarize(st["segs"] + tentative, lambda s: s[0], lambda s: s[1], lambda s: s[2])
        finally:
            self._lock.release()
        return self._correct(text)

    def _correct(self, text: str) -> str:
        # Conservative post-transcription correction (medications + abbreviations).
        if ENABLE_TRANSCRIPT_CORRECTION:
            try:
                corrected, changes = correct_transcript(text)
                if changes:
                    print(f"[Whisper] Applied {len(changes)} vocab corrections.")
                    cb = _correction_callback_holder()
                    if cb:
                        try:
                            cb(changes)
                        except Exception as exc:
                            print(f"[Whisper] correction callback error: {exc}")
                text = corrected
            except Exception as exc:
                print(f"[Whisper] correction skipped: {exc}")
        return text

    def _segments(self, audio: np.ndarray, t0: float = 0.0) -> list:
        """Return [(start, end, text), …] for 16 kHz mono audio, offset by t0 seconds."""
        if len(audio) < _SR // 2:
            return []
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        prompt = getattr(self, "_prompt", None) or _MEDICAL_PROMPT
        segs = None
        if self._use_mlx:
            try:
                import mlx_whisper
                result = mlx_whisper.transcribe(
                    audio,
                    path_or_hf_repo=self._mlx_repo,
                    language="en",
                    initial_prompt=prompt,
                    word_timestamps=False,
                )
                segs = [(s.get("start", 0), s.get("end", 0), s.get("text", "").strip())
                        for s in result.get("segments", [])]
            except Exception as exc:
                # Keep the visit going on the CPU rather than losing the transcript.
                print(f"[Whisper] MLX failed ({type(exc).__name__}: {str(exc)[:200]}); retrying on CPU.")
                self._use_mlx = False
                self._ensure_faster_model()
        if segs is None:
            it, _ = self._model.transcribe(
                audio,
                beam_size=5,
                language="en",
                vad_filter=True,
                word_timestamps=False,
                condition_on_previous_text=False,
                vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 200},
                initial_prompt=prompt,
            )
            segs = [(s.start, s.end, s.text.strip()) for s in it]
        return [(s + t0, e + t0, t) for s, e, t in segs if t]

    def _transcribe_stereo(self, audio: np.ndarray) -> str:
        """Transcribe L (Dr mic) and R (patient audio) separately, then merge by start time."""
        print("[Whisper] Transcribing doctor channel…")
        dr_segs = self._segments(audio[0])
        print("[Whisper] Transcribing patient channel…")
        pt_segs = self._segments(audio[1])
        all_segs = [(s, t, "Dr") for s, _, t in dr_segs] + [(s, t, "Pt") for s, _, t in pt_segs]
        all_segs.sort(key=lambda x: x[0])
        return "\n".join(f"{spk}: {txt}" for _, txt, spk in all_segs)

