import asyncio
import os

import pytest

from simug.media.process import kill_on_exit, spawn


def _assert_dead(pid: int) -> None:
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_spawn_closes_stdin() -> None:
    async with kill_on_exit(await spawn('cat', stdout=asyncio.subprocess.PIPE)) as child:
        stdout, _ = await asyncio.wait_for(child.communicate(), timeout=10)
    assert stdout == b'' and child.returncode == 0


async def test_launch_failure_propagates() -> None:
    with pytest.raises(OSError, match='nope'):
        await spawn('/nonexistent/nope')


async def test_cancel_kills_and_reaps_child() -> None:
    started = asyncio.Event()
    pids: list[int] = []

    async def worker() -> None:
        async with kill_on_exit(await spawn('sleep', '30')) as child:
            pids.append(child.pid)
            started.set()
            await asyncio.sleep(30)

    task = asyncio.create_task(worker())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_dead(pids[0])


async def test_kill_race_does_not_mask_original_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class Boom(Exception):
        pass

    captured: list[asyncio.subprocess.Process] = []

    async def body() -> None:
        async with kill_on_exit(await spawn('sleep', '30')) as child:
            real_kill = child.kill

            def kill_raising() -> None:
                real_kill()
                raise ProcessLookupError

            monkeypatch.setattr(child, 'kill', kill_raising)
            captured.append(child)
            raise Boom

    with pytest.raises(Boom):
        await body()
    assert captured[0].returncode is not None


async def test_finished_child_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    kills: list[int] = []
    async with kill_on_exit(await spawn('true')) as child:
        monkeypatch.setattr(child, 'kill', lambda: kills.append(child.pid))
        await child.wait()
    assert child.returncode == 0 and kills == []
