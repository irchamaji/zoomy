"""Live chunked transcription: transcribe a meeting in ~15-minute parts while it
is still being recorded, so the transcript is ready soon after it ends.

Chunks are cut at the quietest moment near each 15-minute mark (never mid-word)
and their timestamps are shifted onto the final recording's timeline. The
recording itself may be split into several segment files by pause/resume;
those are concatenated into one file when recording ends, so the transcribed
region is always a prefix of that final timeline (`done_until`). Whatever is
left after the meeting ends — the last part, or anything a failed chunk
skipped — is transcribed from the final file by `finish()`.
"""
import asyncio
import logging
import os
import shutil
import tempfile
import wave
from pathlib import Path
from typing import Awaitable, Callable, Optional

import numpy as np

import transcriber as transcriber_mod

logger = logging.getLogger(__name__)

LIVE_CHUNK_SECS = int(os.environ.get("LIVE_CHUNK_SECS", "900"))
# The cut lands on the quietest moment within ± this many seconds of the mark.
LIVE_CUT_WINDOW_SECS = int(os.environ.get("LIVE_CUT_WINDOW_SECS", "60"))
# FFmpeg writes fragmented MP4: the newest ~10 s (one keyframe interval) is not
# on disk yet. Stay this far behind the live edge.
_LIVE_LAG_SECS = 30
_POLL_SECS = 20

SAMPLE_RATE = 16000
LIVE_MODELS = ("medium", "large-v3")


def _nice_prefix() -> list[str]:
    """Run helper FFmpeg at the same moderate priority as the Whisper worker."""
    nice = os.environ.get("WHISPER_NICE", "5")
    if nice and nice != "0" and shutil.which("nice"):
        return ["nice", "-n", nice]
    return []


async def _run(cmd: list[str]) -> tuple[int, bytes, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    return proc.returncode, out, err.decode(errors="replace")[-300:]


async def probe_duration(path: str | Path) -> float:
    code, out, err = await _run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ])
    try:
        return float(out.decode().strip())
    except ValueError:
        raise RuntimeError(f"ffprobe could not read duration of {path} (code {code}): {err}")


def _extract_cmd(path: str | Path, start: float, duration: Optional[float]) -> list[str]:
    cmd = _nice_prefix() + ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{start:.3f}"]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    return cmd + ["-i", str(path), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE)]


