import asyncio
import logging
import pathlib
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

# fmt: off
from simug.jobs import FileRequest, Job, JobManager, RemoteFile, display_name
from simug.media.errors import ConversionError
from simug.media.ffmpeg import FfmpegError
from simug.progress import (
    ENCODING_FAILED_REASON, GONE, INTERRUPTED_REASON, RESUMED, SAVE_FAILED_REASON,
    TIME_LIMIT_REASON, UNEXPECTED_REASON, StatusUpdater, download_text, error_text, queued_text
)
from simug.state import StateStore


# fmt: on


USER = 7


def request(message_id: int, file_name: str | None = 'clip.webm', file_size: int = 1234) -> FileRequest:
    return FileRequest(USER, USER, message_id, file_name, file_size)


class FakeJobMessages:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.edits: list[tuple[int, str]] = []
        self.deleted: list[int] = []
        self.send_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.send_gates: dict[int, asyncio.Event] = {}  # replies to these messages wait for the event
        self.sending: list[int] = []  # replies that have started, gated or not
        self.files: dict[int, RemoteFile | Exception | None] = {}  # message id -> what find_file gives
        self.asked: list[int] = []  # message ids find_file was called with
        self.edit_error: Exception | None = None

    async def send_status(self, request: FileRequest, text: str) -> int:
        self.sending.append(request.message_id)
        if self.send_error is not None:
            raise self.send_error
        if (gate := self.send_gates.get(request.message_id)) is not None:
            await gate.wait()
        self.sent.append((request.message_id, text))
        return 900 + len(self.sent)

    async def edit_status(self, job: Job, text: str) -> None:
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append((job.message_id, text))

    async def delete_status(self, job: Job) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(job.message_id)

    async def find_file(self, user_id: int, message_id: int) -> RemoteFile | None:
        self.asked.append(message_id)
        result = self.files[message_id]
        if isinstance(result, Exception):
            raise result
        return result


class GatedPipeline:
    """A pipeline whose jobs finish only when the test releases them."""

    def __init__(self) -> None:
        self.jobs: list[Job] = []
        self.log: list[tuple[str, int]] = []
        self.errors: dict[int, BaseException] = {}
        self.texts: dict[int, str] = {}  # shown with set_now once released
        self._release: dict[int, asyncio.Event] = {}

    def _gate(self, message_id: int) -> asyncio.Event:
        return self._release.setdefault(message_id, asyncio.Event())

    def release(self, *message_ids: int) -> None:
        for message_id in message_ids:
            self._gate(message_id).set()

    def started(self, message_id: int) -> bool:
        return ('start', message_id) in self.log

    async def pipeline(self, job: Job, status: StatusUpdater) -> None:
        self.jobs.append(job)
        self.log.append(('start', job.message_id))
        await self._gate(job.message_id).wait()
        if (text := self.texts.get(job.message_id)) is not None:
            await status.set_now(text)
        if (error := self.errors.get(job.message_id)) is not None:
            raise error
        self.log.append(('end', job.message_id))


async def wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(2):
        while not predicate():  # noqa: ASYNC110 - the manager exposes no event to wait on
            await asyncio.sleep(0.001)


def disk_full(user_id: int, message_id: int) -> None:
    """Stands in for a StateStore method whose save fails."""
    raise OSError('disk full')


def updaters_idle(manager: JobManager) -> bool:
    """No waiting job has a status edit scheduled."""
    return all(entry.status._task is None for entry in manager._waiting)


@pytest.fixture
def state(tmp_path: pathlib.Path) -> StateStore:
    return StateStore(tmp_path / 'state.json')


@pytest.fixture
def telegram() -> FakeJobMessages:
    return FakeJobMessages()


@pytest.fixture
def gated_pipeline() -> GatedPipeline:
    return GatedPipeline()


ManagerFactory = Callable[..., JobManager]


@pytest.fixture
def make_manager(state: StateStore, telegram: FakeJobMessages, gated_pipeline: GatedPipeline) -> ManagerFactory:
    """Build a JobManager on the shared fakes; keyword arguments override the defaults."""

    def _make(**overrides: Any) -> JobManager:
        arguments: dict[str, Any] = {
            'state': state,
            'telegram': telegram,
            'pipeline': gated_pipeline.pipeline,
            'time_limit_seconds': 60,
            'status_interval_seconds': 0.01,
        }
        return JobManager(**(arguments | overrides))

    return _make


