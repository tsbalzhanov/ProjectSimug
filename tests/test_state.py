import logging
import os
import pathlib
import stat
from collections.abc import Callable

import pytest

from simug.state import PendingJob, StateStore


def test_roundtrip_and_order(tmp_path: pathlib.Path) -> None:
    store = StateStore(tmp_path / 'state.json')
    first = store.add_in_progress(1, 10, 100)
    second = store.add_in_progress(2, 20, 200)
    third = store.add_in_progress(1, 11, 101)
    reloaded = StateStore(tmp_path / 'state.json')
    assert reloaded.pending() == [first, second, third]
    assert reloaded.is_known(1, 10) and not reloaded.is_known(1, 99)


def test_mark_done_moves_entry(tmp_path: pathlib.Path) -> None:
    store = StateStore(tmp_path / 'state.json')
    store.add_in_progress(1, 10, 100)
    store.mark_done(1, 10)
    reloaded = StateStore(tmp_path / 'state.json')
    assert reloaded.pending() == [] and reloaded.is_known(1, 10)


def test_mark_done_unknown_message_is_recorded(tmp_path: pathlib.Path) -> None:
    store = StateStore(tmp_path / 'state.json')
    store.mark_done(1, 5)
    assert StateStore(tmp_path / 'state.json').is_known(1, 5)


def test_done_is_capped_per_user(tmp_path: pathlib.Path) -> None:
    store = StateStore(tmp_path / 'state.json')
    for message_id in range(250):
        store.add_in_progress(1, message_id, 0)
        store.mark_done(1, message_id)
    assert not store.is_known(1, 49) and store.is_known(1, 50) and store.is_known(1, 249)


def test_sequence_continues_after_reload(tmp_path: pathlib.Path) -> None:
    StateStore(tmp_path / 'state.json').add_in_progress(1, 10, 100)
    pending_job = StateStore(tmp_path / 'state.json').add_in_progress(1, 11, 101)
    assert pending_job.sequence == 1


