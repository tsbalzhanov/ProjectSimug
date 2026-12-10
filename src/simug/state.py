"""Persistent job state (state.json) used for restart handling."""

import contextlib
import copy
import dataclasses
import logging
import os
import pathlib
from collections.abc import Generator
from typing import ClassVar

import pydantic


_logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True, slots=True)
class PendingJob:
    sequence: int
    user_id: int
    message_id: int
    status_message_id: int
    # Set while the pipeline works on the job; still set after a restart means the
    # process died mid-job (crash, OOM kill), so the job must not be retried forever.
    started: bool = False


class _InProgressEntry(pydantic.BaseModel):
    seq: int
    message_id: int
    status_message_id: int
    started: bool = False  # absent in state files written before the flag existed


class _UserState(pydantic.BaseModel):
    in_progress: list[_InProgressEntry]
    done: list[int]


class _StateFile(pydantic.BaseModel):
    """The state.json document. User IDs are int keys here, strings in the JSON."""

    next_seq: int
    users: dict[int, _UserState]


class StateStore:
    """Tracks in-progress and recently finished messages per user."""

    DONE_CAP: ClassVar[int] = 200

    def __init__(self, path: pathlib.Path) -> None:
        self._path = path
        self._state = _StateFile(next_seq=0, users={})
        self._load()

    def is_known(self, user_id: int, message_id: int) -> bool:
        if (user := self._state.users.get(user_id)) is None:
            return False
        return message_id in user.done or any(entry.message_id == message_id for entry in user.in_progress)

    def add_in_progress(self, user_id: int, message_id: int, status_message_id: int) -> PendingJob:
        with self._transaction():
            entry = _InProgressEntry(
                seq=self._state.next_seq, message_id=message_id, status_message_id=status_message_id
            )
            self._state.next_seq += 1
            self._user(user_id).in_progress.append(entry)
        return PendingJob(entry.seq, user_id, message_id, status_message_id)

    def mark_started(self, user_id: int, message_id: int) -> None:
        self._set_started(user_id, message_id, True)

    def clear_started(self, user_id: int, message_id: int) -> None:
        self._set_started(user_id, message_id, False)

    def mark_done(self, user_id: int, message_id: int) -> None:
        with self._transaction():
            user = self._user(user_id)
            user.in_progress = [entry for entry in user.in_progress if entry.message_id != message_id]
            if message_id not in user.done:
                user.done.append(message_id)
            del user.done[: -self.DONE_CAP]

    def pending(self) -> list[PendingJob]:
        jobs = [
            PendingJob(entry.seq, user_id, entry.message_id, entry.status_message_id, entry.started)
            for user_id, user in self._state.users.items()
            for entry in user.in_progress
        ]
        return sorted(jobs, key=lambda job: job.sequence)

    def _load(self) -> None:
        try:
            content = self._path.read_bytes()
        except FileNotFoundError:
            return
        try:
            self._state = _StateFile.model_validate_json(content)
        except pydantic.ValidationError:
            corrupt = self._path.with_name(self._path.name + '.corrupt')
            _logger.warning('state file corrupt; moving to %s and starting empty', corrupt)
            self._path.replace(corrupt)

    @contextlib.contextmanager
    def _transaction(self) -> Generator[None]:
        """Save the state on success; on any failure put the previous state back, so memory matches the disk."""
        before = copy.deepcopy(self._state)
        try:
            yield
            self._save()
        except BaseException:
            self._state = before
            raise

    def _save(self) -> None:
        temp_path = self._path.with_name(self._path.name + '.tmp')
        with temp_path.open('w') as file:
            file.write(self._state.model_dump_json())
            file.flush()
            os.fsync(file.fileno())
        temp_path.replace(self._path)
        # Without this a power loss can undo the rename even though the data was fsynced.
        # The rename already happened, so a failure here must not roll memory back below the disk.
        try:
            fd = os.open(self._path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            _logger.warning(
                'could not fsync directory %s; state may not survive a power loss', self._path.parent, exc_info=True
            )

    def _user(self, user_id: int) -> _UserState:
        return self._state.users.setdefault(user_id, _UserState(in_progress=[], done=[]))

    def _set_started(self, user_id: int, message_id: int, started: bool) -> None:
        user = self._state.users.get(user_id)
        entries_to_change = (
            []
            if user is None
            else [entry for entry in user.in_progress if entry.message_id == message_id and entry.started != started]
        )
        if not entries_to_change:
            return  # nothing to write, so a failing disk must not raise here
        with self._transaction():
            for entry in entries_to_change:
                entry.started = started
