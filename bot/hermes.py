"""Hand finished meetings to Hermes (the agent on Baboon) through its signed webhook.

Hermes owns everything after the transcript: vault lookup, the Telegram summary, the
Obsidian meeting note. Zoomy only POSTs two events:

  meeting_ready  — transcript is done; Hermes summarizes and writes the note
  youtube_ready  — the YouTube upload finished after meeting_ready; Hermes adds the link

A `.hermes.json` marker in the recording folder records what was sent, so a late YouTube
upload knows whether Hermes is waiting for its link.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx

import youtube as youtube_mod

logger = logging.getLogger(__name__)

HERMES_WEBHOOK_URL = os.environ.get("HERMES_WEBHOOK_URL", "").strip()
HERMES_WEBHOOK_SECRET = os.environ.get("HERMES_WEBHOOK_SECRET", "").strip()
# Hermes reads files on the host, not inside this container.
HERMES_HOST_RECORDINGS_DIR = os.environ.get(
    "HERMES_HOST_RECORDINGS_DIR", "/home/ircham/docker/zoomy/recordings"
).rstrip("/")
RECORDINGS_DIR = Path(os.environ.get("RECORDINGS_DIR", "/recordings"))

MARKER_NAME = ".hermes.json"
_MEETING_ID_RE = re.compile(r"/j/(\d{9,11})")


class HermesError(Exception):
    pass


def is_configured() -> bool:
    return bool(HERMES_WEBHOOK_URL and HERMES_WEBHOOK_SECRET)


def host_path(path: Path) -> str:
    try:
        return f"{HERMES_HOST_RECORDINGS_DIR}/{path.relative_to(RECORDINGS_DIR).as_posix()}"
    except ValueError:
        return str(path)


def read_marker(folder: Path) -> dict | None:
    try:
        data = json.loads((folder / MARKER_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_marker(folder: Path, data: dict) -> None:
    (folder / MARKER_NAME).write_text(json.dumps(data, indent=2), encoding="utf-8")


def _read_metadata(folder: Path) -> dict:
    try:
        return json.loads((folder / ".metadata.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def _youtube_url(folder: Path) -> str:
    marker = youtube_mod.read_marker(folder)
    return (marker or {}).get("url", "")


def meeting_payload(txt_path: Path, trigger: str) -> dict:
    folder = txt_path.parent
    meta = _read_metadata(folder)
    # The Zoom URL carries the passcode; only the numeric ID leaves this container.
    match = _MEETING_ID_RE.search(meta.get("url", "") or "")
    srt_path = txt_path.with_suffix(".srt")
    return {
        "event": "meeting_ready",
        "folder": folder.name,
        "title": meta.get("recording_name") or txt_path.stem,
        "started_at": meta.get("started_at", ""),
        "duration_seconds": meta.get("duration_seconds"),
        "transcript_txt": host_path(txt_path),
        "transcript_srt": host_path(srt_path) if srt_path.exists() else "",
        "transcript_model": (meta.get("transcript") or {}).get("model", ""),
        "zoom_meeting_id": match.group(1) if match else "",
        "youtube_url": _youtube_url(folder),
        "trigger": trigger,
    }


async def _post(payload: dict) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ts = str(int(time.time()))
    signature = hmac.new(
        HERMES_WEBHOOK_SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-Webhook-Timestamp": ts,
        "X-Webhook-Signature-V2": signature,
        "X-Request-ID": uuid.uuid4().hex,
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(HERMES_WEBHOOK_URL, content=body, headers=headers)
    except httpx.HTTPError as e:
        raise HermesError(f"Hermes unreachable: {e}") from e
    if resp.status_code >= 300:
        raise HermesError(f"Hermes rejected the event (HTTP {resp.status_code})")
    try:
        return resp.json()
    except ValueError:
        return {}


async def send_meeting(txt_path: Path, trigger: str) -> dict:
    """POST meeting_ready and record it in the folder marker. Raises HermesError."""
    payload = meeting_payload(txt_path, trigger)
    result = await _post(payload)
    _write_marker(txt_path.parent, {
        "sent_at": datetime.now().isoformat(timespec="seconds"),
        "trigger": trigger,
        "transcript": txt_path.name,
        "youtube_url": payload["youtube_url"],
        "delivery_id": result.get("delivery_id", ""),
    })
    logger.info("Sent %s to Hermes (%s)", txt_path.parent.name, trigger)
    # An upload that finished while this POST was in flight found no marker yet.
    if _youtube_url(txt_path.parent) != payload["youtube_url"]:
        try:
            await notify_youtube(txt_path.parent)
        except HermesError as e:
            logger.warning("Late YouTube link for %s not sent: %s", txt_path.parent.name, e)
    return payload


async def notify_youtube(folder: Path) -> bool:
    """After an upload: tell Hermes the link if it already has the meeting without one."""
    if not is_configured():
        return False
    marker = read_marker(folder)
    url = _youtube_url(folder)
    if not marker or not url or marker.get("youtube_url") == url:
        return False
    await _post({"event": "youtube_ready", "folder": folder.name, "youtube_url": url})
    marker["youtube_url"] = url
    _write_marker(folder, marker)
    logger.info("Sent YouTube link for %s to Hermes", folder.name)
    return True
