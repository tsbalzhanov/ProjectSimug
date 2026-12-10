"""Telethon adapter: message inspection, the job manager's JobMessages and the pipeline's FileTransfer."""

import asyncio
import logging
import pathlib

import telethon
import telethon.errors
import telethon.tl.custom
import telethon.tl.types

from simug.classify import Incoming
from simug.jobs import FileRequest, Job, RemoteFile
from simug.media.errors import ConversionError
from simug.media.probe import VideoInfo
from simug.pipeline import ProgressCallback
from simug.progress import GONE_REASON


_logger = logging.getLogger(__name__)

_STATUS_TIMEOUT_SECONDS = 30


def incoming_from_message(message: telethon.tl.custom.Message) -> Incoming:
    file = message.file
    return Incoming(
        is_private=bool(message.is_private),
        text=message.message,
        has_media=file is not None,
        mime_type=file.mime_type if file is not None else None,
        file_name=file.name if file is not None else None,
        is_set_sticker=_is_set_sticker(message),
    )


def _is_set_sticker(message: telethon.tl.custom.Message) -> bool:
    if (document := message.document) is None:
        return False
    return any(
        isinstance(attribute, telethon.tl.types.DocumentAttributeSticker)
        and not isinstance(attribute.stickerset, telethon.tl.types.InputStickerSetEmpty)
        for attribute in document.attributes
    )


class TelethonAdapter:
    """Implements simug.jobs.JobMessages and simug.pipeline.FileTransfer on top of a Telethon client."""

    def __init__(self, client: telethon.TelegramClient) -> None:
        self._client = client

    async def send_status(self, request: FileRequest, text: str) -> int:
        """Reply to the user's message with a status message and return its ID for later edits."""
        message: telethon.tl.custom.Message = await self._client.send_message(
            request.chat_id, text, reply_to=request.message_id
        )
        return int(message.id)

    async def edit_status(self, job: Job, text: str) -> None:
        try:
            async with asyncio.timeout(_STATUS_TIMEOUT_SECONDS):
                await self._client.edit_message(job.chat_id, job.status_message_id, text)
        except TimeoutError:
            _logger.warning('status edit for message %s timed out', job.message_id)
        except telethon.errors.MessageNotModifiedError:
            pass
        except telethon.errors.FloodWaitError as error:
            _logger.warning(
                'status edit for message %s hit a flood wait of %ss; dropped', job.message_id, error.seconds
            )
        except telethon.errors.MessageIdInvalidError:
            _logger.debug('status message for message %s is gone', job.message_id)

    async def delete_status(self, job: Job) -> None:
        try:
            async with asyncio.timeout(_STATUS_TIMEOUT_SECONDS):
                await self._client.delete_messages(job.chat_id, [job.status_message_id])
        except TimeoutError:
            _logger.warning('status delete for message %s timed out', job.message_id)

    async def find_file(self, user_id: int, message_id: int) -> RemoteFile | None:
        """What Telegram still has for the message; None if it is gone. Errors propagate to the caller."""
        message = await self._client.get_messages(user_id, ids=message_id)
        if message is None:
            return None
        if (file := message.file) is None:
            return RemoteFile(None, None)
        return RemoteFile(file.name, file.size)

    async def download(self, job: Job, destination: pathlib.Path, on_progress: ProgressCallback) -> pathlib.Path:
        message = await self._client.get_messages(job.chat_id, ids=job.message_id)
        if message is None:
            raise ConversionError(GONE_REASON)
        # Telethon may change the name (it appends an extension from the MIME type when
        # `destination` has none), so the path it returns is the one to read.
        written = await self._client.download_media(message, file=str(destination), progress_callback=on_progress)
        if written is None:
            raise ConversionError(GONE_REASON)
        return pathlib.Path(written)

    async def send_photo(self, job: Job, path: pathlib.Path) -> None:
        await self._client.send_file(job.chat_id, str(path), reply_to=job.message_id, force_document=False)

    async def send_animation(
        self,
        job: Job,
        path: pathlib.Path,
        *,
        info: VideoInfo,
        thumbnail: pathlib.Path | None,
        on_progress: ProgressCallback,
    ) -> None:
        # DocumentAttributeAnimated makes Telegram show a looping animation; nosound_video=True would make it a video.
        attributes = [
            telethon.tl.types.DocumentAttributeAnimated(),
            telethon.tl.types.DocumentAttributeVideo(
                duration=round(info.duration_seconds or 0), w=info.width, h=info.height, nosound=True
            ),
        ]
        await self._client.send_file(
            job.chat_id,
            str(path),
            reply_to=job.message_id,
            attributes=attributes,
            thumb=str(thumbnail) if thumbnail is not None else None,
            progress_callback=on_progress,
        )

    async def send_video(
        self,
        job: Job,
        path: pathlib.Path,
        *,
        info: VideoInfo,
        thumbnail: pathlib.Path | None,
        caption: str | None,
        on_progress: ProgressCallback,
    ) -> None:
        attributes = [
            telethon.tl.types.DocumentAttributeVideo(
                duration=round(info.duration_seconds or 0), w=info.width, h=info.height, supports_streaming=True
            )
        ]
        await self._client.send_file(
            job.chat_id,
            str(path),
            reply_to=job.message_id,
            supports_streaming=True,
            attributes=attributes,
            thumb=str(thumbnail) if thumbnail is not None else None,
            caption=caption,
            progress_callback=on_progress,
        )