def test_corrupt_file_is_set_aside(tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / 'state.json'
    path.write_text('{"users": {')
    store = StateStore(path)
    assert store.pending() == []
    assert (tmp_path / 'state.json.corrupt').read_text() == '{"users": {'
    assert 'corrupt' in caplog.text


@pytest.mark.parametrize(
    'text',
    [
        '{}',
        '{"next_seq": 0, "users": []}',
        '{"next_seq": 0, "users": {"abc": {"in_progress": [], "done": []}}}',
        '{"next_seq": 1, "users": {"1": {"in_progress": [{"seq": 0}], "done": []}}}',
        '{"next_seq": 1, "users": {"1": {"in_progress": [], "done": ["x"]}}}',
    ],
)
def test_wrongly_shaped_file_is_set_aside(tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture, text: str) -> None:
    path = tmp_path / 'state.json'
    path.write_text(text)
    assert StateStore(path).pending() == []
    assert (tmp_path / 'state.json.corrupt').read_text() == text
    assert 'corrupt' in caplog.text


def test_missing_file_is_empty_without_warning(tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture) -> None:
    store = StateStore(tmp_path / 'state.json')
    assert store.pending() == []
    assert caplog.text == ''


def test_undecodable_file_is_set_aside(tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / 'state.json'
    undecodable_bytes = b'{"users": \xff\xfe'
    path.write_bytes(undecodable_bytes)
    store = StateStore(path)
    assert store.pending() == []
    assert (tmp_path / 'state.json.corrupt').read_bytes() == undecodable_bytes
    assert 'corrupt' in caplog.text


def test_started_flag_roundtrip(tmp_path: pathlib.Path) -> None:
    store = StateStore(tmp_path / 'state.json')
    store.add_in_progress(1, 10, 100)
    store.add_in_progress(1, 11, 101)
    assert [pending_job.started for pending_job in store.pending()] == [False, False]
    store.mark_started(1, 10)
    assert [pending_job.started for pending_job in StateStore(tmp_path / 'state.json').pending()] == [True, False]
    store.clear_started(1, 10)
    assert [pending_job.started for pending_job in StateStore(tmp_path / 'state.json').pending()] == [False, False]


def test_started_flag_ignores_unknown_messages(tmp_path: pathlib.Path) -> None:
    store = StateStore(tmp_path / 'state.json')
    store.mark_started(1, 10)
    store.clear_started(2, 20)
    assert store.pending() == [] and not store.is_known(1, 10)


def test_old_state_file_without_started_loads_as_not_started(tmp_path: pathlib.Path) -> None:
    path = tmp_path / 'state.json'
    path.write_text(
        '{"next_seq": 1, "users": {"1": {"in_progress": '
        '[{"seq": 0, "message_id": 10, "status_message_id": 100}], "done": []}}}'
    )
    assert StateStore(path).pending() == [PendingJob(0, 1, 10, 100, started=False)]


def test_failed_add_rolls_back_including_seq(
    tmp_path: pathlib.Path, break_state_saving: Callable[[pathlib.Path], pathlib.Path]
) -> None:
    store = StateStore(tmp_path / 'state.json')
    store.add_in_progress(1, 10, 100)
    blocker = break_state_saving(tmp_path)
    with pytest.raises(OSError, match=r'state\.json\.tmp'):
        store.add_in_progress(1, 11, 101)
    assert [pending_job.message_id for pending_job in store.pending()] == [10] and not store.is_known(1, 11)
    blocker.rmdir()
    assert store.add_in_progress(1, 11, 101).sequence == 1
    assert [pending_job.sequence for pending_job in StateStore(tmp_path / 'state.json').pending()] == [0, 1]


def test_failed_started_flag_change_rolls_back(
    tmp_path: pathlib.Path, break_state_saving: Callable[[pathlib.Path], pathlib.Path]
) -> None:
    store = StateStore(tmp_path / 'state.json')
    store.add_in_progress(1, 10, 100)
    blocker = break_state_saving(tmp_path)
    with pytest.raises(OSError, match=r'state\.json\.tmp'):
        store.mark_started(1, 10)
    assert [pending_job.started for pending_job in store.pending()] == [False]
    blocker.rmdir()
    store.mark_started(1, 10)
    blocker = break_state_saving(tmp_path)
    with pytest.raises(OSError, match=r'state\.json\.tmp'):
        store.clear_started(1, 10)
    assert [pending_job.started for pending_job in store.pending()] == [True]


def test_failed_mark_done_rolls_back(
    tmp_path: pathlib.Path, break_state_saving: Callable[[pathlib.Path], pathlib.Path]
) -> None:
    store = StateStore(tmp_path / 'state.json')
    store.add_in_progress(1, 10, 100)
    break_state_saving(tmp_path)
    with pytest.raises(OSError, match=r'state\.json\.tmp'):
        store.mark_done(1, 10)
    assert [pending_job.message_id for pending_job in store.pending()] == [10]
    assert [pending_job.message_id for pending_job in StateStore(tmp_path / 'state.json').pending()] == [10]


def test_save_fsyncs_the_parent_directory(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    synced_dirs: list[bool] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        synced_dirs.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        real_fsync(fd)

    monkeypatch.setattr(os, 'fsync', spy)
    StateStore(tmp_path / 'state.json').add_in_progress(1, 10, 100)
    assert synced_dirs == [False, True]


def test_noop_started_changes_do_not_write(
    tmp_path: pathlib.Path, break_state_saving: Callable[[pathlib.Path], pathlib.Path]
) -> None:
    store = StateStore(tmp_path / 'state.json')
    store.add_in_progress(1, 10, 100)
    break_state_saving(tmp_path)  # any save would now raise
    store.mark_started(1, 99)  # unknown message
    store.mark_started(2, 10)  # unknown user
    store.clear_started(1, 10)  # already cleared
    assert [pending_job.started for pending_job in store.pending()] == [False]


def test_directory_fsync_failure_is_not_fatal(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('no directory fsync')
        real_fsync(fd)

    monkeypatch.setattr(os, 'fsync', fsync)
    store = StateStore(tmp_path / 'state.json')
    with caplog.at_level(logging.WARNING):
        store.add_in_progress(1, 10, 100)
    assert 'fsync directory' in caplog.text
    assert [pending_job.message_id for pending_job in store.pending()] == [10]
    assert [pending_job.message_id for pending_job in StateStore(tmp_path / 'state.json').pending()] == [10]
