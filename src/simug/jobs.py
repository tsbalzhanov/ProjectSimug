"""JobManager: records, queues and runs jobs one at a time, globally, and owns their status messages."""

import asyncio
import collections
import dataclasses
import functools
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

# fmt: off
from simug.media.errors import ConversionError
from simug.media.ffmpeg import FfmpegError
from simug.progress import (
    ENCODING_FAILED_REASON, GONE, INTERRUPTED_REASON, RESUMED, SAVE_FAILED_REASON,
    TIME_LIMIT_REASON, UNEXPECTED_REASON, StatusUpdater, download_text, error_text, queued_text
)
from simug.state import PendingJob, StateStore


# fmt: on


_logger = logging.getLogger(__name__)

FALLBACK_NAME = 'file'  # shown and used for output names when Telegram gives no file name


@dataclasses.dataclass(frozen=True, slots=True)
class Job:
    user_id: int
    chat_id: int
    message_id: int
    status_message_id: int
    file_name: str | None
    file_size: int

    @property
    def display_name(self) -> str:
        return display_name(self.file_name)


@dataclasses.dataclass(frozen=True, slots=True)
class FileRequest:
    """A user message asking for a conversion, before it is queued as a Job."""

    user_id: int
    chat_id: int
    message_id: int
    file_name: str | None
    file_size: int


@dataclasses.dataclass(frozen=True, slots=True)
class RemoteFile:
    """What Telegram still reports about a message's file; None fields mean no file."""

    name: str | None
    size: int | None


@dataclasses.dataclass(frozen=True, slots=True)
class _QueuedJob:
    job: Job
    status: StatusUpdater  # open from acceptance until the job ends, so queue positions and progress share a throttle
    resumed: bool


class JobMessages(Protocol):
    """The Telegram calls JobManager needs: a job's status message, and its file for resume."""

    async def send_status(self, request: FileRequest, text: str) -> int: ...

    async def edit_status(self, job: Job, text: str) -> None: ...

    async def delete_status(self, job: Job) -> None: ...

    async def find_file(self, user_id: int, message_id: int) -> RemoteFile | None: ...


Pipeline = Callable[[Job, StatusUpdater], Awaitable[None]]


