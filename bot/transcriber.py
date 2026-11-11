import asyncio
import json
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

# initial_prompt primes Whisper's context window — teaches spelling of domain terms.
# hotwords boosts probability of specific words during beam search.
_DEFAULT_INITIAL_PROMPT = (
    "Rapat koordinasi pemerintah. Peserta dari BSSN, Direktorat KSS, D32, BSrE, Komdigi, "
    "Diskominfo, Pemda, Pemprov, Pemkot, Pemkab, Sekda, Dukcapil, DPMPTSP, BKAD, BKPSDM. "
    "Topik: Pemdigi, Pemdi, IKASANDI, IKAMI, SPBE, TTE, PSrE, NSPK, RKA, KSS, PDP, IPPD, LPPD, "
    "TTIS, CSIRT, Phising, STR, ComCheck, Sanapati, Forkomsanda, Manrisk, PTKKSS, "
    "Menpan RB, Kepka, Perka, Perban, Permen, KL, "
    "verifikasi, self-assessment, tindak lanjut, rekomendasi, email."
)
_DEFAULT_HOTWORDS = (
    "BSSN,BSrE,Komdigi,Kominfo,IKASANDI,IKAMI,Pemdigi,Pemdi,D32,KSS,TTE,SPBE,PSrE,NSPK,RKA,"
    "PDP,IPPD,LPPD,TTIS,CSIRT,Phising,STR,ComCheck,Sanapati,Forkomsanda,Manrisk,PTKKSS,"
    "Diskominfo,Pemda,Pemprov,Pemkot,Pemkab,Dukcapil,DPMPTSP,BKAD,BKPSDM,Sekda,"
    "Menpan,Kepka,Perka,Perban,Permen,KL,email"
)

WHISPER_INITIAL_PROMPT = os.environ.get("WHISPER_INITIAL_PROMPT", _DEFAULT_INITIAL_PROMPT)
WHISPER_HOTWORDS = os.environ.get("WHISPER_HOTWORDS", _DEFAULT_HOTWORDS)

Segment = tuple[float, float, str]  # (start_secs, end_secs, text)

# ── Worker process ────────────────────────────────────────────────────────────
# Inference runs in whisper_worker.py (a separate, reniced process) so it can
# run alongside live recordings without starving Chrome/FFmpeg. One worker,
# one request at a time: the model stays loaded between requests, and the lock
# serializes live chunks, end-of-meeting jobs and /history retranscriptions.

_WORKER_PATH = Path(__file__).with_name("whisper_worker.py")
_proc: asyncio.subprocess.Process | None = None
_lock = asyncio.Lock()


async def _ensure_worker() -> asyncio.subprocess.Process:
    global _proc
    if _proc is None or _proc.returncode is not None:
        _proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(_WORKER_PATH),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            # A long meeting's segment list is one JSON line — far past the
            # 64 KiB default readline limit.
            limit=64 * 1024 * 1024,
        )
        logger.info("Whisper worker started (pid=%d)", _proc.pid)
    return _proc


def _kill_worker() -> None:
    global _proc
    if _proc is not None and _proc.returncode is None:
        try:
            _proc.kill()
        except ProcessLookupError:
            pass
    _proc = None


async def transcribe_segments(
    audio_path: str, model_name: str = "medium", language: str | None = "id"
) -> list[Segment]:
    """Transcribe one audio/video file; returns segments with file-relative times."""
    payload = {
        "audio": str(audio_path),
        "model": model_name,
        "language": language or None,
        "initial_prompt": WHISPER_INITIAL_PROMPT or None,
        "hotwords": WHISPER_HOTWORDS or None,
    }
    async with _lock:
        proc = await _ensure_worker()
        try:
            proc.stdin.write((json.dumps(payload) + "\n").encode())
            await proc.stdin.drain()
            line = await proc.stdout.readline()
        except asyncio.CancelledError:
            # The reply would arrive for the next caller and desync the
            # protocol — drop the worker; the next request starts a fresh one.
            _kill_worker()
            raise
        except (BrokenPipeError, ConnectionResetError):
            line = b""
        if not line:
            code = await proc.wait()
            _kill_worker()
            raise RuntimeError(f"Whisper worker exited unexpectedly (code {code})")
    resp = json.loads(line)
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error") or "Whisper worker error")
    return [(float(s), float(e), str(t)) for s, e, t in resp["segments"]]


async def shutdown() -> None:
    _kill_worker()


# ── Output files ──────────────────────────────────────────────────────────────

def _fmt_srt_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds % 1) * 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def write_outputs(base: str, segments: list[Segment]) -> tuple[str, str]:
    """Write <base>.txt and <base>.srt; returns their paths."""
    txt_path = base + ".txt"
    srt_path = base + ".srt"
    txt_lines: list[str] = []
    srt_blocks: list[str] = []
    for i, (start, end, text) in enumerate(segments, 1):
        txt_lines.append(text)
        srt_blocks.append(
            f"{i}\n"
            f"{_fmt_srt_time(start)} --> {_fmt_srt_time(end)}\n"
            f"{text}\n"
        )
    # Write-then-rename so a reader never sees a half-written transcript.
    for path, body in ((txt_path, "\n".join(txt_lines)), (srt_path, "\n".join(srt_blocks))):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, path)
    return txt_path, srt_path


async def transcribe(
    mp4_path: str,
    model_name: str = "medium",
    language: str | None = "id",
) -> tuple[str, str]:
    """Transcribe a whole recording into <name>.txt / <name>.srt next to it."""
    # faster-whisper decodes audio internally via ffmpeg — no temp WAV needed.
    segments = await transcribe_segments(mp4_path, model_name, language)
    return write_outputs(mp4_path[:-4], segments)   # strip ".mp4"
