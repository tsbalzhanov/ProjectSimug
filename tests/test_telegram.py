import asyncio
import datetime
import logging
import pathlib
import types
from collections.abc import Callable

import pytest
import telethon
import telethon.errors
import telethon.tl.custom
import telethon.tl.types

import simug.telegram
from simug.jobs import FileRequest, Job, RemoteFile
from simug.media.errors import ConversionError
from simug.media.probe import MediaKind, VideoInfo, detect_kind
from simug.progress import GONE_REASON
from simug.telegram import TelethonAdapter, incoming_from_message


def _message(
    *, attributes: list[telethon.tl.types.TypeDocumentAttribute] | None, text: str = ''
) -> telethon.tl.custom.Message:
    """A real Telethon message; attributes=None means no document at all."""
    media = None
    if attributes is not None:
        document = telethon.tl.types.Document(
            id=1,
            access_hash=2,
            file_reference=b'',
            date=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
            mime_type='image/webp',
            size=10,
            dc_id=1,
            attributes=attributes,
        )
        media = telethon.tl.types.MessageMediaDocument(document=document)
    return telethon.tl.custom.Message(
        id=5, peer_id=telethon.tl.types.PeerUser(user_id=7), message=text, media=media, out=False
    )


def _sticker(stickerset: telethon.tl.types.TypeInputStickerSet) -> telethon.tl.types.DocumentAttributeSticker:
    return telethon.tl.types.DocumentAttributeSticker(alt='', stickerset=stickerset)


def test_sticker_without_set_is_converted() -> None:
    message = _message(attributes=[_sticker(telethon.tl.types.InputStickerSetEmpty())])
    incoming = incoming_from_message(message)
    assert incoming.has_media and incoming.mime_type == 'image/webp'
    assert not incoming.is_set_sticker


def test_sticker_from_a_set_is_ignored() -> None:
    message = _message(attributes=[_sticker(telethon.tl.types.InputStickerSetID(id=1, access_hash=2))])
    assert incoming_from_message(message).is_set_sticker


def test_document_without_sticker_attribute_is_not_a_set_sticker() -> None:
    message = _message(attributes=[telethon.tl.types.DocumentAttributeFilename(file_name='a.webp')])
    incoming = incoming_from_message(message)
    assert incoming.has_media and incoming.file_name == 'a.webp'
    assert not incoming.is_set_sticker


def test_message_without_document() -> None:
    incoming = incoming_from_message(_message(attributes=None, text='hello'))
    assert not incoming.has_media and not incoming.is_set_sticker
    assert incoming.text == 'hello'
    assert incoming.mime_type is None and incoming.file_name is None


class LookupClient:
    """Records send_message calls and answers get_messages with a canned result."""

    def __init__(self, *, message: object = None, raises: BaseException | None = None) -> None:
        self._message = message
        self._raises = raises
        self.sent: list[tuple[int, str, int]] = []

    async def send_message(self, chat: int, text: str, *, reply_to: int) -> types.SimpleNamespace:
        self.sent.append((chat, text, reply_to))
        return types.SimpleNamespace(id=901)

    async def get_messages(self, chat: int, *, ids: int) -> object:
        if self._raises is not None:
            raise self._raises
        return self._message


def _request() -> FileRequest:
    return FileRequest(user_id=7, chat_id=1, message_id=10, file_name='a.webm', file_size=5)


async def test_send_status_replies_to_the_request_and_returns_the_id() -> None:
    client = LookupClient()
    message_id = await TelethonAdapter(client).send_status(_request(), 'hi')
    assert client.sent == [(1, 'hi', 10)]
    assert message_id == 901


class EditClient:
    def __init__(self, *, raises: BaseException | None = None, hang: bool = False) -> None:
        self._raises = raises
        self._hang = hang
        self.calls: list[tuple[int, int, str]] = []

    async def edit_message(self, chat: int, message_id: int, text: str) -> None:
        self.calls.append((chat, message_id, text))
        if self._hang:
            await asyncio.Event().wait()
        if self._raises is not None:
            raise self._raises


