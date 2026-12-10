import asyncio
import collections
import logging
from collections.abc import Callable, Sequence

from simug.media import process


_logger = logging.getLogger(__name__)

FFMPEG = 'ffmpeg'
_STDERR_LINES = 20


class FfmpegError(Exception):
    """ffmpeg could not be launched or exited non-zero."""


async def run_ffmpeg(args: Sequence[str], *, on_progress: Callable[[float], None] | None = None) -> None:
    """Run ffmpeg, reporting seconds of output produced via `on_progress`.

    Cancellation (or any error) kills and reaps the child process.
    """
    tail: collections.deque[str] = collections.deque(maxlen=_STDERR_LINES)
    try:
        child = await process.spawn(
            FFMPEG,
            '-hide_banner',
            '-nostdin',
            '-y',
            '-nostats',
            '-progress',
            'pipe:1',
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as error:
        _logger.warning('could not launch %s', FFMPEG, exc_info=True)
        raise FfmpegError(f'could not launch {FFMPEG}: {error}') from error
    async with process.kill_on_exit(child):
        assert child.stdout is not None and child.stderr is not None
        await asyncio.gather(_read_progress(child.stdout, on_progress), _drain_stderr(child.stderr, tail))
        returncode = await child.wait()
    if returncode != 0:
        raise FfmpegError(f'ffmpeg exited with code {returncode}:\n' + '\n'.join(tail))


async def _read_progress(stream: asyncio.StreamReader, on_progress: Callable[[float], None] | None) -> None:
    async for line_bytes in stream:
        if (seconds := parse_out_time(line_bytes.decode(errors='replace'))) is not None and on_progress is not None:
            on_progress(seconds)


def parse_out_time(line: str) -> float | None:
    """Parse an `out_time_us=N` progress line into seconds; None for anything else."""
    key, separator, value = line.strip().partition('=')
    if not separator or key != 'out_time_us':
        return None
    try:
        return int(value) / 1_000_000
    except ValueError:
        return None


async def _drain_stderr(stream: asyncio.StreamReader, tail: collections.deque[str]) -> None:
    async for line_bytes in stream:
        tail.append(line_bytes.decode(errors='replace').rstrip())
