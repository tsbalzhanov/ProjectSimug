"""Wire configuration, state, the job manager and Telegram together."""

import asyncio
import contextlib
import functools
import logging
import shutil
import signal
from collections.abc import Awaitable, Callable
from typing import assert_never

import telethon
import telethon.events

from simug.allowlist import Allowlist
from simug.classify import Action, classify
from simug.config import Settings
from simug.jobs import FileRequest, JobManager
from simug.pipeline import run_pipeline
from simug.progress import HELP, UNSUPPORTED
from simug.state import StateStore
from simug.telegram import TelethonAdapter, incoming_from_message


_logger = logging.getLogger(__name__)


async def run_bot(settings: Settings) -> None:
    _prepare_dirs(settings)

    client = _make_client(settings)
    allowlist = Allowlist(settings.paths.data_dir / 'allowlist.txt')
    state = StateStore(settings.paths.data_dir / 'state.json')
    telegram = TelethonAdapter(client)
    job_manager = JobManager(
        state=state,
        telegram=telegram,
        pipeline=functools.partial(run_pipeline, telegram=telegram, settings=settings),
        time_limit_seconds=settings.limits.job_time_limit_seconds,
    )
    ready = asyncio.Event()

    handler = MessageHandler(allowlist=allowlist, accept=job_manager.accept)

    async def on_message(event: telethon.events.NewMessage.Event) -> None:
        await ready.wait()
        await handler(event)

    # Registered before start() so catch-up updates are not missed; they wait for `ready`.
    client.add_event_handler(on_message, telethon.events.NewMessage(incoming=True))

    await client.start(bot_token=settings.telegram.bot_token)
    _logger.info('connected to Telegram')

    await job_manager.resume()
    ready.set()

    queue_task = asyncio.create_task(job_manager.run())
    shutdown_tasks: list[asyncio.Task[None]] = []

    def request_shutdown(stop_signal: signal.Signals) -> None:
        if shutdown_tasks:
            return
        _logger.info('received %s; shutting down', stop_signal.name)
        shutdown_tasks.append(asyncio.create_task(_shutdown(client, queue_task)))

    loop = asyncio.get_running_loop()
    for stop_signal in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(stop_signal, request_shutdown, stop_signal)

    try:
        await client.run_until_disconnected()
    finally:
        if shutdown_tasks:
            await shutdown_tasks[0]  # stops the queue, then disconnects
        else:
            await _stop_queue(queue_task)
        _logger.info('stopped')


def _prepare_dirs(settings: Settings) -> None:
    settings.paths.data_dir.mkdir(parents=True, exist_ok=True)
    settings.paths.work_dir.mkdir(parents=True, exist_ok=True)
    for stale in settings.paths.work_dir.glob('job-*'):
        _logger.info('removing stale work dir %s', stale)
        shutil.rmtree(stale, ignore_errors=True)


def _make_client(settings: Settings) -> telethon.TelegramClient:
    # sequential_updates: handle one incoming message at a time, in arrival order, so the
    # queue order matches the order files were sent and a duplicate update can't race
    # past the is_known check. The handler only awaits a reply and an optional edit.
    client = telethon.TelegramClient(
        str(settings.paths.data_dir / 'simug'),
        settings.telegram.api_id,
        settings.telegram.api_hash,
        catch_up=True,
        sequential_updates=True,
    )
    # Telethon parses Markdown by default, which would mangle file names such as
    # `__init__.webm` in status messages; no message here uses formatting on purpose.
    client.parse_mode = None
    return client


class MessageHandler:
    """Decides what to do with one incoming message and hands files to the job manager."""

    def __init__(self, *, allowlist: Allowlist, accept: Callable[[FileRequest], Awaitable[None]]) -> None:
        self._allowlist = allowlist
        self._accept = accept

    async def __call__(self, event: telethon.events.NewMessage.Event) -> None:
        sender_id = event.sender_id
        if sender_id is None or not self._allowlist.is_allowed(sender_id):
            _logger.debug('ignored message from %s', sender_id)
            return
        message = event.message
        match action := classify(incoming_from_message(message)):
            case Action.IGNORE:
                pass
            case Action.HELP:
                await event.reply(HELP)
            case Action.UNSUPPORTED:
                await event.reply(UNSUPPORTED)
            case Action.CONVERT:
                await self._accept(
                    FileRequest(
                        user_id=sender_id,
                        chat_id=event.chat_id,
                        message_id=message.id,
                        file_name=message.file.name,
                        file_size=message.file.size or 0,
                    )
                )
            case _:
                assert_never(action)


async def _shutdown(client: telethon.TelegramClient, queue_task: asyncio.Task[None]) -> None:
    # Stop the queue while still connected: a disconnect first would fail the running job
    # with a connection error and mark it done, instead of leaving it pending to resume.
    # A file accepted between the two is already recorded in state, so it resumes on the next
    # start; a queued-position edit scheduled for it just fails once the client is gone.
    await _stop_queue(queue_task)
    await client.disconnect()


async def _stop_queue(queue_task: asyncio.Task[None]) -> None:
    queue_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await queue_task
