import asyncio
import pathlib
import re
import shutil
from collections.abc import Callable
from typing import Any

import pytest

from simug import pipeline
from simug.config import LimitSettings, Settings
from simug.jobs import Job
from simug.media import video
from simug.media.errors import ConversionError
from simug.media.ffmpeg import FfmpegError
from simug.media.images import MAX_PHOTO_BYTES
from simug.media.probe import VideoInfo, probe_video
from simug.media.video import webm_to_mp4
from simug.pipeline import ProgressCallback, output_name, run_pipeline
from simug.progress import ANIMATION_TOO_LARGE_REASON, NO_SPACE_REASON, UNSUPPORTED_REASON, StatusUpdater


USER = 1


class FakeFileTransfer:
    """Records calls; `download` copies `source` (after `download_delay` seconds).

    Like Telethon, the download appends the source's extension to an extension-less `destination`
    and returns the path it actually wrote.
    """

    def __init__(self, source: pathlib.Path | None = None, *, download_delay: float = 0.0) -> None:
        self.source = source
        self.download_delay = download_delay
        self.download_started = asyncio.Event()
        self.downloads: list[pathlib.Path] = []
        self.sent: list[tuple[str, str, str | None]] = []
        self.sent_sizes: list[int] = []
        self.job_dir_at_send: list[list[str]] = []  # every file in the job directory, relative to it
        self.video_infos: list[VideoInfo] = []
        self.thumbnails: list[pathlib.Path | None] = []
        self.status_texts: list[str] = []
        self.send_video_error: Exception | None = None

    async def download(self, job: Job, destination: pathlib.Path, on_progress: ProgressCallback) -> pathlib.Path:
        self.download_started.set()
        self.downloads.append(destination)
        if self.download_delay:
            await asyncio.sleep(self.download_delay)
        assert self.source is not None
        written = destination if destination.suffix else destination.with_name(destination.name + self.source.suffix)
        await asyncio.to_thread(shutil.copyfile, self.source, written)
        size = (await asyncio.to_thread(written.stat)).st_size
        on_progress(size, size)
        return written

    def _record(self, kind: str, path: pathlib.Path, caption: str | None) -> None:
        self.sent.append((kind, path.name, caption))
        self.sent_sizes.append(path.stat().st_size)
        job_dir = path.parent.parent  # outputs are sent from <job dir>/out
        self.job_dir_at_send.append(
            sorted(file.relative_to(job_dir).as_posix() for file in job_dir.rglob('*') if file.is_file())
        )

    async def send_photo(self, job: Job, path: pathlib.Path) -> None:
        self._record('photo', path, None)

    async def send_animation(
        self,
        job: Job,
        path: pathlib.Path,
        *,
        info: VideoInfo,
        thumbnail: pathlib.Path | None,
        on_progress: ProgressCallback,
    ) -> None:
        self._record('animation', path, None)
        self.video_infos.append(info)
        self.thumbnails.append(thumbnail)
        if thumbnail is not None:
            assert thumbnail.exists()
        on_progress(1, 1)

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
        if self.send_video_error is not None:
            raise self.send_video_error
        self._record('video', path, caption)
        self.video_infos.append(info)
        self.thumbnails.append(thumbnail)
        if thumbnail is not None:
            assert thumbnail.exists()
        on_progress(1, 1)

    async def record_status(self, text: str) -> None:
        self.status_texts.append(text)


def make_job(message_id: int, *, file_name: str | None = 'x', file_size: int = 1000) -> Job:
    return Job(
        user_id=USER,
        chat_id=USER,
        message_id=message_id,
        status_message_id=message_id + 100,
        file_name=file_name,
        file_size=file_size,
    )


async def run_job(job: Job, telegram: FakeFileTransfer, settings: Settings) -> None:
    """Run the pipeline with a status updater that records every text it sends."""
    async with StatusUpdater(telegram.record_status, interval_seconds=0) as status:
        await run_pipeline(job, status, telegram=telegram, settings=settings)


async def test_webm_job_sends_video_and_cleans_up(webm: pathlib.Path, settings: Settings) -> None:
    telegram = FakeFileTransfer(source=webm)
    await run_job(make_job(10, file_name='my clip.webm'), telegram, settings)
    assert telegram.sent == [('video', 'my clip.mp4', None)]
    assert telegram.video_infos[0].width == 320 and telegram.video_infos[0].height == 240
    assert telegram.thumbnails[0] is not None
    assert list(settings.paths.work_dir.iterdir()) == []
    assert telegram.status_texts[0].startswith('⬇️ Downloading my clip.webm')
    assert any(text.startswith('🎞 Converting my clip.webm') for text in telegram.status_texts)
    assert any(text.startswith('⬆️ Uploading my clip.mp4\n') for text in telegram.status_texts)
    assert not any(text.startswith('✂️') for text in telegram.status_texts)