@pytest.fixture
def manager(make_manager: ManagerFactory) -> JobManager:
    return make_manager()


Starter = Callable[[JobManager], asyncio.Task[None]]


@pytest.fixture
async def start_worker() -> AsyncIterator[Starter]:
    tasks: list[asyncio.Task[None]] = []

    def start(manager: JobManager) -> asyncio.Task[None]:
        tasks.append(task := asyncio.create_task(manager.run()))
        return task

    yield start
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_resume_distinguishes_gone_from_fetch_error(
    manager: JobManager, telegram: FakeJobMessages, state: StateStore
) -> None:
    for message_id in (10, 11, 12):
        state.add_in_progress(USER, message_id, 900 + message_id)
    telegram.files = {10: RemoteFile('a.webm', 5), 11: None, 12: ConnectionError('offline')}
    await manager.resume()
    assert sorted(telegram.edits) == [(10, RESUMED), (11, GONE), (12, queued_text(2, resumed=True))]
    assert [pending_job.message_id for pending_job in state.pending()] == [10, 12]
    assert state.is_known(USER, 11)
    found, unknown = manager.waiting()
    assert (found.message_id, found.file_name, found.file_size) == (10, 'a.webm', 5)
    # A fetch error queues the job with its file unknown; the download fetches the message again.
    assert unknown == Job(user_id=USER, chat_id=USER, message_id=12, status_message_id=912, file_name=None, file_size=0)


async def test_resume_fails_jobs_that_were_running_when_the_bot_stopped(
    manager: JobManager, telegram: FakeJobMessages, state: StateStore
) -> None:
    state.add_in_progress(USER, 10, 910)
    state.add_in_progress(USER, 11, 911)
    state.mark_started(USER, 10)
    telegram.files = {11: RemoteFile('b.webm', 6)}
    await manager.resume()
    assert sorted(telegram.edits) == [(10, error_text(INTERRUPTED_REASON)), (11, RESUMED)]
    assert telegram.asked == [11]
    assert [pending_job.message_id for pending_job in state.pending()] == [11]


async def test_resumed_jobs_show_resumed_positions_as_queue_drains(
    manager: JobManager,
    telegram: FakeJobMessages,
    gated_pipeline: GatedPipeline,
    state: StateStore,
    start_worker: Starter,
) -> None:
    for message_id in (10, 11, 12):
        state.add_in_progress(USER, message_id, 900 + message_id)
    telegram.files = {10: RemoteFile('a.webm', 5), 11: RemoteFile('b.webm', 5), 12: RemoteFile('c.webm', 5)}
    await manager.resume()
    start_worker(manager)
    await wait_until(lambda: gated_pipeline.started(10))
    gated_pipeline.release(10)  # 11 keeps running, so 12 moves up to second place and stays queued
    await wait_until(lambda: gated_pipeline.started(11))
    await wait_until(lambda: (12, queued_text(2, resumed=True)) in telegram.edits)
    queued = [text for _, text in telegram.edits if text.startswith('⏳')]
    assert queued == []  # every queued text carries the resumed line
    assert (11, queued_text(2, resumed=True)) in telegram.edits


async def test_resume_status_edit_failure_is_logged(
    manager: JobManager, telegram: FakeJobMessages, state: StateStore, caplog: pytest.LogCaptureFixture
) -> None:
    state.add_in_progress(USER, 10, 910)
    state.add_in_progress(USER, 11, 911)
    telegram.files = {10: None, 11: None}
    telegram.edit_error = RuntimeError('edit failed')
    with caplog.at_level(logging.WARNING):
        await manager.resume()
    assert 'could not update status for message 10' in caplog.text
    assert 'could not update status for message 11' in caplog.text
    assert state.pending() == []


async def test_resume_mark_done_failure_stops_start_up(
    manager: JobManager,
    state: StateStore,
    tmp_path: pathlib.Path,
    break_state_saving: Callable[[pathlib.Path], pathlib.Path],
) -> None:
    state.add_in_progress(USER, 10, 910)
    state.mark_started(USER, 10)
    break_state_saving(tmp_path)
    with pytest.raises(OSError, match=r'state\.json'):
        await manager.resume()


