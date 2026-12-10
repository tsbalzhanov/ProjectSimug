import asyncio
import dataclasses
import enum
import json
import logging
import math
import pathlib
import warnings
from typing import Annotated

import PIL.Image
import pydantic

from simug.media import process
from simug.media.errors import ConversionError
from simug.progress import NO_VIDEO_STREAM_REASON, UNREADABLE_ANIMATION_REASON, UNREADABLE_VIDEO_REASON


_logger = logging.getLogger(__name__)

FFPROBE = 'ffprobe'


def _usable_seconds(value: object) -> float | None:
    """ffprobe sends strings like "12.3" or "N/A"; anything unusable means unknown."""
    # bool is an int subclass, but True is not a duration.
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


_Seconds = Annotated[float | None, pydantic.BeforeValidator(_usable_seconds)]


class MediaKind(enum.StrEnum):
    STATIC_WEBP = enum.auto()
    ANIMATED_WEBP = enum.auto()
    WEBM = enum.auto()


@dataclasses.dataclass(frozen=True, slots=True)
class VideoInfo:
    duration_seconds: float | None
    width: int
    height: int


@dataclasses.dataclass(frozen=True, slots=True)
class AnimationInfo:
    frame_count: int
    duration_seconds: float
    width: int
    height: int


class _Stream(pydantic.BaseModel):
    width: int
    height: int


class _Format(pydantic.BaseModel):
    format_name: str = ''
    duration: _Seconds = None


class _Packet(pydantic.BaseModel):
    duration_time: _Seconds = None


class _ProbeOutput(pydantic.BaseModel):
    streams: list[_Stream] | None = None
    format: _Format | None = None
    packets: list[_Packet] | None = None


async def detect_kind(path: pathlib.Path) -> MediaKind | None:
    is_webp, kind = await asyncio.to_thread(_webp_kind, path)
    if is_webp:
        return kind
    # Pillow may recognise other image formats (e.g. PNG named .webp); those are rejected
    # by the format_name check below since ffprobe won't report them as webm.
    probe_json = await _ffprobe('-show_entries', 'format=format_name', str(path))
    if probe_json is None:
        return None
    try:
        probe_format = _ProbeOutput.model_validate(probe_json).format
    except pydantic.ValidationError:
        return None
    return MediaKind.WEBM if probe_format and 'webm' in probe_format.format_name.split(',') else None


async def probe_video(path: pathlib.Path) -> VideoInfo:
    probe_json = await _ffprobe(
        '-select_streams', 'v:0', '-show_entries', 'stream=width,height:format=duration', str(path)
    )
    if probe_json is None:
        raise ConversionError(UNREADABLE_VIDEO_REASON)
    try:
        parsed = _ProbeOutput.model_validate(probe_json)
    except pydantic.ValidationError:
        raise ConversionError(UNREADABLE_VIDEO_REASON) from None
    if not parsed.streams:
        raise ConversionError(NO_VIDEO_STREAM_REASON)
    stream = parsed.streams[0]
    if stream.width < 1 or stream.height < 1:
        raise ConversionError(UNREADABLE_VIDEO_REASON)
    return VideoInfo(
        duration_seconds=parsed.format.duration if parsed.format else None, width=stream.width, height=stream.height
    )


async def probe_animation(path: pathlib.Path) -> AnimationInfo:
    """Read an animated webp's size, frame count and duration from its frame timings, without decoding."""
    # format=duration is N/A for animated webp, but every frame's packet carries its display time.
    probe_json = await _ffprobe(
        '-select_streams', 'v:0', '-show_entries', 'stream=width,height:packet=duration_time', str(path)
    )
    if probe_json is None:
        raise ConversionError(UNREADABLE_ANIMATION_REASON)
    try:
        parsed = _ProbeOutput.model_validate(probe_json)
    except pydantic.ValidationError:
        raise ConversionError(UNREADABLE_ANIMATION_REASON) from None
    if not parsed.streams or not parsed.packets:
        raise ConversionError(UNREADABLE_ANIMATION_REASON)
    stream = parsed.streams[0]
    if stream.width < 1 or stream.height < 1:
        raise ConversionError(UNREADABLE_ANIMATION_REASON)
    duration = sum(packet.duration_time or 0.0 for packet in parsed.packets)
    return AnimationInfo(
        frame_count=len(parsed.packets), duration_seconds=duration, width=stream.width, height=stream.height
    )


def _webp_kind(path: pathlib.Path) -> tuple[bool, MediaKind | None]:
    """Return (is_webp_format, kind). Any other Pillow error counts as not WebP."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', PIL.Image.DecompressionBombWarning)
            with PIL.Image.open(path) as image:
                if image.format != 'WEBP':
                    return False, None
                animated = getattr(image, 'is_animated', False)
    except PIL.Image.DecompressionBombWarning, PIL.Image.DecompressionBombError:
        kind = _webp_kind_from_header(path)
        _logger.debug('very large image %s; classified from its header as %s', path, kind)
        return kind is not None, kind
    except Exception:  # any decode problem means "not an image we handle"
        _logger.debug('not a Pillow-readable image: %s', path, exc_info=True)
        return False, None
    return True, MediaKind.ANIMATED_WEBP if animated else MediaKind.STATIC_WEBP


def _webp_kind_from_header(path: pathlib.Path) -> MediaKind | None:
    """Classify a WebP from its RIFF header alone; None if it isn't a WebP.

    Used when Pillow refuses to open a file as a decompression bomb: it's still a WebP
    (the conversion rejects it as too large). Animation is the VP8X "A" flag; a file
    without VP8X can't be animated.
    """
    try:
        with path.open('rb') as file:
            header = file.read(21)
    except OSError:
        return None
    if len(header) < 16 or header[:4] != b'RIFF' or header[8:12] != b'WEBP':
        return None
    if header[12:16] == b'VP8X' and len(header) == 21 and header[20] & 0x02:
        return MediaKind.ANIMATED_WEBP
    return MediaKind.STATIC_WEBP


async def _ffprobe(*args: str) -> dict[str, object] | None:
    """Run ffprobe and return its parsed JSON output, or None on any failure."""
    try:
        child = await process.spawn(
            FFPROBE,
            '-v',
            'error',
            *args,
            '-of',
            'json',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        _logger.warning('could not launch %s', FFPROBE, exc_info=True)
        return None
    async with process.kill_on_exit(child):
        stdout, _ = await child.communicate()
    if child.returncode != 0:
        return None
    try:
        probe_json = json.loads(stdout)
    except ValueError:
        return None
    return probe_json if isinstance(probe_json, dict) else None