async def extract_pcm(path: str | Path, start: float, duration: Optional[float]) -> np.ndarray:
    """Decode [start, start+duration) (or start → end) as 16 kHz mono int16."""
    code, out, err = await _run(_extract_cmd(path, start, duration) + ["-f", "s16le", "-"])
    # A growing file ends in a partial fragment; FFmpeg complains about it but
    # still returns everything before it — keep the audio, ignore the noise.
    if code != 0 and not out:
        raise RuntimeError(f"ffmpeg extract failed (code {code}): {err}")
    return np.frombuffer(out[: len(out) // 2 * 2], dtype=np.int16)


async def extract_wav(path: str | Path, start: float, dest: str) -> None:
    """Decode start → end of file straight into a WAV (no big buffer in memory)."""
    code, _, err = await _run(_extract_cmd(path, start, None) + [dest])
    if code != 0 or not os.path.exists(dest) or os.path.getsize(dest) <= 44:
        raise RuntimeError(f"ffmpeg extract failed (code {code}): {err}")


def find_cut(
    samples: np.ndarray,
    target_s: float,
    window_s: float,
    sr: int = SAMPLE_RATE,
    frame_s: float = 0.02,
    smooth_s: float = 0.5,
) -> float:
    """Seconds offset of the quietest moment within target ± window.

    Energy is averaged over half a second, so the minimum lands inside a real
    pause rather than in the gap between two syllables. A small distance
    penalty (≤3 dB at the window edge) breaks ties toward the target; a real
    pause is 20+ dB quieter than speech, so it always wins over position.
    """
    total = len(samples) / sr
    lo = max(0.0, target_s - window_s)
    hi = min(total, target_s + window_s)
    hop = int(frame_s * sr)
    seg = samples[int(lo * sr):int(hi * sr)].astype(np.float32)
    n = len(seg) // hop
    k = max(1, int(smooth_s / frame_s))
    if n < k:
        return min(target_s, total)
    energy = (seg[: n * hop].reshape(n, hop) ** 2).mean(axis=1)
    smoothed = np.convolve(energy, np.ones(k) / k, mode="valid")  # len n-k+1
    db = 10 * np.log10(smoothed + 1e-3)
    centers = lo + (np.arange(len(smoothed)) + k / 2) * frame_s
    penalty = 3.0 * np.abs(centers - target_s) / max(window_s, 1e-6)
    return float(centers[int(np.argmin(db + penalty))])


def _write_wav(path: str, samples: np.ndarray) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(samples.tobytes())


class LiveTranscriber:
    """Per-session controller. Mode is chosen at recording start:

      None        — not chosen yet; becomes WHISPER_MODEL (live) at the first chunk
      "medium" / "large-v3" — live transcription with that model
      "end"       — wait till the meeting ends (the usual end-of-meeting prompt)
      "skip"      — no transcription

    The choice can change until the first chunk is transcribed; then it locks,
    so one transcript never mixes two models.
    """

    def __init__(
        self,
        recorder,
        default_model: str,
        language: Optional[str],
        label: str,
        on_locked: Optional[Callable[[str, bool], Awaitable[None]]] = None,
    ):
        self.recorder = recorder
        self.default_model = default_model
        self.language = language
        self.label = label
        self.on_locked = on_locked
        self.mode: Optional[str] = None
        self.locked = False
        self.segments: list[transcriber_mod.Segment] = []
        # Bot-side bookkeeping for the start-of-recording prompt.
        self.session_num: int = 0
        self.name: str = ""
        self.chat_id: Optional[int] = None
        self.prompt_msg_id: Optional[int] = None
        self._part_idx = 0           # segment file being transcribed
        self._part_offset = 0.0      # its start on the final timeline
        self._pos = 0.0              # seconds of it already transcribed
        self._durations: dict[str, float] = {}
        self._stop = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._base: Optional[str] = None

    # ── State ────────────────────────────────────────────────────────────────

    @property
    def model(self) -> str:
        return self.mode if self.mode in LIVE_MODELS else self.default_model

    @property
    def done_until(self) -> float:
        return self._part_offset + self._pos

    def choose(self, mode: str) -> bool:
        """Record the user's choice; False once locked."""
        if self.locked:
            return False
        self.mode = mode
        return True

    def end_action(self) -> str:
        """What to do once recording stops: "live", "skip" or "prompt"."""
        if self.locked or self.mode in LIVE_MODELS:
            return "live"
        if self.mode == "skip":
            return "skip"
        return "prompt"

    async def _lock(self) -> None:
        auto = self.mode is None
        if auto:
            self.mode = self.default_model
        self.locked = True
        logger.info("%s: live transcription locked to %s%s", self.label, self.mode,
                    " (auto)" if auto else "")
        if self.on_locked:
            try:
                await self.on_locked(self.mode, auto)
            except Exception:
                logger.exception("%s: on_locked callback failed", self.label)

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    def stop_polling(self) -> None:
        self._stop.set()

    async def _loop(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), _POLL_SECS)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await self._poll()
                failures = 0
            except asyncio.CancelledError:
                raise
            except Exception:
                failures += 1
                logger.exception("%s: live chunk failed (attempt %d)", self.label, failures)
                # Left for finish() to pick up from the final file — no need to
                # hammer a failing worker every 20 s.
                if failures >= 3:
                    logger.warning("%s: live transcription paused until the meeting ends", self.label)
                    return

    def _halted(self) -> bool:
        return self._stop.is_set() or self.recorder.live_segments() is None

    async def _part_duration(self, path: Path) -> float:
        key = str(path)
        if key not in self._durations:
            self._durations[key] = await probe_duration(path)
        return self._durations[key]

    async def _poll(self) -> None:
        snap = self.recorder.live_segments()
        if snap is None or self.mode in ("end", "skip"):
            return
        parts, active_elapsed = snap
        if self._base is None and self.recorder.output_path:
            self._base = str(self.recorder.output_path)[:-4]

        # (path, finished, seconds available) for each part not yet done.
        avail: list[tuple[Path, bool, float]] = []
        for i in range(self._part_idx, len(parts)):
            finished = i < len(parts) - 1 or active_elapsed is None
            if finished:
                avail.append((parts[i], True, await self._part_duration(parts[i])))
            else:
                avail.append((parts[i], False, max(0.0, active_elapsed - _LIVE_LAG_SECS)))

        need = LIVE_CHUNK_SECS + LIVE_CUT_WINDOW_SECS
        if not self.locked:
            # Lock only once a full chunk is ready, so the user has the whole
            # first ~15 minutes to pick a mode.
            if sum(d for _, _, d in avail) - self._pos < need:
                return
            await self._lock()

        for path, finished, avail_s in avail:
            while avail_s - self._pos >= need:
                if self._halted():
                    return
                if not await self._cut_chunk(path):
                    return  # data not on disk yet — retry next poll
            if not finished:
                return
            if self._halted():
                return
            if avail_s - self._pos > 0.5:
                await self._transcribe_span(path, self._pos, self.done_until)
            self._part_offset += avail_s
            self._part_idx += 1
            self._pos = 0.0

    async def _cut_chunk(self, path: Path) -> bool:
        span = LIVE_CHUNK_SECS + LIVE_CUT_WINDOW_SECS
        samples = await extract_pcm(path, self._pos, span)
        if len(samples) < (span - 2) * SAMPLE_RATE:
            logger.info("%s: only %.0fs of %ds on disk yet — waiting",
                        self.label, len(samples) / SAMPLE_RATE, span)
            return False
        cut = find_cut(samples, LIVE_CHUNK_SECS, LIVE_CUT_WINDOW_SECS)
        logger.info("%s: chunk %.0f–%.0fs (cut at quietest point, %+.1fs from mark)",
                    self.label, self.done_until, self.done_until + cut, cut - LIVE_CHUNK_SECS)
        await self._transcribe_samples(samples[: int(cut * SAMPLE_RATE)], self.done_until)
        self._pos += cut
        return True

    async def _transcribe_samples(self, samples: np.ndarray, offset: float) -> None:
        if len(samples) < SAMPLE_RATE // 2:
            return
        async def write(wav_path: str) -> None:
            await asyncio.to_thread(_write_wav, wav_path, samples)
        await self._transcribe_wav(write, offset)

    async def _transcribe_span(self, path: str | Path, start: float, offset: float) -> None:
        """Transcribe `path` from `start` to its end, placed at `offset`."""
        async def write(wav_path: str) -> None:
            await extract_wav(path, start, wav_path)
        await self._transcribe_wav(write, offset)

    async def _transcribe_wav(self, write: Callable[[str], Awaitable[None]], offset: float) -> None:
        # Outside the recordings tree: startup cleanup deletes stray *.wav there.
        fd, wav_path = tempfile.mkstemp(prefix="zoomy-chunk-", suffix=".wav")
        os.close(fd)
        try:
            await write(wav_path)
            segs = await transcriber_mod.transcribe_segments(wav_path, self.model, self.language)
        finally:
            try:
                os.unlink(wav_path)
            except OSError:
                pass
        self.segments.extend((s + offset, e + offset, t) for s, e, t in segs)
        if self._base:
            # Keep a partial transcript on disk — survives a crashed session.
            await asyncio.to_thread(transcriber_mod.write_outputs, self._base, self.segments)

    async def finish(self, final_mp4: str) -> tuple[str, str]:
        """Transcribe whatever is left of the (now merged) recording; write outputs."""
        self._stop.set()
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
        if not self.locked:
            await self._lock()
        self._base = final_mp4[:-4]
        start = self.done_until
        total = await probe_duration(final_mp4)
        logger.info("%s: final part %.0f–%.0fs (%s)", self.label, start, total, self.model)
        if start < 0.5:
            # Nothing transcribed live (short meeting, or live chunks failed):
            # hand the whole file to Whisper, exactly like the end-of-meeting job.
            self.segments = await transcriber_mod.transcribe_segments(
                final_mp4, self.model, self.language
            )
        elif total - start > 0.5:
            await self._transcribe_span(final_mp4, start, start)
        return await asyncio.to_thread(transcriber_mod.write_outputs, self._base, self.segments)