class JobManager:
    """Owns a job's whole life: recorded in state, queued, run one at a time, its status message, done."""

    def __init__(
        self,
        *,
        state: StateStore,
        telegram: JobMessages,
        pipeline: Pipeline,
        time_limit_seconds: float,
        status_interval_seconds: float = 3.0,
    ) -> None:
        self._state = state
        self._telegram = telegram
        self._pipeline = pipeline
        self._time_limit_seconds = time_limit_seconds
        self._status_interval_seconds = status_interval_seconds
        self._waiting: collections.deque[_QueuedJob] = collections.deque()
        self._running: _QueuedJob | None = None
        self._wakeup = asyncio.Event()

    def waiting(self) -> list[Job]:
        """A copy of the jobs waiting to start, in order (not the running one)."""
        return [entry.job for entry in self._waiting]

    async def resume(self) -> None:
        """Settle the jobs a previous run left pending; call on start, before `run` and before accepting files."""
        for pending in self._state.pending():
            if pending.started:
                # The process died while working on this job (crash or OOM kill); retrying it
                # could kill the bot again, on every restart.
                job = _job_from_pending(pending, None)
                self._state.mark_done(pending.user_id, pending.message_id)
                _logger.warning('message %s was in progress when the bot stopped; failed', job.message_id)
                await self._edit_status_quietly(job, error_text(INTERRUPTED_REASON))
                continue
            try:
                remote_file = await self._telegram.find_file(pending.user_id, pending.message_id)
            except Exception:
                # Not proof the message is gone: queue it anyway, the download re-fetches it.
                _logger.warning('could not fetch message %s to resume', pending.message_id, exc_info=True)
                remote_file, gone = None, False
            else:
                gone = remote_file is None
            job = _job_from_pending(pending, remote_file)
            if gone:
                self._state.mark_done(pending.user_id, pending.message_id)
                _logger.info('pending message %s is gone; dropped', pending.message_id)
                await self._edit_status_quietly(job, GONE)
                continue
            entry = self._enqueue(job, initial=None, resumed=True)
            position = self._position(len(self._waiting) - 1)
            _logger.info('resumed message %s at position %d', pending.message_id, position)
            await entry.status.set_now(RESUMED if position == 1 else queued_text(position, resumed=True))

    async def accept(self, request: FileRequest) -> None:
        if self._state.is_known(request.user_id, request.message_id):
            return
        # May be stale once the reply returns, if the worker starts a job meanwhile; the refresh
        # below corrects it through the updater, which drops it if unchanged.
        position = self._position(len(self._waiting))
        text = (
            queued_text(position)
            if position > 1
            else download_text(display_name(request.file_name), 0, request.file_size)
        )
        status_message_id = await self._telegram.send_status(request, text)
        job = Job(
            user_id=request.user_id,
            chat_id=request.chat_id,
            message_id=request.message_id,
            status_message_id=status_message_id,
            file_name=request.file_name,
            file_size=request.file_size,
        )
        try:
            self._state.add_in_progress(request.user_id, request.message_id, status_message_id)
        except OSError:
            _logger.warning('could not save state for message %s; job not queued', request.message_id, exc_info=True)
            await self._telegram.edit_status(job, error_text(SAVE_FAILED_REASON))
            return
        self._enqueue(job, initial=text, resumed=False)
        self._refresh_positions()
        _logger.info('queued message %s from %s', request.message_id, request.user_id)

    async def run(self) -> None:
        """Run waiting jobs one at a time, forever; cancel the task to stop."""
        try:
            while True:
                while not self._waiting:
                    self._wakeup.clear()
                    await self._wakeup.wait()
                # Pop and mark running with no await in between, so positions stay exact.
                entry = self._waiting.popleft()
                self._running = entry
                # A queued text set while it waited must not overwrite the progress of a job that has started.
                entry.status.discard_pending()
                self._refresh_positions()
                try:
                    await self._run_one(entry)
                except asyncio.CancelledError:
                    if (task := asyncio.current_task()) is not None and task.cancelling() > 0:
                        raise
                    _logger.exception('Job for message %s was cancelled', entry.job.message_id)
                except Exception:
                    _logger.exception('Job for message %s failed', entry.job.message_id)
                finally:
                    self._running = None
        finally:
            # Their state entries stay, so these jobs resume on the next start.
            for waiting in list(self._waiting):
                await waiting.status.close()

    async def _edit_status_quietly(self, job: Job, text: str) -> None:
        try:
            await self._telegram.edit_status(job, text)
        except Exception:
            _logger.warning('could not update status for message %s', job.message_id, exc_info=True)

    def _enqueue(self, job: Job, *, initial: str | None, resumed: bool) -> _QueuedJob:
        status = StatusUpdater(
            functools.partial(self._telegram.edit_status, job), self._status_interval_seconds, initial=initial
        )
        entry = _QueuedJob(job=job, status=status, resumed=resumed)
        self._waiting.append(entry)
        self._wakeup.set()
        return entry

    def _position(self, index: int) -> int:
        """The 1-based position of the job at `index` in the waiting list (1 = starts now)."""
        return (self._running is not None) + index + 1

    def _refresh_positions(self) -> None:
        for index, entry in enumerate(self._waiting):
            # Position 1 is about to start and already shows its first text; a queued text would flicker.
            if (position := self._position(index)) >= 2:
                entry.status.set(queued_text(position, resumed=entry.resumed))

    async def _run_one(self, entry: _QueuedJob) -> None:
        job, status = entry.job, entry.status
        try:
            try:
                # If the process dies before this job finishes, the next start reports it as failed
                # instead of retrying a job that may be what killed it.
                self._state.mark_started(job.user_id, job.message_id)
                async with asyncio.timeout(self._time_limit_seconds):
                    await self._pipeline(job, status)
            except TimeoutError:
                _logger.warning('job for message %s hit the time limit', job.message_id)
                await status.set_now(error_text(TIME_LIMIT_REASON))
            except ConversionError as error:
                _logger.warning('job for message %s failed: %s', job.message_id, error)
                await status.set_now(error_text(str(error)))
            except FfmpegError as error:
                _logger.warning('ffmpeg failed for message %s: %s', job.message_id, error)
                await status.set_now(error_text(ENCODING_FAILED_REASON))
            except Exception:
                _logger.exception('job for message %s failed unexpectedly', job.message_id)
                await status.set_now(error_text(UNEXPECTED_REASON))
            else:
                # A throttled progress text must not edit the message while or after it is deleted.
                status.discard_pending()
                # The media is already delivered: a failed delete must not show an error.
                try:
                    await self._telegram.delete_status(job)
                except Exception:
                    _logger.warning('could not delete status for message %s', job.message_id, exc_info=True)
            # Not reached on CancelledError (shutdown): the job stays pending and resumes.
            try:
                self._state.mark_done(job.user_id, job.message_id)
            except OSError:
                # The user already saw the outcome; the job stays pending and is settled on the next start.
                _logger.exception('could not mark message %s done', job.message_id)
        except asyncio.CancelledError:
            try:
                self._state.clear_started(job.user_id, job.message_id)  # a clean stop: resume it next time
            except OSError:
                _logger.exception('could not clear the started flag for message %s', job.message_id)
            raise
        finally:
            await status.close()


def _job_from_pending(pending: PendingJob, remote_file: RemoteFile | None) -> Job:
    return Job(
        user_id=pending.user_id,
        chat_id=pending.user_id,
        message_id=pending.message_id,
        status_message_id=pending.status_message_id,
        file_name=remote_file.name if remote_file is not None else None,
        file_size=(remote_file.size or 0) if remote_file is not None else 0,
    )


def display_name(file_name: str | None) -> str:
    return file_name or FALLBACK_NAME
