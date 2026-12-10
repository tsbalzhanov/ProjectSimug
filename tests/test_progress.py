import asyncio
from collections.abc import Awaitable, Callable

import pytest

# fmt: off
from simug.progress import (
    GB, KB, MB, StatusUpdater, convert_text, download_text, error_text, format_bytes,
    format_clock, ordinal, queued_text, render_bar, split_text, upload_text
)


# fmt: on


def test_queued() -> None:
    assert queued_text(2) == '⏳ Queued (2nd in line)'
    assert queued_text(3, resumed=True) == '🔁 Resumed after restart\n⏳ Queued (3rd in line)'


def test_download() -> None:
    assert download_text('video.webm', 580 * MB, 1200 * MB) == (
        '⬇️ Downloading video.webm\n' + render_bar(580 / 1200) + ' 48% · 580 MB / 1.2 GB'
    )


def test_convert_known_duration() -> None:
    assert convert_text('video.webm', out_time_seconds=250, duration_seconds=480, elapsed_seconds=130) == (
        '🎞 Converting video.webm\n' + render_bar(250 / 480) + ' 52% · 4:10 / 8:00 · ~2 min left'
    )


def test_convert_unknown_duration() -> None:
    assert convert_text('video.webm', out_time_seconds=192, duration_seconds=None, elapsed_seconds=95) == (
        '🎞 Converting video.webm\n⏱ 1:35 elapsed · 3:12 of video processed'
    )


def test_convert_no_progress_omits_eta() -> None:
    text = convert_text('v', out_time_seconds=0, duration_seconds=100, elapsed_seconds=3)
    assert 'left' not in text


def test_eta_under_a_minute() -> None:
    assert convert_text('v', out_time_seconds=95, duration_seconds=100, elapsed_seconds=95).endswith('· <1 min left')


def test_split() -> None:
    assert split_text('video.webm', 3) == '✂️ Splitting video.webm into 3 parts…'


def test_upload_part() -> None:
    text = upload_text('video.mp4', 455 * MB, 640 * MB, part_number=2, part_count=3)
    assert text.startswith('⬆️ Uploading part 2/3\n')
    assert text.endswith('71% · 455 MB / 640 MB')


def test_upload_plain() -> None:
    assert upload_text('a.mp4', 0, 10).startswith('⬆️ Uploading a.mp4\n')


def test_error() -> None:
    assert error_text('bad file') == '❌ Conversion failed: bad file'


def test_ordinals() -> None:
    assert [ordinal(number) for number in (1, 2, 3, 4, 11, 12, 13, 21, 22)] == [
        '1st', '2nd', '3rd', '4th', '11th', '12th', '13th', '21st', '22nd',
    ]  # fmt: skip


def test_bar() -> None:
    assert render_bar(0.5) == '▓' * 7 + '░' * 7
    assert render_bar(2) == '▓' * 14
    assert render_bar(-1) == '░' * 14


def test_format_bytes() -> None:
    assert format_bytes(512 * KB) == '512 KB'
    assert format_bytes(1023 * KB) == '1023 KB'
    assert format_bytes(MB) == '1 MB'
    assert format_bytes(580 * MB) == '580 MB'
    assert format_bytes(GB) == '1.0 GB'
    assert format_bytes(1229 * MB) == '1.2 GB'
    assert format_bytes(1_000_000_000) == '954 MB'  # a decimal GB is under a binary one


def test_format_clock() -> None:
    assert [format_clock(seconds) for seconds in (7, 250, 3723)] == ['0:07', '4:10', '1:02:03']


async def test_updater_never_resends_the_text_last_sent() -> None:
    sent: list[str] = []

    async def edit(text: str) -> None:
        sent.append(text)

    async with StatusUpdater(edit, interval_seconds=0.05) as updater:
        await updater.set_now('a')
        updater.set('b')
        updater.set('c')
        await asyncio.sleep(0.12)
        updater.set('c')
        await asyncio.sleep(0.12)
        await updater.set_now('c')
    assert sent == ['a', 'c']


async def test_updater_swallows_edit_errors(caplog: pytest.LogCaptureFixture) -> None:
    async def edit(text: str) -> None:
        raise RuntimeError('flood')

    async with StatusUpdater(edit, interval_seconds=0.05) as updater:
        updater.set('x')
        await asyncio.sleep(0.12)
        await updater.set_now('y')
    assert 'flood' in caplog.text