async def test_accept_first_job_shows_download_text(
    manager: JobManager,
    telegram: FakeJobMessages,
    gated_pipeline: GatedPipeline,
    state: StateStore,
    start_worker: Starter,
) -> None:
    start_worker(manager)
    await manager.accept(FileRequest(7, 7, 5, 'clip.webm', 1234))
    assert telegram.sent == [(5, download_text('clip.webm', 0, 1234))]
    assert state.is_known(7, 5)
    await wait_until(lambda: gated_pipeline.started(5))
    assert gated_pipeline.jobs == [
        Job(user_id=7, chat_id=7, message_id=5, status_message_id=901, file_name='clip.webm', file_size=1234)
    ]


async def test_duplicate_message_is_ignored(manager: JobManager, telegram: FakeJobMessages) -> None:
    await manager.accept(request(5))
    await manager.accept(request(5))
    assert len(telegram.sent) == 1
    assert [job.message_id for job in manager.waiting()] == [5]


async def test_failed_reply_records_nothing(manager: JobManager, telegram: FakeJobMessages, state: StateStore) -> None:
    telegram.send_error = RuntimeError('boom')
    with pytest.raises(RuntimeError):
        await manager.accept(request(5))
    assert not state.is_known(USER, 5)
    assert manager.waiting() == []


async def test_failed_state_save_shows_error_and_does_not_queue(
    manager: JobManager,
    telegram: FakeJobMessages,
    state: StateStore,
    tmp_path: pathlib.Path,
    break_state_saving: Callable[[pathlib.Path], pathlib.Path],
) -> None:
    break_state_saving(tmp_path)
    await manager.accept(request(5))
    assert telegram.edits == [(5, error_text(SAVE_FAILED_REASON))]
    assert manager.waiting() == []
    assert not state.is_known(USER, 5)


async def test_runs_fifo_one_at_a_time(
    manager: JobManager, gated_pipeline: GatedPipeline, start_worker: Starter
) -> None:
    start_worker(manager)
    for message_id in (5, 6, 7):
        await manager.accept(request(message_id))
    gated_pipeline.release(5, 6, 7)
    await wait_until(lambda: len(gated_pipeline.log) == 6)
    assert gated_pipeline.log == [('start', 5), ('end', 5), ('start', 6), ('end', 6), ('start', 7), ('end', 7)]


async def test_drain_edits_each_waiting_job_once_per_change(
    manager: JobManager, telegram: FakeJobMessages, gated_pipeline: GatedPipeline, start_worker: Starter
) -> None:
    start_worker(manager)
    await manager.accept(request(5))
    await wait_until(lambda: gated_pipeline.started(5))
    for message_id in (6, 7, 8):
        await manager.accept(request(message_id))
    assert [text for _, text in telegram.sent[1:]] == [queued_text(2), queued_text(3), queued_text(4)]
    await wait_until(lambda: updaters_idle(manager))
    assert telegram.edits == []
    gated_pipeline.release(5)
    await wait_until(lambda: gated_pipeline.started(6) and len(telegram.edits) >= 2 and updaters_idle(manager))
    assert telegram.edits == [(7, queued_text(2)), (8, queued_text(3))]


async def test_job_appended_when_idle_is_not_shown_queued(
    manager: JobManager, telegram: FakeJobMessages, gated_pipeline: GatedPipeline, start_worker: Starter
) -> None:
    start_worker(manager)
    await manager.accept(request(5))
    gated_pipeline.release(5)
    await wait_until(lambda: telegram.deleted == [5])
    shown = [text for _, text in telegram.sent + telegram.edits]
    assert not any(text.startswith('⏳') for text in shown)


async def test_worker_starting_during_reply_corrects_position(
    manager: JobManager, telegram: FakeJobMessages, gated_pipeline: GatedPipeline, start_worker: Starter
) -> None:
    start_worker(manager)
    await manager.accept(request(5))
    await wait_until(lambda: gated_pipeline.started(5))
    await manager.accept(request(6))
    telegram.send_gates[7] = reply_gate = asyncio.Event()
    accepting = asyncio.create_task(manager.accept(request(7)))
    await wait_until(lambda: 7 in telegram.sending)  # position 3 is computed and the reply is in flight
    gated_pipeline.release(5)
    await wait_until(lambda: gated_pipeline.started(6))
    reply_gate.set()
    await accepting
    assert telegram.sent[-1] == (7, queued_text(3))
    await wait_until(lambda: any(message_id == 7 for message_id, _ in telegram.edits) and updaters_idle(manager))
    assert [edit for edit in telegram.edits if edit[0] == 7] == [(7, queued_text(2))]