@pytest.mark.parametrize(
    'error',
    [
        telethon.errors.MessageNotModifiedError(request=None),
        telethon.errors.FloodWaitError(request=None, capture=5),
        telethon.errors.MessageIdInvalidError(request=None),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_edit_status_swallows_expected_errors(error: BaseException, caplog: pytest.LogCaptureFixture) -> None:
    client = EditClient(raises=error)
    with caplog.at_level(logging.WARNING):
        await TelethonAdapter(client).edit_status(_job(), 'text')
    assert client.calls == [(1, 110, 'text')]
    assert ('flood wait' in caplog.text) == isinstance(error, telethon.errors.FloodWaitError)


async def test_edit_status_gives_up_on_a_hung_edit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(simug.telegram, '_STATUS_TIMEOUT_SECONDS', 0.01)
    client = EditClient(hang=True)
    with caplog.at_level(logging.WARNING):
        await TelethonAdapter(client).edit_status(_job(), 'text')
    assert 'timed out' in caplog.text


async def test_edit_status_lets_other_errors_propagate() -> None:
    telegram = TelethonAdapter(EditClient(raises=RuntimeError('boom')))
    with pytest.raises(RuntimeError, match='boom'):
        await telegram.edit_status(_job(), 'text')


class DeleteClient:
    def __init__(self, *, hang: bool = False) -> None:
        self._hang = hang
        self.calls: list[tuple[int, list[int]]] = []

    async def delete_messages(self, chat: int, message_ids: list[int]) -> None:
        self.calls.append((chat, message_ids))
        if self._hang:
            await asyncio.Event().wait()


async def test_delete_status_deletes_the_status_message() -> None:
    client = DeleteClient()
    await TelethonAdapter(client).delete_status(_job())
    assert client.calls == [(1, [110])]


async def test_delete_status_gives_up_on_a_hung_delete(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(simug.telegram, '_STATUS_TIMEOUT_SECONDS', 0.01)
    with caplog.at_level(logging.WARNING):
        await TelethonAdapter(DeleteClient(hang=True)).delete_status(_job())
    assert 'timed out' in caplog.text


async def test_find_file_reports_name_and_size() -> None:
    message = types.SimpleNamespace(file=types.SimpleNamespace(name='a.webm', size=5))
    assert await TelethonAdapter(LookupClient(message=message)).find_file(7, 10) == RemoteFile('a.webm', 5)


async def test_find_file_returns_none_when_message_is_gone() -> None:
    assert await TelethonAdapter(LookupClient(message=None)).find_file(7, 10) is None


async def test_find_file_without_media() -> None:
    message = types.SimpleNamespace(file=None)
    assert await TelethonAdapter(LookupClient(message=message)).find_file(7, 10) == RemoteFile(None, None)


async def test_find_file_lets_fetch_errors_propagate() -> None:
    telegram = TelethonAdapter(LookupClient(raises=ConnectionError('down')))
    with pytest.raises(ConnectionError):
        await telegram.find_file(7, 10)


class StubClient:
    """download_media resolves the target path exactly like Telethon does for documents."""

    def __init__(self, payload: bytes, extension: str, *, result: object = ..., message_gone: bool = False) -> None:
        self._payload = payload
        self._extension = extension
        self._result = result
        self._message_gone = message_gone

    async def get_messages(self, chat: int, *, ids: int) -> types.SimpleNamespace | None:
        return None if self._message_gone else types.SimpleNamespace(id=ids)

    async def download_media(
        self, message: object, file: str, progress_callback: Callable[[int, int], None] | None = None
    ) -> object:
        if self._result is not ...:
            return self._result
        path = telethon.TelegramClient._get_proper_filename(file, 'document', self._extension)
        await asyncio.to_thread(pathlib.Path(path).write_bytes, self._payload)
        if progress_callback is not None:
            progress_callback(len(self._payload), len(self._payload))
        return path


def _job() -> Job:
    return Job(user_id=1, chat_id=1, message_id=10, status_message_id=110, file_name='x', file_size=0)


async def test_download_returns_the_path_telethon_actually_wrote(
    static_webp: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    telegram = TelethonAdapter(StubClient(static_webp.read_bytes(), '.webp'))
    requested = tmp_path / 'input'
    written = await telegram.download(_job(), requested, lambda done, total: None)
    assert written == tmp_path / 'input.webp'  # Telethon appended the MIME extension
    assert written.exists() and not requested.exists()
    assert await detect_kind(written) is MediaKind.STATIC_WEBP


@pytest.mark.parametrize(
    'client',
    [StubClient(b'', '.webp', result=None), StubClient(b'', '.webp', message_gone=True)],
    ids=['nothing written', 'message gone'],
)
async def test_download_raises_when_the_file_is_unavailable(client: StubClient, tmp_path: pathlib.Path) -> None:
    with pytest.raises(ConversionError, match=f'^{GONE_REASON}$'):
        await TelethonAdapter(client).download(_job(), tmp_path / 'input', lambda done, total: None)
    assert list(tmp_path.iterdir()) == []


class SendingClient:
    """Records every send_file call's arguments."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, str, dict[str, object]]] = []

    async def send_file(self, chat: int, file: str, **kwargs: object) -> None:
        self.calls.append((chat, file, kwargs))


async def test_send_animation_marks_document_animated(tmp_path: pathlib.Path) -> None:
    client = SendingClient()
    thumbnail = tmp_path / 'thumb.jpg'
    await TelethonAdapter(client).send_animation(
        _job(),
        tmp_path / 'x.mp4',
        info=VideoInfo(1.6, 64, 48),
        thumbnail=thumbnail,
        on_progress=lambda done, total: None,
    )
    [(chat, file, kwargs)] = client.calls
    assert (chat, file, kwargs['reply_to'], kwargs['thumb']) == (1, str(tmp_path / 'x.mp4'), 10, str(thumbnail))
    attributes = kwargs['attributes']
    assert isinstance(attributes, list)
    assert any(isinstance(attribute, telethon.tl.types.DocumentAttributeAnimated) for attribute in attributes)
    [video] = [attribute for attribute in attributes if isinstance(attribute, telethon.tl.types.DocumentAttributeVideo)]
    assert (video.w, video.h, video.duration, video.nosound) == (64, 48, 2, True)
    assert not kwargs.get('nosound_video')


async def test_send_photo_sends_a_photo_not_a_document(tmp_path: pathlib.Path) -> None:
    client = SendingClient()
    await TelethonAdapter(client).send_photo(_job(), tmp_path / 'x.jpg')
    assert client.calls == [(1, str(tmp_path / 'x.jpg'), {'reply_to': 10, 'force_document': False})]


@pytest.mark.parametrize('caption', ['Part 1/2', None])
async def test_send_video_streams_inline(tmp_path: pathlib.Path, caption: str | None) -> None:
    client = SendingClient()
    thumbnail = tmp_path / 'thumb.jpg'
    await TelethonAdapter(client).send_video(
        _job(),
        tmp_path / 'x.mp4',
        info=VideoInfo(None, 320, 240),
        thumbnail=thumbnail,
        caption=caption,
        on_progress=lambda done, total: None,
    )
    [(chat, file, kwargs)] = client.calls
    assert (chat, file, kwargs['reply_to'], kwargs['thumb']) == (1, str(tmp_path / 'x.mp4'), 10, str(thumbnail))
    assert kwargs['caption'] == caption and kwargs['supports_streaming'] is True
    attributes = kwargs['attributes']
    assert isinstance(attributes, list)
    [video] = attributes
    assert isinstance(video, telethon.tl.types.DocumentAttributeVideo)
    # An unknown duration is sent as 0, which Telegram accepts.
    assert (video.w, video.h, video.duration, video.supports_streaming) == (320, 240, 0, True)


async def test_send_video_without_thumbnail(tmp_path: pathlib.Path) -> None:
    client = SendingClient()
    await TelethonAdapter(client).send_video(
        _job(),
        tmp_path / 'x.mp4',
        info=VideoInfo(2.0, 2, 2),
        thumbnail=None,
        caption=None,
        on_progress=lambda done, total: None,
    )
    [(_, _, kwargs)] = client.calls
    assert kwargs['thumb'] is None
