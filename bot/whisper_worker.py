"""Whisper inference worker — runs in its own process at a lowered CPU priority.

The bot talks to it over stdin/stdout, one JSON object per line:

  request  {"audio": path, "model": name, "language": "id"|null,
            "initial_prompt": str|null, "hotwords": str|null}
  response {"ok": true, "segments": [[start, end, text], ...]}
           {"ok": false, "error": "..."}

Why a separate process: Whisper now runs *while* meetings are being recorded
(live chunked transcription). Recording (Chrome + FFmpeg) must keep priority,
so this process renices itself once at startup, before CTranslate2 creates its
thread pool — every inference thread inherits the lower priority. The level is
moderate (WHISPER_NICE, default 5), not the lowest: Whisper still gets a fair
share of the CPU, it just yields to recording under contention.
"""
import json
import logging
import os
import sys


def main() -> None:
    nice = int(os.environ.get("WHISPER_NICE", "5"))
    if nice > 0:
        try:
            os.nice(nice)
        except OSError:
            pass

    # Responses go to a private copy of stdout; anything a library prints lands
    # on stderr instead of corrupting the JSON-lines protocol.
    out = os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] whisper_worker — %(message)s",
    )
    log = logging.getLogger("whisper_worker")
    # Model resolution pings the HF Hub on every load — keep that out of the logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    from faster_whisper import WhisperModel

    threads = int(os.environ.get("WHISPER_THREADS") or "10")
    log.info("Worker ready (pid=%d nice=%d threads=%d)", os.getpid(), os.nice(0), threads)

    model = None
    model_name = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if model is None or model_name != req["model"]:
                model = None  # free the old model before loading the next
                log.info("Loading Whisper model '%s'", req["model"])
                model = WhisperModel(
                    req["model"], device="cpu", compute_type="int8", cpu_threads=threads,
                )
                model_name = req["model"]
            # vad_filter skips silent stretches before inference.
            segments, _ = model.transcribe(
                req["audio"],
                language=req.get("language") or None,
                vad_filter=True,
                initial_prompt=req.get("initial_prompt") or None,
                hotwords=req.get("hotwords") or None,
            )
            segs = [[s.start, s.end, s.text.strip()] for s in segments]
            resp = {"ok": True, "segments": segs}
        except Exception as e:
            log.exception("Transcription request failed")
            resp = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        out.write(json.dumps(resp, ensure_ascii=False) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