async def test_file_without_a_name_uses_the_fallback_name(webm: pathlib.Path, settings: Settings) -> None:
    telegram = FakeFileTransfer(source=webm)
    await run_job(make_job(10, file_name=None), telegram, settings)
    assert telegram.sent == [('video', 'file.mp4', None)]
    assert telegram.status_texts[0].startswith('⬇️ Downloading file\n')
    assert list(settings.paths.work_dir.iterdir()) == []


async def test_static_webp_sends_photo(static_webp: pathlib.Path, settings: Settings) -> None:
    telegram = FakeFileTransfer(source=static_webp)
    await run_job(make_job(10, file_name='x.webp'), telegram, settings)
    assert telegram.sent == [('photo', 'x.jpg', None)]
    assert '🎞 Converting x.webp…' in telegram.status_texts
    assert list(settings.paths.work_dir.iterdir()) == []


async def test_animated_webp_sends_mp4_animation(animated_webp: pathlib.Path, settings: Settings) -> None:
    telegram = FakeFileTransfer(source=animated_webp)
    await run_job(make_job(11, file_name='x.webp'), telegram, settings)
    assert telegram.sent == [('animation', 'x.mp4', None)]
    assert (telegram.video_infos[0].width, telegram.video_infos[0].height) == (32, 32)
    assert telegram.video_infos[0].duration_seconds == pytest.approx(0.3, abs=0.05)
    assert telegram.thumbnails[0] is not None
    assert list(settings.paths.work_dir.iterdir()) == []


async def test_animation_shows_conversion_progress(animated_webp: pathlib.Path, settings: Settings) -> None:
    telegram = FakeFileTransfer(source=animated_webp)
    await run_job(make_job(11, file_name='x.webp'), telegram, settings)
    converting = [text for text in telegram.status_texts if text.startswith('🎞 Converting x.webp\n')]
    # The duration comes from the frame timings, so progress is a percentage, and ffmpeg's reports move it past 0.
    percents = [int(match[1]) for text in converting if (match := re.search(r' (\d+)% ', text))]
    assert len(percents) == len(converting) and max(percents) > 0


async def test_animation_over_pixel_limit_fails_and_cleans_up(animated_webp: pathlib.Path, settings: Settings) -> None:
    limited = settings.model_copy(update={'limits': LimitSettings(max_gif_pixels=1000)})
    telegram = FakeFileTransfer(source=animated_webp)
    with pytest.raises(ConversionError, match=f'^{ANIMATION_TOO_LARGE_REASON}$'):
        await run_job(make_job(11, file_name='x.webp'), telegram, limited)
    assert telegram.sent == [] and list(settings.paths.work_dir.iterdir()) == []