async def test_success_deletes_status_and_marks_done(
    manager: JobManager,
    telegram: FakeJobMessages,
    gated_pipeline: GatedPipeline,
    state: StateStore,
    start_worker: Starter,
) -> None:
    start_worker(manager)
    gated_pipeline.release(5)
    await manager.accept(request(5))
    await wait_until(lambda: state.pending() == [])
    assert telegram.deleted == [5]
    assert state.is_known(USER, 5)


async def test_delete_failure_is_logged_not_shown(
    manager: JobManager,
    telegram: FakeJobMessages,
    gated_pipeline: GatedPipeline,
    state: StateStore,
    start_worker: Starter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    telegram.delete_error = RuntimeError('delete failed')
    start_worker(manager)
    gated_pipeline.release(5)
    with caplog.at_level(logging.WARNING):
        await manager.accept(request(5))
        await wait_until(lambda: state.pending() == [])
    assert telegram.edits == []
    assert 'could not delete status for message 5' in caplog.text
    assert state.is_known(USER, 5)


async def test_job_is_marked_started_while_running(
    manager: JobManager, gated_pipeline: GatedPipeline, state: StateStore, start_worker: Starter
) -> None:
    start_worker(manager)
    await manager.accept(request(5))
    await wait_until(lambda: gated_pipeline.started(5))
    assert state.pending()[0].started is True


@pytest.mark.parametrize(
    ('error', 'text'),
    [
        (ConversionError('bad file'), error_text('bad file')),
        (FfmpegError('ffmpeg exited with code 1'), error_text(ENCODING_FAILED_REASON)),
        (RuntimeError('boom'), error_text(UNEXPECTED_REASON)),
    ],
)
async def test_errors_are_shown_and_job_marked_done(
    error: Exception,
    text: str,
    manager: JobManager,
    telegram: FakeJobMessages,
    gated_pipeline: GatedPipeline,
    state: StateStore,
    start_worker: Starter,
) -> None:
    gated_pipeline.errors[5] = error
    gated_pipeline.release(5, 6)
    start_worker(manager)
    await manager.accept(request(5))
    await manager.accept(request(6))
    await wait_until(lambda: telegram.deleted == [6])
    assert telegram.edits == [(5, text)]
    assert state.pending() == []
    assert state.is_known(USER, 5) and state.is_known(USER, 6)


async def test_time_limit_shows_error_and_marks_done(
    make_manager: ManagerFactory, state: StateStore, telegram: FakeJobMessages, start_worker: Starter
) -> None:
    manager = make_manager(time_limit_seconds=0.05)
    start_worker(manager)
    await manager.accept(request(5))  # never released
    await wait_until(lambda: state.pending() == [])
    assert telegram.edits == [(5, error_text(TIME_LIMIT_REASON))]
    assert telegram.deleted == []


async def test_mark_started_failure_shows_unexpected_error(
    manager: JobManager,
    telegram: FakeJobMessages,
    gated_pipeline: GatedPipeline,
    state: StateStore,
    start_worker: Starter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(state, 'mark_started', disk_full)
    start_worker(manager)
    await manager.accept(request(5))
    await wait_until(lambda: state.pending() == [])  # mark_done was still tried, and worked
    assert telegram.edits == [(5, error_text(UNEXPECTED_REASON))]
    assert gated_pipeline.jobs == []
    assert state.is_known(USER, 5)


async def test_mark_done_failure_is_logged_and_job_stays_pending(
    manager: JobManager,
    telegram: FakeJobMessages,
    gated_pipeline: GatedPipeline,
    state: StateStore,
    start_worker: Starter,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(state, 'mark_done', disk_full)
    start_worker(manager)
    gated_pipeline.release(5)
    await manager.accept(request(5))
    await wait_until(lambda: 'could not mark message 5 done' in caplog.text)
    assert telegram.deleted == [5]
    assert [pending_job.message_id for pending_job in state.pending()] == [5]


async def test_cancel_while_running_clears_started_and_keeps_entry(
    manager: JobManager, gated_pipeline: GatedPipeline, state: StateStore, start_worker: Starter
) -> None:
    task = start_worker(manager)
    await manager.accept(request(5))
    await wait_until(lambda: gated_pipeline.started(5))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert [(pending_job.message_id, pending_job.started) for pending_job in state.pending()] == [(5, False)]


async def test_clear_started_failure_does_not_replace_the_cancellation(
    manager: JobManager,
    gated_pipeline: GatedPipeline,
    state: StateStore,
    start_worker: Starter,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(state, 'clear_started', disk_full)
    task = start_worker(manager)
    await manager.accept(request(5))
    await wait_until(lambda: gated_pipeline.started(5))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert 'could not clear the started flag for message 5' in caplog.text


async def test_cancel_run_closes_waiting_updaters_and_keeps_entries(
    make_manager: ManagerFactory,
    telegram: FakeJobMessages,
    gated_pipeline: GatedPipeline,
    state: StateStore,
    start_worker: Starter,
) -> None:
    # A long interval keeps the second set of each waiting job scheduled, whatever the timing.
    manager = make_manager(status_interval_seconds=60)
    task = start_worker(manager)
    await manager.accept(request(5))
    await wait_until(lambda: gated_pipeline.started(5))
    await manager.accept(request(6))
    await manager.accept(request(7))
    await wait_until(lambda: updaters_idle(manager))
    for entry in manager._waiting:
        entry.status.set(f'sent {entry.job.message_id}')
    await wait_until(lambda: len(telegram.edits) == 2 and updaters_idle(manager))
    for entry in manager._waiting:
        entry.status.set('never sent')
    assert not updaters_idle(manager)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [entry.status._task for entry in manager._waiting] == [None, None]
    assert all(text != 'never sent' for _, text in telegram.edits)
    assert [pending_job.message_id for pending_job in state.pending()] == [5, 6, 7]


async def test_success_discards_a_throttled_text_while_the_status_is_deleted(
    make_manager: ManagerFactory, telegram: FakeJobMessages, start_worker: Starter
) -> None:
    deleting = asyncio.Event()
    release = asyncio.Event()
    delete_status = telegram.delete_status

    async def slow_delete(job: Job) -> None:
        deleting.set()
        await release.wait()
        await delete_status(job)

    telegram.delete_status = slow_delete  # type: ignore[method-assign]

    async def pipeline(job: Job, status: StatusUpdater) -> None:
        status.set('first')
        await wait_until(lambda: (job.message_id, 'first') in telegram.edits)
        status.set('late progress')  # throttled by the interval, still pending when the job returns

    manager = make_manager(pipeline=pipeline, status_interval_seconds=0.1)
    start_worker(manager)
    await manager.accept(request(5))
    await deleting.wait()
    await asyncio.sleep(0.3)  # past the throttle deadline while the delete is still in flight
    release.set()
    await wait_until(lambda: telegram.deleted == [5])
    assert telegram.edits == [(5, 'first')]


async def test_pipeline_cancelled_error_without_shutdown_does_not_stop_queue(
    manager: JobManager,
    gated_pipeline: GatedPipeline,
    state: StateStore,
    start_worker: Starter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    gated_pipeline.errors[5] = asyncio.CancelledError()
    gated_pipeline.release(5, 6)
    start_worker(manager)
    with caplog.at_level(logging.ERROR):
        await manager.accept(request(5))
        await manager.accept(request(6))
        await wait_until(lambda: ('end', 6) in gated_pipeline.log)
    assert 'Job for message 5 was cancelled' in caplog.text
    assert [(pending_job.message_id, pending_job.started) for pending_job in state.pending()] == [(5, False)]


async def test_started_job_never_receives_a_queued_text_scheduled_before_it_started(
    make_manager: ManagerFactory, telegram: FakeJobMessages, gated_pipeline: GatedPipeline, start_worker: Starter
) -> None:
    manager = make_manager(status_interval_seconds=0.2)
    start_worker(manager)
    await manager.accept(request(5))
    await wait_until(lambda: gated_pipeline.started(5))
    await manager.accept(request(6))
    await manager.accept(request(7))
    await wait_until(lambda: updaters_idle(manager))
    for entry in manager._waiting:
        await entry.status.set_now('shown')  # so the next set() is throttled and still pending at the pop
        entry.status.set('stale queued text')
    gated_pipeline.release(5)
    await wait_until(lambda: gated_pipeline.started(6))
    await asyncio.sleep(0.4)
    assert (6, 'stale queued text') not in telegram.edits


def test_display_name_falls_back_for_missing_names() -> None:
    assert display_name(None) == display_name('') == 'file'
    assert display_name('a.webm') == 'a.webm'
    job = Job(user_id=USER, chat_id=USER, message_id=1, status_message_id=101, file_name=None, file_size=0)
    assert job.display_name == 'file'
