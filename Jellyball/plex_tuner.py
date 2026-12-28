"""Native Plex support: Jellyball as an HDHomeRun network tuner.

Plex cannot read an M3U playlist. It discovers a tuner through /discover.json,
reads its channels from /lineup.json, and plays each channel as one endless
MPEG-TS response. The channel sessions already produce normalized HLS that
survives failover, so a tune is one ffmpeg that remuxes our own playlist
(`-c copy`, no transcode) to its stdout.

Channels are addressed by number. Plex stores its channel-to-guide mapping by
number, so a number is assigned once, saved, and never given to another channel.
"""

import asyncio
import json
import logging
import os
import secrets
import threading
import urllib.parse
from typing import Dict, List, NamedTuple, Optional, Set

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse

import epg
import ffmpeg_proc
from catalog import _channel_listed, _channel_tvg_id
from config import LOGGER, _log_failure, _public_base_url, _xml_text
from db import get_setting, set_setting
from multiview import _internal_base_url
from network_safety import bounded_float
from sessions import STREAM_STARTUP_TIMEOUT
from state import _spawn_background_task, stream_state
from version import __version__

router = APIRouter()

# Streams Plex may have open at once (each is one ffmpeg remux).
PLEX_TUNER_COUNT = int(bounded_float(os.getenv("PLEX_TUNER_COUNT", "4"), 4.0, 1.0, 32.0))

FIRST_CHANNEL_NUMBER = 1000
_NUMBERS_SETTING = "plex_channel_numbers"
_DEVICE_ID_SETTING = "plex_device_id"

# A cold channel may use its whole startup budget before its first segment.
_FIRST_BYTES_TIMEOUT = STREAM_STARTUP_TIMEOUT + 15.0
# A session that stops producing for this long is not coming back by itself.
_STALL_TIMEOUT = 60.0
_READ_SIZE = 64 * 1024

# Guards the read-assign-save of the two settings (they run in worker threads).
_SETTINGS_LOCK = threading.Lock()


class PlexChannel(NamedTuple):
    key: str  # stable identity the number is saved under
    name: str
    path: str  # our own HLS playlist for it


def _channels() -> List[PlexChannel]:
    """The same channels, in the same order, as /playlist.m3u."""
    channels: List[PlexChannel] = []
    for team_id, data in stream_state.items():
        if not _channel_listed(data):
            continue
        channels.append(PlexChannel(
            team_id, str(data.get("name") or team_id), f"/stream/{urllib.parse.quote(team_id, safe='')}.m3u8",
        ))
        for audio_id, audio_name, path in epg._multiview_audio_channels(team_id, data):
            channels.append(PlexChannel(audio_id, audio_name, path))
    return channels


def _load_numbers() -> Dict[str, int]:
    try:
        saved = json.loads(get_setting(_NUMBERS_SETTING, "") or "{}")
        return {str(key): int(number) for key, number in saved.items()}
    except (TypeError, ValueError, AttributeError) as exc:
        _log_failure("read Plex channel numbers; assigning new ones", exc)
        return {}


def _assign_numbers(keys: List[str]) -> Dict[str, int]:
    """Number for every key, assigning and saving the missing ones. Entries of
    removed channels are kept, so re-adding a team gives it its old number."""
    with _SETTINGS_LOCK:
        numbers = _load_numbers()
        missing = [key for key in keys if key not in numbers]
        if missing:
            next_number = max(numbers.values(), default=FIRST_CHANNEL_NUMBER - 1) + 1
            for offset, key in enumerate(missing):
                numbers[key] = next_number + offset
            set_setting(_NUMBERS_SETTING, json.dumps(numbers))
        return numbers


def _device_id() -> str:
    """Eight hex digits, like a real HDHomeRun. Saved: Plex treats a new ID as
    a new tuner and drops the DVR setup."""
    with _SETTINGS_LOCK:
        device_id = get_setting(_DEVICE_ID_SETTING, "")
        if not device_id:
            device_id = secrets.token_hex(4).upper()
            set_setting(_DEVICE_ID_SETTING, device_id)
        return device_id


