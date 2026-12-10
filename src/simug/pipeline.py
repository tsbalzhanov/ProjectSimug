"""One job's file work: download → detect → convert → (split) → upload."""

import asyncio
import functools
import math
import pathlib
import shutil
import time
from collections.abc import Callable
from typing import Protocol, assert_never

# fmt: off
from simug.config import Settings
from simug.jobs import FALLBACK_NAME, Job
from simug.media.errors import ConversionError
from simug.media.images import MAX_PHOTO_BYTES, webp_to_photo
from simug.media.probe import MediaKind, VideoInfo, detect_kind, probe_animation, probe_video
from simug.media.video import make_thumbnail, split_mp4, webm_to_mp4, webp_to_mp4
from simug.progress import (
    GB, NO_SPACE_REASON, UNSUPPORTED_REASON, StatusUpdater,
    convert_image_text, convert_text, download_text, split_text, upload_text
)


# fmt: on


# Telegram's upload cap is 4000 chunks of 512 KB (2000 MB); stay safely under it.
MAX_PART_BYTES = int(1.9 * GB)

_UNSAFE_CHARACTERS = str.maketrans('', '', '/\\\x00')
_MAX_STEM_BYTES = 200  # well under the usual 255-byte file name limit, leaving room for suffixes

ProgressCallback = Callable[[int, int], None]  # (done_bytes, total_bytes)


class FileTransfer(Protocol):
    """The Telegram calls the pipeline needs: download the job's file and send the converted results."""

    async def download(self, job: Job, destination: pathlib.Path, on_progress: ProgressCallback) -> pathlib.Path:
        """Download the job's file to `destination` (or a name derived from it); return the path written."""
        ...

    async def send_photo(self, job: Job, path: pathlib.Path) -> None: ...
    async def send_animation(
        self,
        job: Job,
        path: pathlib.Path,
        *,
        info: VideoInfo,
        thumbnail: pathlib.Path | None,
        on_progress: ProgressCallback,
    ) -> None: ...
    async def send_video(
        self,
        job: Job,
        path: pathlib.Path,
        *,
        info: VideoInfo,
        thumbnail: pathlib.Path | None,
        caption: str | None,
        on_progress: ProgressCallback,
    ) -> None: ...


async def run_pipeline(job: Job, status: StatusUpdater, *, telegram: FileTransfer, settings: Settings) -> None:
    """Convert and deliver `job`'s file, showing progress on `status`; errors propagate to the caller."""
    job_dir = settings.paths.work_dir / f'job-{job.user_id}-{job.message_id}'
    try:
        await _download_convert_and_send(job, telegram, settings, status, job_dir)
    finally:
        # Shielded so a cancellation (shutdown) can't leave the files behind.
        await asyncio.shield(asyncio.to_thread(shutil.rmtree, job_dir, ignore_errors=True))


async def _download_convert_and_send(
    job: Job, telegram: FileTransfer, settings: Settings, status: StatusUpdater, job_dir: pathlib.Path
) -> None:
    await asyncio.to_thread(shutil.rmtree, job_dir, ignore_errors=True)
    # Separate directories so a downloaded file can never share a name with an output.
    input_dir, output_dir = job_dir / 'in', job_dir / 'out'
    await asyncio.to_thread(input_dir.mkdir, parents=True)
    await asyncio.to_thread(output_dir.mkdir)
    # The size of a resumed job is unknown (0); the check after the download covers it.
    if job.file_size > 0 and not has_enough_space(job_dir, 4 * job.file_size):
        raise ConversionError(NO_SPACE_REASON)
    name = job.display_name
    await status.set_now(download_text(name, 0, job.file_size))
    input_path = await telegram.download(
        job, input_dir / 'input', lambda done, total: status.set(download_text(name, done, total))
    )
    if (kind := await detect_kind(input_path)) is None:
        raise ConversionError(UNSUPPORTED_REASON)

    match kind:
        case MediaKind.STATIC_WEBP:
            if not has_enough_space(job_dir, MAX_PHOTO_BYTES):
                raise ConversionError(NO_SPACE_REASON)
            await _convert_and_send_photo(job, telegram, status, input_path, output_dir)
        case MediaKind.ANIMATED_WEBP:
            # The MP4's size follows the decoded pixels, not the webp's size (webp stores repeated frames
            # cheaply); at CRF 20 it stays under 2 bytes per pixel, and the pixel cap bounds those.
            if not has_enough_space(job_dir, 2 * settings.limits.max_gif_pixels):
                raise ConversionError(NO_SPACE_REASON)
            await _convert_and_send_animation(job, telegram, settings, status, input_path, output_dir)
        case MediaKind.WEBM:
            size = (await asyncio.to_thread(input_path.stat)).st_size
            if not has_enough_space(job_dir, 3 * size):  # the full MP4 plus its parts
                raise ConversionError(NO_SPACE_REASON)
            await _convert_and_send_video(job, telegram, status, input_path, output_dir)
        case _:
            assert_never(kind)


