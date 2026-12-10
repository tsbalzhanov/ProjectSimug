import asyncio
import contextlib
from collections.abc import AsyncGenerator
from typing import Any


async def spawn(*command: str, **kwargs: Any) -> asyncio.subprocess.Process:
    """Start a child process with stdin closed, never through a shell; launch failures raise `OSError`.

    Enter `kill_on_exit` with the child before the next `await`, so a cancellation can't leave it unmanaged.
    """
    return await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.DEVNULL, **kwargs)


@contextlib.asynccontextmanager
async def kill_on_exit(child: asyncio.subprocess.Process) -> AsyncGenerator[asyncio.subprocess.Process]:
    """On exit, kill `child` if it is still running, then reap it.

    Reaping is shielded so that a cancellation of the surrounding task can't leave a zombie behind.
    """
    try:
        yield child
    finally:
        if child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                child.kill()
            await asyncio.shield(child.wait())
