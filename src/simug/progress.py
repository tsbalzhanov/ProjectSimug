"""Status message text rendering and a throttled message updater."""

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Awaitable, Callable
from typing import Self


_logger = logging.getLogger(__name__)

# Whole messages.
RESUMED = '🔁 Resumed after restart'
GONE = '⚠️ Original file is no longer available'
UNSUPPORTED = 'Only .webp and .webm files are supported'
HELP = (
    'Send me a .webp or .webm file, as a file (not as a photo or sticker).\n'
    'Static webp becomes a photo, animated webp becomes an animation,\n'
    'and webm becomes an MP4 video.'
)
# Reasons, shown through error_text().
UNSUPPORTED_REASON = 'the file is not a valid webp or webm'
SAVE_FAILED_REASON = 'the server could not save the job; try again later'
INTERRUPTED_REASON = 'the bot stopped while processing this file'
GONE_REASON = 'original file is no longer available'
NO_SPACE_REASON = 'not enough disk space on the server'
TIME_LIMIT_REASON = 'took longer than the time limit'
ENCODING_FAILED_REASON = 'the file could not be encoded'
UNEXPECTED_REASON = 'unexpected error'
UNREADABLE_VIDEO_REASON = 'could not read video'
UNREADABLE_ANIMATION_REASON = 'could not read animation'
NO_VIDEO_STREAM_REASON = 'file has no video stream'
IMAGE_TOO_LARGE_REASON = 'image is too large'
IMAGE_TOO_ELONGATED_REASON = 'image is too long and narrow to send as a photo'
ANIMATION_TOO_LARGE_REASON = 'animation is too large to convert'
UNKNOWN_DURATION_REASON = 'cannot split video: unknown duration'
SPLIT_FAILED_REASON = 'video cannot be split small enough'

# Binary units throughout, labelled KB/MB/GB as most file managers and Telegram clients show them.
KB = 1024
MB = 1024 * KB
GB = 1024 * MB


def queued_text(position: int, *, resumed: bool = False) -> str:
    line = f'⏳ Queued ({ordinal(position)} in line)'
    return f'{RESUMED}\n{line}' if resumed else line


def download_text(name: str, done: int, total: int) -> str:
    return f'⬇️ Downloading {name}\n{_transfer_line(done, total)}'


def convert_text(name: str, *, out_time_seconds: float, duration_seconds: float | None, elapsed_seconds: float) -> str:
    head = f'🎞 Converting {name}\n'
    if not duration_seconds:
        return f'{head}⏱ {format_clock(elapsed_seconds)} elapsed · {format_clock(out_time_seconds)} of video processed'
    fraction = min(max(out_time_seconds / duration_seconds, 0.0), 1.0)
    line = (
        f'{render_bar(fraction)} {math.floor(fraction * 100)}% · '
        f'{format_clock(out_time_seconds)} / {format_clock(duration_seconds)}'
    )
    if fraction > 0:
        remaining = elapsed_seconds / fraction - elapsed_seconds
        line += ' · <1 min left' if remaining < 60 else f' · ~{math.ceil(remaining / 60)} min left'
    return head + line


def convert_image_text(name: str) -> str:
    return f'🎞 Converting {name}…'


def split_text(name: str, part_count: int) -> str:
    return f'✂️ Splitting {name} into {part_count} parts…'


def upload_text(
    name: str, done: int, total: int, *, part_number: int | None = None, part_count: int | None = None
) -> str:
    subject = f'part {part_number}/{part_count}' if part_number is not None and part_count is not None else name
    return f'⬆️ Uploading {subject}\n{_transfer_line(done, total)}'


def error_text(reason: str) -> str:
    return f'❌ Conversion failed: {reason}'


def ordinal(number: int) -> str:
    suffix = 'th' if 10 <= number % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(number % 10, 'th')
    return f'{number}{suffix}'


def _transfer_line(done: int, total: int) -> str:
    fraction = min(done / total, 1.0) if total > 0 else 0.0
    percent = math.floor(fraction * 100)
    return f'{render_bar(fraction)} {percent}% · {format_bytes(done)} / {format_bytes(total)}'


def render_bar(fraction: float, width: int = 14) -> str:
    filled = round(min(max(fraction, 0.0), 1.0) * width)
    return '▓' * filled + '░' * (width - filled)


def format_bytes(size: int) -> str:
    if size < MB:
        return f'{size / KB:.0f} KB'
    if size < GB:
        return f'{size / MB:.0f} MB'
    return f'{size / GB:.1f} GB'


def format_clock(total_seconds: float) -> str:
    total = int(total_seconds)
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    return f'{hours}:{minutes:02d}:{seconds:02d}' if hours else f'{minutes}:{seconds:02d}'


class StatusUpdater:
    """Edits one message: `set` is throttled (latest wins), `set_now` is immediate.

    Idle costs nothing: a background task exists only while there is text waiting to be sent, so
    one updater per queued job is cheap. The first `set` after a quiet period is sent at once.
    Unchanged text is never re-sent; edit errors are logged and swallowed. `close` drops any text
    still waiting.
    """

    def __init__(
        self, edit: Callable[[str], Awaitable[None]], interval_seconds: float = 3.0, *, initial: str | None = None
    ) -> None:
        self._edit = edit
        self._interval_seconds = interval_seconds
        self._pending: str | None = None
        self._shown_text = initial  # text the message already shows, so it isn't sent again
        self._last_sent_at = -math.inf
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    def set(self, text: str) -> None:
        self._pending = text
        if self._task is None:
            self._task = asyncio.create_task(self._flush())

    async def set_now(self, text: str) -> None:
        self._pending = None
        async with self._lock:
            await self._send(text)

    def discard_pending(self) -> None:
        """Drop text from `set` that is not sent yet; an edit already in flight is left alone."""
        self._pending = None

    async def close(self) -> None:
        task, self._task = self._task, None
        self._pending = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _flush(self) -> None:
        try:
            while self._pending is not None:
                # Re-checked after each sleep: a set_now meanwhile moves the deadline back.
                # ASYNC110 is a false positive here: this sleeps until a deadline, it doesn't poll.
                while (delay := self._last_sent_at + self._interval_seconds - time.monotonic()) > 0:  # noqa: ASYNC110
                    await asyncio.sleep(delay)
                async with self._lock:
                    # Take pending under the lock so a concurrent set_now can't be followed
                    # by an older flush.
                    text, self._pending = self._pending, None
                    if text is not None:
                        await self._send(text)
        finally:
            # Only clear our own handle: close() may already have replaced it.
            if self._task is asyncio.current_task():
                self._task = None

    async def _send(self, text: str) -> None:
        if text == self._shown_text:
            return
        self._last_sent_at = time.monotonic()
        try:
            await self._edit(text)
        except Exception:
            _logger.warning('status edit failed', exc_info=True)
        else:
            self._shown_text = text