async def test_oversized_mp4_sent_as_captioned_parts(
    settings: Settings, tmp_path: pathlib.Path, make_webm: Callable[..., pathlib.Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_webm(tmp_path / 'long.webm', seconds=12.0)
    reference = await webm_to_mp4(source, tmp_path / 'reference.mp4', info=await probe_video(source))
    max_part = int(reference.stat().st_size * 0.45)  # ceil(1 / 0.45) == 3 parts
    monkeypatch.setattr(pipeline, 'MAX_PART_BYTES', max_part)
    telegram = FakeFileTransfer(source=source)
    real_split = video.split_mp4
    status_when_splitting: list[str] = []

    async def spying_split(*args: Any, **kwargs: Any) -> list[pathlib.Path]:
        status_when_splitting.extend(telegram.status_texts)
        return await real_split(*args, **kwargs)

    monkeypatch.setattr(pipeline, 'split_mp4', spying_split)
    await run_job(make_job(10, file_name='long.webm'), telegram, settings)
    # The split is announced before the (possibly slow) split runs.
    assert status_when_splitting[-1] == '✂️ Splitting long.webm into 3 parts…'
    # The downloaded input is gone before uploading: disk holds only the MP4 and parts.
    assert telegram.job_dir_at_send and all(
        not any(name.startswith('in/') for name in listing) for listing in telegram.job_dir_at_send
    )
    assert [caption for _, _, caption in telegram.sent] == ['Part 1/3', 'Part 2/3', 'Part 3/3']
    assert [name for _, name, _ in telegram.sent] == [
        'long (part 1 of 3).mp4',
        'long (part 2 of 3).mp4',
        'long (part 3 of 3).mp4',
    ]
    assert all(kind == 'video' for kind, _, _ in telegram.sent)
    assert all(size <= max_part for size in telegram.sent_sizes)
    assert all(thumbnail is not None for thumbnail in telegram.thumbnails)
    for part_number in (1, 2):
        assert any(text.startswith(f'⬆️ Uploading part {part_number}/3\n') for text in telegram.status_texts)
    assert list(settings.paths.work_dir.iterdir()) == []


async def test_long_cyrillic_name_converts(static_webp: pathlib.Path, settings: Settings) -> None:
    telegram = FakeFileTransfer(source=static_webp)
    await run_job(make_job(10, file_name='ф' * 200 + '.webp'), telegram, settings)
    assert telegram.sent == [('photo', 'ф' * 100 + '.jpg', None)]


async def test_unsupported_content_raises(tmp_path: pathlib.Path, settings: Settings) -> None:
    junk = tmp_path / 'x.webm'
    junk.write_bytes(b'nope')
    telegram = FakeFileTransfer(source=junk)
    with pytest.raises(ConversionError, match=re.escape(UNSUPPORTED_REASON)):
        await run_job(make_job(10), telegram, settings)
    assert telegram.sent == []
    assert list(settings.paths.work_dir.iterdir()) == []


def _limit_free_space(monkeypatch: pytest.MonkeyPatch, free: int) -> None:
    usage = shutil.disk_usage('.')
    monkeypatch.setattr(shutil, 'disk_usage', lambda path: usage._replace(free=free))


@pytest.mark.parametrize(
    ('source_fixture', 'needed'),
    [
        ('webm', None),  # 3 * downloaded size
        ('animated_webp', 2 * LimitSettings().max_gif_pixels),  # MP4 stays under 2 bytes per decoded pixel
        ('static_webp', MAX_PHOTO_BYTES),
    ],
)
async def test_post_download_space_check_per_kind(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    source_fixture: str,
    needed: int | None,
    settings: Settings,
) -> None:
    source: pathlib.Path = request.getfixturevalue(source_fixture)
    if needed is None:
        needed = 3 * source.stat().st_size
    # Size 0 (a resumed job) skips the pre-download check, so only the post-download one can fail.
    _limit_free_space(monkeypatch, needed - 1)
    telegram = FakeFileTransfer(source=source)
    with pytest.raises(ConversionError, match=re.escape(NO_SPACE_REASON)):
        await run_job(make_job(10, file_name='x.webm', file_size=0), telegram, settings)
    assert len(telegram.downloads) == 1 and telegram.sent == []
    assert list(settings.paths.work_dir.iterdir()) == []

    _limit_free_space(monkeypatch, needed)
    telegram = FakeFileTransfer(source=source)
    await run_job(make_job(11, file_name='x.webm', file_size=0), telegram, settings)
    assert len(telegram.downloads) == 1 and telegram.sent != []
    assert list(settings.paths.work_dir.iterdir()) == []


async def test_pre_download_check_needs_four_times_known_size(
    monkeypatch: pytest.MonkeyPatch, webm: pathlib.Path, settings: Settings
) -> None:
    _limit_free_space(monkeypatch, 4 * 1000 - 1)
    telegram = FakeFileTransfer(source=webm)
    with pytest.raises(ConversionError, match=re.escape(NO_SPACE_REASON)):
        await run_job(make_job(10, file_size=1000), telegram, settings)
    assert telegram.downloads == [] and telegram.sent == []
    assert list(settings.paths.work_dir.iterdir()) == []

    # Exactly 4x passes; the post-download check (3x the real size) then decides, so give it room.
    _limit_free_space(monkeypatch, max(4 * 1000, 3 * webm.stat().st_size))
    telegram = FakeFileTransfer(source=webm)
    await run_job(make_job(11, file_size=1000), telegram, settings)
    assert len(telegram.downloads) == 1


async def test_download_and_outputs_use_separate_directories(
    tmp_path: pathlib.Path, webm: pathlib.Path, settings: Settings
) -> None:
    # A webm sent with a video/mp4 MIME type downloads to input.mp4, which used to collide with the output.
    # The listing also shows the input is deleted before the upload: disk holds only the outputs.
    source = tmp_path / 'src.mp4'
    shutil.copyfile(webm, source)
    telegram = FakeFileTransfer(source=source)
    await run_job(make_job(10, file_name='input.webm'), telegram, settings)
    assert telegram.sent == [('video', 'input.mp4', None)]
    assert telegram.downloads[0].parent.name == 'in'
    assert telegram.job_dir_at_send == [['out/input.mp4', 'out/thumb1.jpg']]


async def test_ffmpeg_failure_propagates_and_cleans_up(
    webm: pathlib.Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> pathlib.Path:
        raise FfmpegError('ffmpeg exited with code 1:\nsecret details')

    monkeypatch.setattr(pipeline, 'webm_to_mp4', broken)
    telegram = FakeFileTransfer(source=webm)
    with pytest.raises(FfmpegError):
        await run_job(make_job(10), telegram, settings)
    assert list(settings.paths.work_dir.iterdir()) == []


async def test_unexpected_exception_propagates_and_cleans_up(webm: pathlib.Path, settings: Settings) -> None:
    telegram = FakeFileTransfer(source=webm)
    telegram.send_video_error = RuntimeError('boom')
    with pytest.raises(RuntimeError, match='boom'):
        await run_job(make_job(10), telegram, settings)
    assert list(settings.paths.work_dir.iterdir()) == []


async def test_cancel_cleans_up(webm: pathlib.Path, settings: Settings) -> None:
    telegram = FakeFileTransfer(source=webm, download_delay=60.0)
    task = asyncio.create_task(run_job(make_job(10), telegram, settings))
    await telegram.download_started.wait()
    assert list(settings.paths.work_dir.iterdir()) != []
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(settings.paths.work_dir.iterdir()) == []


def test_has_enough_space(tmp_path: pathlib.Path) -> None:
    free = shutil.disk_usage(tmp_path).free
    assert pipeline.has_enough_space(tmp_path, 1)
    assert not pipeline.has_enough_space(tmp_path, free + 10**12)


@pytest.mark.parametrize(
    ('file_name', 'suffix', 'expected'),
    [
        ('my clip.webm', '.mp4', 'my clip.mp4'),
        ('фото.webp', '.jpg', 'фото.jpg'),
        ('noext', '.mp4', 'noext.mp4'),
        (None, '.mp4', 'file.mp4'),
        ('', '.jpg', 'file.jpg'),
        ('   ', '.mp4', 'file.mp4'),
        ('  . clip.webm ', '.mp4', 'clip.mp4'),
        # Never more than one path component.
        ('../../etc/passwd.webm', '.mp4', 'etcpasswd.mp4'),
        ('a\\b.webm', '.mp4', 'ab.mp4'),
        ('a\x00b.webm', '.mp4', 'ab.mp4'),
        ('..', '.mp4', 'file.mp4'),
        ('.hidden.webp', '.jpg', 'hidden.jpg'),
    ],
)
def test_output_name(file_name: str | None, suffix: str, expected: str) -> None:
    assert output_name(file_name, suffix) == expected


def test_output_name_truncates_long_names_to_byte_budget() -> None:
    name = output_name('ж' * 300 + '.webm', '.mp4')
    stem = name.removesuffix('.mp4')
    assert set(stem) == {'ж'}  # no split character
    assert len(stem.encode()) == 200
    assert len(name.encode()) <= 255


async def test_split_captions_use_actual_part_count(
    webm: pathlib.Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, 'MAX_PART_BYTES', 1)  # announces many parts

    async def two_parts(source: pathlib.Path, output_dir: pathlib.Path, *, max_part_bytes: int) -> list[pathlib.Path]:
        output_dir.mkdir()
        parts = [output_dir / 'part_000.mp4', output_dir / 'part_001.mp4']
        for part in parts:
            shutil.copyfile(source, part)
        return parts

    monkeypatch.setattr(pipeline, 'split_mp4', two_parts)
    telegram = FakeFileTransfer(source=webm)
    await run_job(make_job(10, file_name='c.webm'), telegram, settings)
    assert [caption for _, _, caption in telegram.sent] == ['Part 1/2', 'Part 2/2']
    assert [name for _, name, _ in telegram.sent] == ['c (part 1 of 2).mp4', 'c (part 2 of 2).mp4']
    assert any(text.startswith('✂️ Splitting c.webm into ') for text in telegram.status_texts)
    assert list(settings.paths.work_dir.iterdir()) == []
