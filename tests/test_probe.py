import asyncio
import os
import pathlib
from collections.abc import Callable
from typing import Any

import PIL.Image
import pytest

from simug.media.errors import ConversionError
from simug.media.probe import MediaKind, detect_kind, probe_animation, probe_video
from simug.progress import NO_VIDEO_STREAM_REASON, UNREADABLE_ANIMATION_REASON, UNREADABLE_VIDEO_REASON


async def test_detects_kinds(
    static_webp: pathlib.Path, animated_webp: pathlib.Path, webm: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    assert await detect_kind(static_webp) is MediaKind.STATIC_WEBP
    assert await detect_kind(animated_webp) is MediaKind.ANIMATED_WEBP
    assert await detect_kind(webm) is MediaKind.WEBM
    junk = tmp_path / 'x.webm'
    junk.write_bytes(b'not a video')
    assert await detect_kind(junk) is None


async def test_png_named_webp_is_rejected(tmp_path: pathlib.Path) -> None:
    path = tmp_path / 'fake.webp'
    PIL.Image.new('RGB', (4, 4)).save(path, format='PNG')
    assert await detect_kind(path) is None


async def test_probe_reads_dimensions_and_duration(webm: pathlib.Path, webm_no_duration: pathlib.Path) -> None:
    info = await probe_video(webm)
    assert info.width == 320 and info.height == 240
    assert info.duration_seconds == pytest.approx(2.0, abs=0.1)
    assert (await probe_video(webm_no_duration)).duration_seconds is None


async def test_probe_animation_reads_size_frames_and_duration(
    make_animated_webp: Callable[..., pathlib.Path], tmp_path: pathlib.Path
) -> None:
    frames = [PIL.Image.new('RGBA', (65, 49), (0, 0, 255 * (i % 2), 255)) for i in range(10)]
    path = make_animated_webp(tmp_path / 'a.webp', frames, [100, 50] * 5)
    info = await probe_animation(path)
    assert (info.frame_count, info.width, info.height) == (10, 65, 49)
    assert info.duration_seconds == pytest.approx(0.75)


async def test_probe_animation_zero_delay_frames_have_duration(
    make_animated_webp: Callable[..., pathlib.Path], tmp_path: pathlib.Path
) -> None:
    frames = [PIL.Image.new('RGB', (16, 16), (80 * i, 0, 0)) for i in range(3)]
    path = make_animated_webp(tmp_path / 'a.webp', frames, [0, 0, 0])
    assert (await probe_animation(path)).duration_seconds > 0


async def test_probe_animation_rejects_unreadable(tmp_path: pathlib.Path) -> None:
    path = tmp_path / 'a.webp'
    path.write_bytes(b'nope')
    with pytest.raises(ConversionError, match=f'^{UNREADABLE_ANIMATION_REASON}$'):
        await probe_animation(path)


async def test_probe_rejects_non_video(tmp_path: pathlib.Path) -> None:
    path = tmp_path / 'x.webm'
    path.write_bytes(b'not a video')
    with pytest.raises(ConversionError, match=f'^{UNREADABLE_VIDEO_REASON}$'):
        await probe_video(path)


async def test_probe_rejects_audio_only_webm(webm_audio_only: pathlib.Path) -> None:
    assert await detect_kind(webm_audio_only) is MediaKind.WEBM  # so the pipeline reaches probe_video
    with pytest.raises(ConversionError, match=f'^{NO_VIDEO_STREAM_REASON}$'):
        await probe_video(webm_audio_only)


async def test_missing_ffprobe_logs_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, webm: pathlib.Path
) -> None:
    monkeypatch.setattr('simug.media.probe.FFPROBE', '/nonexistent/ffprobe')
    with caplog.at_level('WARNING'):
        assert await detect_kind(webm) is None
    assert any(record.levelname == 'WARNING' for record in caplog.records)


async def test_cancel_kills_ffprobe(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    script = tmp_path / 'slowprobe'
    script.write_text(f'#!/bin/sh\necho $$ > {tmp_path}/pid\nexec sleep 30\n')
    script.chmod(0o755)
    monkeypatch.setattr('simug.media.probe.FFPROBE', str(script))
    task = asyncio.create_task(probe_video(tmp_path / 'x.webm'))
    pidfile = tmp_path / 'pid'
    for _ in range(100):
        await asyncio.sleep(0.05)
        if pidfile.exists() and pidfile.read_text().strip():
            break
    pid = int(pidfile.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.parametrize('limit', [2000, 1000])  # Pillow warns above limit, errors above 2x
async def test_huge_webp_is_still_detected_as_webp(
    static_webp: pathlib.Path,
    animated_webp: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
) -> None:
    monkeypatch.setattr(PIL.Image, 'MAX_IMAGE_PIXELS', limit)
    assert await detect_kind(static_webp) is MediaKind.STATIC_WEBP  # 64x48
    big_animation = tmp_path / 'big_animation.webp'
    frames = [PIL.Image.new('RGB', (64, 48), color) for color in ('red', 'blue')]
    frames[0].save(big_animation, 'WEBP', save_all=True, append_images=frames[1:], duration=100)
    assert await detect_kind(big_animation) is MediaKind.ANIMATED_WEBP
    png = tmp_path / 'big.webp'
    PIL.Image.new('RGB', (64, 48)).save(png, format='PNG')
    assert await detect_kind(png) is None


def _fake_ffprobe(monkeypatch: pytest.MonkeyPatch, data: dict[str, Any]) -> None:
    async def fake(*args: str) -> dict[str, Any]:
        return data

    monkeypatch.setattr('simug.media.probe._ffprobe', fake)


@pytest.mark.parametrize('duration_value', ['nan', 'inf', '-inf', '0', '-3.5', 'N/A', None])
async def test_probe_unusable_duration_is_unknown(monkeypatch: pytest.MonkeyPatch, duration_value: str | None) -> None:
    _fake_ffprobe(monkeypatch, {'streams': [{'width': 320, 'height': 240}], 'format': {'duration': duration_value}})
    info = await probe_video(pathlib.Path('x.webm'))
    assert info.duration_seconds is None and (info.width, info.height) == (320, 240)


async def test_probe_valid_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_ffprobe(monkeypatch, {'streams': [{'width': 2, 'height': 2}], 'format': {'duration': '1.5'}})
    assert (await probe_video(pathlib.Path('x.webm'))).duration_seconds == 1.5


@pytest.mark.parametrize('size', [(0, 240), (320, 0), (-1, 5)])
async def test_probe_rejects_bad_dimensions(monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]) -> None:
    width, height = size
    _fake_ffprobe(monkeypatch, {'streams': [{'width': width, 'height': height}], 'format': {'duration': '1'}})
    with pytest.raises(ConversionError, match=f'^{UNREADABLE_VIDEO_REASON}$'):
        await probe_video(pathlib.Path('x.webm'))