def has_enough_space(directory: pathlib.Path, needed_bytes: int) -> bool:
    return shutil.disk_usage(directory).free >= needed_bytes


async def _convert_and_send_photo(
    job: Job, telegram: FileTransfer, status: StatusUpdater, input_path: pathlib.Path, output_dir: pathlib.Path
) -> None:
    await status.set_now(convert_image_text(job.display_name))
    photo = output_dir / output_name(job.file_name, '.jpg')
    await asyncio.to_thread(webp_to_photo, input_path, photo)
    await telegram.send_photo(job, photo)


async def _convert_and_send_animation(
    job: Job,
    telegram: FileTransfer,
    settings: Settings,
    status: StatusUpdater,
    input_path: pathlib.Path,
    output_dir: pathlib.Path,
) -> None:
    input_info = await probe_animation(input_path)
    show_convert_progress = await _start_conversion_progress(status, job.display_name, input_info.duration_seconds)
    mp4 = output_dir / output_name(job.file_name, '.mp4')
    await webp_to_mp4(
        input_path, mp4, info=input_info, max_pixels=settings.limits.max_gif_pixels, on_progress=show_convert_progress
    )
    await asyncio.to_thread(input_path.unlink)
    info = await probe_video(mp4)
    thumbnail = await make_thumbnail(mp4, output_dir / 'thumb.jpg')
    await telegram.send_animation(
        job,
        mp4,
        info=info,
        thumbnail=thumbnail,
        on_progress=lambda done, total: status.set(upload_text(mp4.name, done, total)),
    )


async def _convert_and_send_video(
    job: Job, telegram: FileTransfer, status: StatusUpdater, input_path: pathlib.Path, output_dir: pathlib.Path
) -> None:
    name = job.display_name
    input_info = await probe_video(input_path)
    show_convert_progress = await _start_conversion_progress(status, name, input_info.duration_seconds)
    mp4 = output_dir / output_name(job.file_name, '.mp4')
    await webm_to_mp4(input_path, mp4, info=input_info, on_progress=show_convert_progress)
    await asyncio.to_thread(input_path.unlink)  # disk then holds at most the MP4 and its parts
    size = (await asyncio.to_thread(mp4.stat)).st_size
    if size > MAX_PART_BYTES:
        await status.set_now(split_text(name, math.ceil(size / MAX_PART_BYTES)))
    parts = await split_mp4(mp4, output_dir / 'parts', max_part_bytes=MAX_PART_BYTES)
    part_count = len(parts)  # may differ from the estimate shown above; captions use the real count
    if part_count > 1:
        await asyncio.to_thread(mp4.unlink)  # free disk as soon as the parts exist
    for i, part in enumerate(parts, start=1):
        info = await probe_video(part)
        thumbnail = await make_thumbnail(part, output_dir / f'thumb{i}.jpg')
        if part_count > 1:
            named = output_dir / _part_name(job.file_name, i, part_count)
            await asyncio.to_thread(part.rename, named)
            part = named
            caption: str | None = f'Part {i}/{part_count}'
            on_progress: ProgressCallback = functools.partial(_show_part_upload, status, mp4.name, i, part_count)
        else:
            caption = None
            on_progress = functools.partial(_show_upload, status, mp4.name)
        await telegram.send_video(job, part, info=info, thumbnail=thumbnail, caption=caption, on_progress=on_progress)


async def _start_conversion_progress(
    status: StatusUpdater, name: str, duration_seconds: float | None
) -> Callable[[float], None]:
    """Show the conversion at 0 now; return the callback that reports ffmpeg's progress (seconds of output)."""
    start = time.monotonic()
    await status.set_now(
        convert_text(name, out_time_seconds=0.0, duration_seconds=duration_seconds, elapsed_seconds=0.0)
    )

    def show_convert_progress(out_time_seconds: float) -> None:
        status.set(
            convert_text(
                name,
                out_time_seconds=out_time_seconds,
                duration_seconds=duration_seconds,
                elapsed_seconds=time.monotonic() - start,
            )
        )

    return show_convert_progress


def output_name(file_name: str | None, suffix: str) -> str:
    """The user's file name with `suffix`, safe to use as a single path component."""
    return _safe_stem(file_name) + suffix


def _part_name(file_name: str | None, part_number: int, part_count: int) -> str:
    return f'{_safe_stem(file_name)} (part {part_number} of {part_count}).mp4'


def _safe_stem(file_name: str | None) -> str:
    name = (file_name or '').translate(_UNSAFE_CHARACTERS).strip().lstrip('.')
    stem = name.rpartition('.')[0] if '.' in name else name
    stem = stem.encode()[:_MAX_STEM_BYTES].decode(errors='ignore').strip()
    return stem or FALLBACK_NAME


def _show_part_upload(
    status: StatusUpdater, name: str, part_number: int, part_count: int, done: int, total: int
) -> None:
    status.set(upload_text(name, done, total, part_number=part_number, part_count=part_count))


def _show_upload(status: StatusUpdater, name: str, done: int, total: int) -> None:
    status.set(upload_text(name, done, total))