@router.api_route("/discover.json", methods=["GET", "HEAD"])
async def discover(request: Request):
    base_url = _public_base_url(request)
    device_id = await asyncio.to_thread(_device_id)
    return {
        "FriendlyName": "Jellyball",
        "Manufacturer": "Silicondust",
        "ModelNumber": "HDTC-2US",
        "FirmwareName": "hdhomeruntc_atsc",
        "FirmwareVersion": __version__,
        "DeviceID": device_id,
        "DeviceAuth": "jellyball",
        "TunerCount": PLEX_TUNER_COUNT,
        "BaseURL": base_url,
        "LineupURL": f"{base_url}/lineup.json",
    }


@router.api_route("/device.xml", methods=["GET", "HEAD"])
async def device_xml(request: Request):
    device_id = await asyncio.to_thread(_device_id)
    return Response(media_type="application/xml", content=(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<root xmlns="urn:schemas-upnp-org:device-1-0">\n'
        '  <specVersion><major>1</major><minor>0</minor></specVersion>\n'
        f'  <URLBase>{_xml_text(_public_base_url(request))}</URLBase>\n'
        '  <device>\n'
        '    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>\n'
        '    <friendlyName>Jellyball</friendlyName>\n'
        '    <manufacturer>Silicondust</manufacturer>\n'
        '    <modelName>HDTC-2US</modelName>\n'
        '    <modelNumber>HDTC-2US</modelNumber>\n'
        f'    <serialNumber>{_xml_text(device_id)}</serialNumber>\n'
        f'    <UDN>uuid:{_xml_text(device_id)}</UDN>\n'
        '  </device>\n'
        '</root>\n'
    ))


@router.api_route("/lineup_status.json", methods=["GET", "HEAD"])
async def lineup_status():
    return {"ScanInProgress": 0, "ScanPossible": 1, "Source": "Cable", "SourceList": ["Cable"]}


@router.api_route("/lineup.post", methods=["GET", "POST"])
async def lineup_scan():
    """Plex's "scan channels". The lineup is always current, so there is nothing to do."""
    return Response(status_code=200)


@router.api_route("/lineup.json", methods=["GET", "HEAD"])
async def lineup(request: Request):
    base_url = _public_base_url(request)
    channels = _channels()
    numbers = await asyncio.to_thread(_assign_numbers, [channel.key for channel in channels])
    return [
        {
            "GuideNumber": str(numbers[channel.key]),
            "GuideName": channel.name,
            "URL": f"{base_url}/auto/v{numbers[channel.key]}",
        }
        for channel in channels
    ]


@router.api_route("/plex/epg.xml", methods=["GET", "HEAD"], response_class=PlainTextResponse)
async def plex_guide():
    """The /epg.xml guide with channel ids set to the lineup's numbers, which is
    what Plex matches a tuner's channels on."""
    numbers = await asyncio.to_thread(_assign_numbers, [channel.key for channel in _channels()])
    return await epg.render_xmltv(lambda key, tvg_id: str(numbers.get(key, tvg_id)))


# --- Tuning -------------------------------------------------------------------


def build_tune_args(input_url: str) -> List[str]:
    """Pure command-builder: remux one of our own playlists to MPEG-TS on stdout."""
    return [
        "-hide_banner", "-nostats", "-loglevel", "error",
        # Our own normalized session: a short probe is enough and tunes faster.
        "-probesize", "1000000",
        "-analyzeduration", "1000000",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_on_network_error", "1",
        "-reconnect_delay_max", "5",
        "-rw_timeout", str(int(_FIRST_BYTES_TIMEOUT * 1_000_000)),
        "-i", input_url,
        "-map", "0:v:0?", "-map", "0:a:0?",
        "-c", "copy",
        "-max_interleave_delta", "2000000",
        "-flush_packets", "1",
        "-f", "mpegts", "pipe:1",
    ]