async def test_set_now_is_ordered_after_in_flight_flush() -> None:
    sent: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def edit(text: str) -> None:
        if not sent:
            started.set()
            await release.wait()
        sent.append(text)

    async with StatusUpdater(edit, interval_seconds=0.01) as updater:
        updater.set('progress')
        await started.wait()
        final = asyncio.create_task(updater.set_now('final'))
        updater.set('stale')  # must not be flushed after final
        await asyncio.sleep(0.03)
        assert not final.done()
        release.set()
        await final
        updater.set('final')
        await asyncio.sleep(0.05)
        await updater.set_now('final')
    assert sent == ['progress', 'final']


async def test_updater_skips_the_text_the_message_already_shows() -> None:
    sent: list[str] = []

    async def edit(text: str) -> None:
        sent.append(text)

    async with StatusUpdater(edit, initial='shown') as updater:
        await updater.set_now('shown')
        await updater.set_now('other')

    assert sent == ['other']


def _record(sent: list[str]) -> Callable[[str], Awaitable[None]]:
    async def edit(text: str) -> None:
        sent.append(text)

    return edit


def _has_task(updater: StatusUpdater) -> bool:
    # A function call, so mypy doesn't carry an earlier `is None` narrowing across `set()`.
    return updater._task is not None


async def test_idle_updater_has_no_task() -> None:
    updater = StatusUpdater(_record([]), interval_seconds=0.05)
    assert not _has_task(updater)
    updater.set('a')
    assert _has_task(updater)
    await asyncio.sleep(0.02)
    assert not _has_task(updater)  # sent and ended
    await updater.close()


async def test_first_set_after_quiet_period_is_sent_immediately() -> None:
    sent: list[str] = []
    updater = StatusUpdater(_record(sent), interval_seconds=10)
    updater.set('a')
    await asyncio.sleep(0.01)
    assert sent == ['a']
    await updater.close()


async def test_sets_within_interval_are_throttled_latest_wins() -> None:
    sent: list[str] = []
    updater = StatusUpdater(_record(sent), interval_seconds=0.4)
    updater.set('a')
    await asyncio.sleep(0.05)
    updater.set('b')
    updater.set('c')
    await asyncio.sleep(0.1)
    assert sent == ['a']
    await asyncio.sleep(0.4)
    assert sent == ['a', 'c']
    await updater.close()


async def test_set_after_set_now_waits_a_full_interval_from_the_set_now() -> None:
    sent: list[str] = []
    updater = StatusUpdater(_record(sent), interval_seconds=0.4)
    updater.set('a')
    await asyncio.sleep(0.2)
    updater.set('b')  # scheduled for 0.4 s after 'a'
    await asyncio.sleep(0.01)  # let the flush task start sleeping toward that deadline
    await updater.set_now('phase')  # clears 'b' and restarts the interval
    updater.set('c')
    await asyncio.sleep(0.3)  # past b's old deadline, before phase + interval
    assert sent == ['a', 'phase']
    await asyncio.sleep(0.4)
    assert sent == ['a', 'phase', 'c']
    await updater.close()


async def test_set_during_send_is_sent_after_the_interval() -> None:
    # A set() arriving while a send is in flight must not be lost.
    sent: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def edit(text: str) -> None:
        if not sent:
            started.set()
            await release.wait()
        sent.append(text)

    updater = StatusUpdater(edit, interval_seconds=0.03)
    updater.set('a')
    await started.wait()
    updater.set('b')
    release.set()
    await asyncio.sleep(0.06)
    assert sent == ['a', 'b']
    await updater.close()


async def test_close_cancels_a_scheduled_send() -> None:
    sent: list[str] = []
    updater = StatusUpdater(_record(sent), interval_seconds=0.05)
    await updater.set_now('a')
    updater.set('b')
    await updater.close()
    await asyncio.sleep(0.08)
    assert sent == ['a'] and not _has_task(updater)


async def test_discard_pending_drops_text_not_yet_sent() -> None:
    sent: list[str] = []
    updater = StatusUpdater(_record(sent), interval_seconds=0.05)
    await updater.set_now('a')
    updater.set('b')
    updater.discard_pending()
    await asyncio.sleep(0.08)
    assert sent == ['a']
    await updater.close()
