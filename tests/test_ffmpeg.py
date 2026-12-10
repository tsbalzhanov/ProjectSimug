import asyncio
import os
import pathlib
from typing import Any

import pytest

from simug.media import ffmpeg
from simug.media.ffmpeg import FfmpegError, parse_out_time, run_ffmpeg


async def test_reports_progress(webm: pathlib.Path) -> None:
    seen: list[float] = []
    await run_ffmpeg(['-i', str(webm), '-f', 'null', '-'], on_progress=seen.append)
    assert seen
    assert seen == sorted(seen)
    assert seen[-1] == pytest.approx(2.0, abs=0.2)


async def test_failure_raises_with_stderr(tmp_path: pathlib.Path) -> None:
    with pytest.raises(FfmpegError, match='No such file'):
        await run_ffmpeg(['-i', str(tmp_path / 'missing.webm'), '-f', 'null', '-'])


async def test_launch_failure_raises(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(ffmpeg, 'FFMPEG', 'definitely-not-ffmpeg')
    with pytest.raises(FfmpegError, match='definitely-not-ffmpeg'):
        await run_ffmpeg(['-version'])
    assert any(record.levelname == 'WARNING' for record in caplog.records)


def _record_pids(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    pids: list[int] = []
    real = asyncio.create_subprocess_exec

    async def spy(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        child = await real(*args, **kwargs)
        pids.append(child.pid)
        return child

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spy)
    return pids


def _assert_dead(pid: int) -> None:
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_cancel_kills_process(webm: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pids = _record_pids(monkeypatch)
    task = asyncio.create_task(run_ffmpeg(['-re', '-stream_loop', '-1', '-i', str(webm), '-f', 'null', '-']))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(pids) == 1
    _assert_dead(pids[0])


@pytest.mark.parametrize(
    'error',
    [RuntimeError('boom'), OSError('disk full')],
    ids=['error', 'OSError is not taken for a launch failure'],  # FfmpegError is not an OSError
)
async def test_on_progress_error_propagates_and_kills(
    webm: pathlib.Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    pids = _record_pids(monkeypatch)

    def fail(_: float) -> None:
        raise error

    with pytest.raises(type(error), match=str(error)):
        await run_ffmpeg(['-re', '-stream_loop', '-1', '-i', str(webm), '-f', 'null', '-'], on_progress=fail)
    _assert_dead(pids[0])


def test_parse_out_time() -> None:
    assert parse_out_time('out_time_us=4100000\n') == 4.1
    assert parse_out_time('out_time_us=N/A') is None
    assert parse_out_time('fps=25') is None