class _Tune:
    """One Plex tuner in use: an ffmpeg whose stdout is the response body."""

    active: Set["_Tune"] = set()

    def __init__(self, number: int, name: str) -> None:
        self.number = number
        self.name = name
        self.process: Optional[asyncio.subprocess.Process] = None
        self._job = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._error = b""
        _Tune.active.add(self)

    async def start(self, input_url: str) -> bytes:
        """Spawn ffmpeg and return its first bytes (empty if it gave up)."""
        self.process = await asyncio.create_subprocess_exec(
            ffmpeg_proc.FFMPEG_PATH, *build_tune_args(input_url),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=ffmpeg_proc._child_process_creationflags(),
        )
        self._job = ffmpeg_proc._create_run_job(self.process.pid)
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        return await self._read(_FIRST_BYTES_TIMEOUT)

    async def _read(self, timeout: float) -> bytes:
        assert self.process is not None and self.process.stdout is not None
        try:
            return await asyncio.wait_for(self.process.stdout.read(_READ_SIZE), timeout)
        except asyncio.TimeoutError:
            LOGGER.warning("Plex tune produced nothing for %.0fs channel=%s", timeout, self.name)
            return b""

    async def _drain_stderr(self) -> None:
        """An unread pipe would fill and block ffmpeg; keep only the tail."""
        assert self.process is not None and self.process.stderr is not None
        while chunk := await self.process.stderr.read(4096):
            self._error = (self._error + chunk)[-500:]

    def error_text(self) -> str:
        return " ".join(self._error.decode(errors="replace").split()) or "no error output"

    async def body(self, first: bytes):
        chunk = first
        while chunk:
            yield chunk
            chunk = await self._read(_STALL_TIMEOUT)
        LOGGER.warning("Plex stream ended channel=%s ffmpeg: %s", self.name, self.error_text())

    def close(self) -> None:
        """Free the tuner now and stop ffmpeg in the background. Synchronous on
        purpose: it runs while the request is being cancelled, when an await
        would be cancelled as well."""
        if self not in _Tune.active:
            return
        _Tune.active.discard(self)
        if self.process is not None:
            _spawn_background_task(self._stop(), f"stop Plex tune {self.number}")

    async def _stop(self) -> None:
        assert self.process is not None
        # Nobody reads its output any more, so there is nothing to wind down.
        if self.process.returncode is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
        await ffmpeg_proc._terminate_ffmpeg({"process": self.process, "job": self._job}, f"plex={self.number}")
        if self._stderr_task is not None:
            self._stderr_task.cancel()


class _TuneResponse(StreamingResponse):
    """Releases the tuner however the response ends (Plex stops, error, shutdown)."""

    def __init__(self, tune: _Tune, first: bytes) -> None:
        super().__init__(tune.body(first), media_type="video/mp2t", headers={"Cache-Control": "no-cache"})
        self._tune = tune

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._tune.close()


def _unavailable(reason: str) -> Response:
    return Response(status_code=503, content=reason, headers={"X-HDHomeRun-Error": reason})


@router.api_route("/auto/v{number}", methods=["GET", "HEAD"])
async def tune(number: int, request: Request):
    channels = _channels()
    numbers = await asyncio.to_thread(_assign_numbers, [channel.key for channel in channels])
    channel = next((c for c in channels if numbers[c.key] == number), None)
    if channel is None:
        raise HTTPException(status_code=404, detail="Unknown channel")
    if request.method == "HEAD":
        return Response(media_type="video/mp2t")
    if not ffmpeg_proc.FFMPEG_AVAILABLE:
        LOGGER.warning("Plex cannot play %s: ffmpeg is not available", channel.name)
        return _unavailable("806 Tune Failed")
    if len(_Tune.active) >= PLEX_TUNER_COUNT:
        LOGGER.warning("Plex cannot play %s: all %d tuners are in use (PLEX_TUNER_COUNT)", channel.name, PLEX_TUNER_COUNT)
        return _unavailable("805 All Tuners In Use")

    tuner = _Tune(number, channel.name)
    try:
        first = await tuner.start(f"{_internal_base_url()}{channel.path}")
    except OSError as exc:
        _log_failure(f"start ffmpeg for Plex channel {channel.name}", exc, logging.ERROR)
        first = b""
    except BaseException:
        tuner.close()
        raise
    if not first:
        LOGGER.warning("Plex tune failed channel=%s ffmpeg: %s", channel.name, tuner.error_text())
        tuner.close()
        return _unavailable("806 Tune Failed")
    LOGGER.info("Plex tuned channel=%s tuners=%d/%d", channel.name, len(_Tune.active), PLEX_TUNER_COUNT)
    return _TuneResponse(tuner, first)
