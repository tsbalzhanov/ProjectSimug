import asyncio
import logging
import pathlib
import types
from typing import Any

import pytest

from simug.allowlist import Allowlist
from simug.app import MessageHandler, _make_client, _prepare_dirs, _shutdown
from simug.config import Settings
from simug.jobs import FileRequest
from simug.progress import HELP, UNSUPPORTED


def test_prepare_dirs_creates_dirs_and_removes_stale_job_dirs(settings: Settings) -> None:
    work_dir = settings.paths.work_dir
    stale = work_dir / 'job-7-5'
    (stale / 'in').mkdir(parents=True)
    (stale / 'in' / 'input.webm').write_bytes(b'left over by a crash')
    other = work_dir / 'keep-me'
    other.mkdir()

    _prepare_dirs(settings)

    assert settings.paths.data_dir.is_dir()
    assert sorted(path.name for path in work_dir.iterdir()) == ['keep-me']


def test_client_handles_updates_sequentially_with_catch_up(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[RecordingClient] = []

    class RecordingClient:
        def __init__(self, *args: object, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.parse_mode: object = 'default'
            created.append(self)

    monkeypatch.setattr('simug.app.telethon.TelegramClient', RecordingClient)

    _make_client(settings)

    (client,) = created
    assert client.kwargs['catch_up'] is True
    assert client.kwargs['sequential_updates'] is True
    assert client.parse_mode is None


ALLOWED = 7
SECRET = 'secret-message-text'


class Harness:
    def __init__(self, tmp_path: pathlib.Path) -> None:
        allowlist_path = tmp_path / 'allowlist.txt'
        allowlist_path.write_text(f'{ALLOWED}\n')
        self.accepted: list[FileRequest] = []
        allowlist = Allowlist(allowlist_path)
        allowlist.is_allowed(ALLOWED)  # load now, so its INFO log doesn't land in a test's captured logs
        self.handler = MessageHandler(allowlist=allowlist, accept=self.accept)

    async def accept(self, request: FileRequest) -> None:
        self.accepted.append(request)


@pytest.fixture
def harness(tmp_path: pathlib.Path) -> Harness:
    return Harness(tmp_path)


class FakeEvent(types.SimpleNamespace):
    replies: list[str]


def _event(
    *,
    sender_id: int | None = ALLOWED,
    text: str = '',
    file: tuple[str, int | None, str] | None = None,
    is_private: bool = True,
    message_id: int = 5,
) -> FakeEvent:
    replies: list[str] = []

    async def reply(text: str) -> types.SimpleNamespace:
        replies.append(text)
        return types.SimpleNamespace(id=900 + len(replies))

    fake_file = types.SimpleNamespace(name=file[0], size=file[1], mime_type=file[2]) if file is not None else None
    message = types.SimpleNamespace(id=message_id, is_private=is_private, message=text, file=fake_file, document=None)
    return FakeEvent(sender_id=sender_id, chat_id=sender_id, message=message, reply=reply, replies=replies)


WEBM = ('clip.webm', 1234, 'video/webm')


@pytest.mark.parametrize('sender_id', [99, None])
async def test_handler_ignores_senders_not_on_the_allowlist(
    harness: Harness, sender_id: int | None, caplog: pytest.LogCaptureFixture
) -> None:
    event = _event(sender_id=sender_id, text=SECRET, file=WEBM)

    with caplog.at_level(logging.DEBUG):
        await harness.handler(event)

    assert event.replies == []
    assert harness.accepted == []
    assert not any(record.levelno > logging.DEBUG for record in caplog.records)
    assert SECRET not in caplog.text


async def test_handler_replies_with_help(harness: Harness) -> None:
    event = _event(text='/help')

    await harness.handler(event)

    assert event.replies == [HELP]
    assert harness.accepted == []


async def test_handler_rejects_other_document_types(harness: Harness) -> None:
    event = _event(file=('doc.pdf', 10, 'application/pdf'))

    await harness.handler(event)

    assert event.replies == [UNSUPPORTED]
    assert harness.accepted == []


async def test_handler_ignores_group_messages(harness: Harness) -> None:
    event = _event(file=WEBM, is_private=False)

    await harness.handler(event)

    assert event.replies == []
    assert harness.accepted == []


async def test_handler_hands_a_webm_to_accept(harness: Harness) -> None:
    event = _event(file=WEBM, message_id=5)

    await harness.handler(event)

    assert harness.accepted == [
        FileRequest(user_id=ALLOWED, chat_id=ALLOWED, message_id=5, file_name='clip.webm', file_size=1234)
    ]
    assert event.replies == []  # the job manager sends the status message


async def test_handler_treats_an_unknown_size_as_zero(harness: Harness) -> None:
    event = _event(file=('clip.webm', None, 'video/webm'), message_id=5)

    await harness.handler(event)

    assert [request.file_size for request in harness.accepted] == [0]


class FakeClient:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def disconnect(self) -> None:
        self.events.append('disconnect')


async def test_shutdown_stops_queue_before_disconnecting() -> None:
    client = FakeClient()

    async def running_job() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            client.events.append('queue cancelled')
            raise

    queue_task = asyncio.create_task(running_job())
    await asyncio.sleep(0)

    await _shutdown(client, queue_task)

    assert client.events == ['queue cancelled', 'disconnect']
    assert queue_task.cancelled()
