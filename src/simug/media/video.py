import asyncio
import math
import pathlib
from collections.abc import Callable

from simug.media.errors import ConversionError
from simug.media.ffmpeg import FfmpegError, run_ffmpeg
from simug.media.probe import AnimationInfo, VideoInfo, probe_video
from simug.progress import ANIMATION_TOO_LARGE_REASON, SPLIT_FAILED_REASON, UNKNOWN_DURATION_REASON


# Peak video bitrate per pixel of frame area, in bits per second: 0.25 bits per pixel at 30 fps, about 3 times
# what CRF 23 averages on camera footage. Only bursts (noise, confetti, fast pans) reach it.
CAP_BITS_PER_SECOND_PER_PIXEL = 7.5
# Small videos are cheap to stream anyway; a higher floor keeps their bursts sharp.
MIN_MAX_BITRATE = 500_000
# Animations are short, so a higher quality than webm's CRF 23 costs little; quality is why they're MP4 at all.
ANIMATION_CRF = 20
WEBM_CRF = 23
# Flattens transparency on white. The white layer is drawn on a copy of each frame rather than taken from a `color`
# source: that runs at a fixed 25 fps and would replace the animation's own frame timings.
_FLATTEN_ON_WHITE = (
    '[0:v]format=rgba,split[background][foreground];'
    '[background]drawbox=c=white:t=fill:replace=1[white];'
    '[white][foreground]overlay=format=auto,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p'
)


async def webm_to_mp4(
    source: pathlib.Path,
    destination: pathlib.Path,
    *,
    info: VideoInfo,
    on_progress: Callable[[float], None] | None = None,
) -> pathlib.Path:
    """Encode `source` (described by `info`) as an MP4 that streams inline on every Telegram client."""
    max_bitrate = max_video_bitrate(info.width, info.height)
    await run_ffmpeg(
        [
            '-i', str(source),
            '-map', '0:v:0',
            '-map', '0:a:0?',
            '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2',
            '-pix_fmt', 'yuv420p',
            *_h264_args(crf=WEBM_CRF, max_bitrate=max_bitrate),
            '-c:a', 'aac',
            '-b:a', '160k',
            str(destination),
        ],
        on_progress=on_progress,
    )  # fmt: skip
    return destination


async def webp_to_mp4(
    source: pathlib.Path,
    destination: pathlib.Path,
    *,
    info: AnimationInfo,
    max_pixels: int,
    on_progress: Callable[[float], None] | None = None,
) -> pathlib.Path:
    """Encode an animated webp (described by `info`) as a silent MP4 for Telegram to show as an animation.

    `max_pixels` bounds the work: frames * width * height above it is rejected before encoding.
    """
    if info.frame_count * info.width * info.height > max_pixels:
        raise ConversionError(ANIMATION_TOO_LARGE_REASON)
    await run_ffmpeg(
        [
            '-i', str(source),
            '-filter_complex', _FLATTEN_ON_WHITE,
            # Keep the webp's millisecond time base; a guessed one rounds frame times, the last frame's most.
            '-enc_time_base:v', 'demux',
            '-an',
            *_h264_args(crf=ANIMATION_CRF, max_bitrate=max_video_bitrate(info.width, info.height)),
            str(destination),
        ],
        on_progress=on_progress,
    )  # fmt: skip
    return destination


async def split_mp4(source: pathlib.Path, output_dir: pathlib.Path, *, max_part_bytes: int) -> list[pathlib.Path]:
    """Split into ordered parts of at most max_part_bytes; returns [source] if it already fits."""
    size = (await asyncio.to_thread(source.stat)).st_size
    if size <= max_part_bytes:
        return [source]
    duration = (await probe_video(source)).duration_seconds
    if duration is None:
        raise ConversionError(UNKNOWN_DURATION_REASON)
    part_count = math.ceil(size / max_part_bytes)
    await asyncio.to_thread(output_dir.mkdir, parents=True, exist_ok=True)
    await run_ffmpeg(
        [
            '-i', str(source),
            '-map', '0',
            '-c', 'copy',
            '-f', 'segment',
            '-segment_time', str(duration / part_count),
            '-reset_timestamps', '1',
            '-segment_format', 'mp4',
            '-segment_format_options', 'movflags=+faststart',
            str(output_dir / 'part_%03d.mp4'),
        ]
    )  # fmt: skip
    parts = await asyncio.to_thread(lambda: sorted(output_dir.glob('part_*.mp4')))
    if len(parts) <= 1:
        raise ConversionError(SPLIT_FAILED_REASON)
    fitting_parts: list[pathlib.Path] = []
    for part in parts:
        if (await asyncio.to_thread(part.stat)).st_size <= max_part_bytes:
            fitting_parts.append(part)
        else:
            fitting_parts += await split_mp4(part, output_dir / part.stem, max_part_bytes=max_part_bytes)
    return sorted(fitting_parts)


async def make_thumbnail(source: pathlib.Path, destination: pathlib.Path) -> pathlib.Path | None:
    """Extract a JPEG frame fitting 320x320 (Telegram's thumbnail limit); None on any failure."""
    for seek in ('1', '0'):
        await asyncio.to_thread(destination.unlink, missing_ok=True)
        try:
            await run_ffmpeg(
                [
                    '-ss', seek,
                    '-i', str(source),
                    '-frames:v', '1',
                    '-vf', 'scale=320:320:force_original_aspect_ratio=decrease:force_divisible_by=2',
                    str(destination),
                ]
            )  # fmt: skip
        except FfmpegError:
            continue
        if await asyncio.to_thread(destination.exists):
            return destination
    return None


def max_video_bitrate(width: int, height: int) -> int:
    """Peak video bitrate in bits per second for a frame of this size, so CRF bursts don't stall streaming."""
    return max(MIN_MAX_BITRATE, round(width * height * CAP_BITS_PER_SECOND_PER_PIXEL))


def _h264_args(*, crf: int, max_bitrate: int) -> list[str]:
    """The H.264 settings every MP4 shares; docs/design.md gives the reason for each."""
    return [
        '-c:v', 'libx264',
        '-preset', 'veryfast',
        '-crf', str(crf),
        '-maxrate', str(max_bitrate),
        '-bufsize', str(2 * max_bitrate),
        '-force_key_frames', 'expr:gte(t,n_forced*2)',
        '-movflags', '+faststart',
    ]  # fmt: skip
