import json
import pathlib
import re
import subprocess
import types
from collections.abc import Callable

import PIL.Image
import pytest

from simug.media import video
from simug.media.errors import ConversionError
from simug.media.probe import VideoInfo, probe_animation, probe_video
from simug.media.video import MIN_MAX_BITRATE, make_thumbnail, max_video_bitrate, split_mp4, webm_to_mp4, webp_to_mp4
from simug.progress import ANIMATION_TOO_LARGE_REASON, SPLIT_FAILED_REASON, UNKNOWN_DURATION_REASON


def ffprobe_streams(path: pathlib.Path) -> list[types.SimpleNamespace]:
    output = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(path)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    keys = ('codec_type', 'codec_name', 'pix_fmt', 'width', 'height')
    return [types.SimpleNamespace(**{key: stream.get(key) for key in keys}) for stream in json.loads(output)['streams']]


def frame_times(path: pathlib.Path) -> list[float]:
    output = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'frame=pts_time', '-of', 'csv=p=0', str(path)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [float(line) for line in output.split()]


def media_duration(path: pathlib.Path) -> float:
    output = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', str(path)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return float(output)


def frame_rgb(path: pathlib.Path, index: int, column: int, row: int) -> tuple[int, int, int]:
    raw = subprocess.run(
        ['ffmpeg', '-v', 'error', '-i', str(path), '-vf', f'select=eq(n\\,{index})', '-frames:v', '1',
         '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
        check=True,
        capture_output=True,
    ).stdout  # fmt: skip
    width = next(stream.width for stream in ffprobe_streams(path) if stream.codec_type == 'video')
    offset = (row * width + column) * 3
    return raw[offset], raw[offset + 1], raw[offset + 2]


def assert_close(actual: tuple[int, int, int], expected: tuple[int, int, int]) -> None:
    assert all(abs(channel - wanted) <= 16 for channel, wanted in zip(actual, expected, strict=True)), actual


async def to_mp4(
    source: pathlib.Path, destination: pathlib.Path, on_progress: Callable[[float], None] | None = None
) -> pathlib.Path:
    return await webm_to_mp4(source, destination, info=await probe_video(source), on_progress=on_progress)


@pytest.mark.parametrize('fixture', ['webm', 'webm_no_audio', 'webm_odd_dimensions', 'webm_no_duration'])
async def test_mp4_plays_inline_compatible(
    fixture: str, request: pytest.FixtureRequest, tmp_path: pathlib.Path
) -> None:
    output = await to_mp4(request.getfixturevalue(fixture), tmp_path / 'o.mp4')
    video_stream = next(stream for stream in ffprobe_streams(output) if stream.codec_type == 'video')
    assert video_stream.codec_name == 'h264' and video_stream.pix_fmt == 'yuv420p'
    assert video_stream.width % 2 == 0 and video_stream.height % 2 == 0


async def test_mp4_keeps_audio_as_aac(webm: pathlib.Path, tmp_path: pathlib.Path) -> None:
    output = await to_mp4(webm, tmp_path / 'o.mp4')
    assert any(stream.codec_name == 'aac' for stream in ffprobe_streams(output))


async def test_mp4_reports_progress(webm: pathlib.Path, tmp_path: pathlib.Path) -> None:
    seen: list[float] = []
    await to_mp4(webm, tmp_path / 'o.mp4', on_progress=seen.append)
    assert seen


def test_max_bitrate_scales_with_frame_area() -> None:
    assert max_video_bitrate(1920, 1080) == 15_552_000
    assert max_video_bitrate(3840, 2160) == 4 * max_video_bitrate(1920, 1080)


def test_max_bitrate_has_a_floor_for_tiny_videos() -> None:
    assert max_video_bitrate(160, 120) == MIN_MAX_BITRATE


@pytest.fixture
def noise_webm(tmp_path: pathlib.Path) -> pathlib.Path:
    """A 3 s 640x480 clip of noise: incompressible, so uncapped CRF 23 lands far above the cap."""
    source = tmp_path / 'noise.webm'
    subprocess.run(
        ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=duration=3:size=640x480:rate=25',
         '-vf', 'noise=alls=100:allf=t', '-c:v', 'libvpx-vp9', '-deadline', 'realtime', '-b:v', '20M', str(source)],
        check=True,
    )  # fmt: skip
    return source


async def test_mp4_bitrate_stays_under_cap_for_noise(noise_webm: pathlib.Path, tmp_path: pathlib.Path) -> None:
    output = await to_mp4(noise_webm, tmp_path / 'o.mp4')
    max_bitrate = max_video_bitrate(640, 480)
    # VBV lets the encoder spend one full buffer (twice max_bitrate) on top of max_bitrate per second.
    assert output.stat().st_size * 8 <= max_bitrate * 3 + 2 * max_bitrate


async def animation_to_mp4(
    source: pathlib.Path,
    destination: pathlib.Path,
    *,
    max_pixels: int = 10**9,
    on_progress: Callable[[float], None] | None = None,
) -> pathlib.Path:
    info = await probe_animation(source)
    return await webp_to_mp4(source, destination, info=info, max_pixels=max_pixels, on_progress=on_progress)


async def test_animation_mp4_keeps_frame_timings(
    make_animated_webp: Callable[..., pathlib.Path], tmp_path: pathlib.Path
) -> None:
    frames = [PIL.Image.new('RGB', (32, 32), (0, 0, 255 * (i % 2))) for i in range(10)]
    output = await animation_to_mp4(make_animated_webp(tmp_path / 'a.webp', frames, [100, 50] * 5), tmp_path / 'o.mp4')
    assert frame_times(output)[:4] == pytest.approx([0, 0.1, 0.15, 0.25])
    assert media_duration(output) == pytest.approx(0.75, abs=0.01)


async def test_animation_mp4_keeps_last_frame_duration(
    make_animated_webp: Callable[..., pathlib.Path], tmp_path: pathlib.Path
) -> None:
    frames = [PIL.Image.new('RGB', (32, 32), (0, 0, 80 * i)) for i in range(3)]
    output = await animation_to_mp4(make_animated_webp(tmp_path / 'a.webp', frames, [100, 50, 30]), tmp_path / 'o.mp4')
    assert frame_times(output) == pytest.approx([0, 0.1, 0.15], abs=0.001)
    assert media_duration(output) == pytest.approx(0.18, abs=0.001)


async def test_animation_mp4_flattens_transparency_on_white(
    make_animated_webp: Callable[..., pathlib.Path], tmp_path: pathlib.Path
) -> None:
    frames = [PIL.Image.new('RGBA', (32, 32), (0, 0, 255, 255)), PIL.Image.new('RGBA', (32, 32), (0, 0, 255, 0))]
    output = await animation_to_mp4(make_animated_webp(tmp_path / 'a.webp', frames, [100, 100]), tmp_path / 'o.mp4')
    assert_close(frame_rgb(output, 0, 16, 16), (0, 0, 255))
    assert_close(frame_rgb(output, 1, 16, 16), (255, 255, 255))


async def test_animation_mp4_blends_semi_transparency(
    make_animated_webp: Callable[..., pathlib.Path], tmp_path: pathlib.Path
) -> None:
    frames = [PIL.Image.new('RGBA', (32, 32), (0, 0, 255, 128)), PIL.Image.new('RGBA', (32, 32), (0, 0, 255, 255))]
    output = await animation_to_mp4(make_animated_webp(tmp_path / 'a.webp', frames, [100, 100]), tmp_path / 'o.mp4')
    assert_close(frame_rgb(output, 0, 16, 16), (127, 127, 255))


async def test_animation_mp4_composites_partial_frames(
    make_animated_webp: Callable[..., pathlib.Path], tmp_path: pathlib.Path
) -> None:
    frames = []
    for i in range(3):
        frame = PIL.Image.new('RGB', (64, 64), (255, 0, 0))
        frame.paste((0, 0, 255), (8 * i, 8 * i, 8 * i + 8, 8 * i + 8))
        frames.append(frame)
    output = await animation_to_mp4(make_animated_webp(tmp_path / 'a.webp', frames, [100] * 3), tmp_path / 'o.mp4')
    assert_close(frame_rgb(output, 2, 60, 4), (255, 0, 0))
    assert_close(frame_rgb(output, 2, 20, 20), (0, 0, 255))


async def test_animation_mp4_is_inline_compatible_with_odd_dimensions(
    make_animated_webp: Callable[..., pathlib.Path], tmp_path: pathlib.Path
) -> None:
    frames = [PIL.Image.new('RGB', (65, 49), (40 * i, 0, 0)) for i in range(3)]
    output = await animation_to_mp4(make_animated_webp(tmp_path / 'a.webp', frames, [100] * 3), tmp_path / 'o.mp4')
    streams = ffprobe_streams(output)
    assert [stream.codec_type for stream in streams] == ['video']
    [video_stream] = streams
    assert (video_stream.codec_name, video_stream.pix_fmt) == ('h264', 'yuv420p')
    assert (video_stream.width, video_stream.height) == (64, 48)


async def test_animation_over_pixel_limit_rejected(animated_webp: pathlib.Path, tmp_path: pathlib.Path) -> None:
    with pytest.raises(ConversionError, match=f'^{ANIMATION_TOO_LARGE_REASON}$'):
        await animation_to_mp4(animated_webp, tmp_path / 'o.mp4', max_pixels=1000)
    assert not (tmp_path / 'o.mp4').exists()


async def test_animation_mp4_reports_progress(animated_webp: pathlib.Path, tmp_path: pathlib.Path) -> None:
    seen: list[float] = []
    await animation_to_mp4(animated_webp, tmp_path / 'o.mp4', on_progress=seen.append)
    assert seen


async def test_no_split_when_small(webm: pathlib.Path, tmp_path: pathlib.Path) -> None:
    mp4 = await to_mp4(webm, tmp_path / 'o.mp4')
    assert await split_mp4(mp4, tmp_path / 'parts', max_part_bytes=10**9) == [mp4]


async def test_split_into_ordered_parts_under_limit(
    make_webm: Callable[..., pathlib.Path], tmp_path: pathlib.Path
) -> None:
    source = make_webm(tmp_path / 'long.webm', seconds=12)
    mp4 = await to_mp4(source, tmp_path / 'o.mp4')
    limit = mp4.stat().st_size // 3 + 1
    parts = await split_mp4(mp4, tmp_path / 'parts', max_part_bytes=limit)
    assert len(parts) >= 3 and all(part.stat().st_size <= limit for part in parts)
    durations = [(await probe_video(part)).duration_seconds for part in parts]
    assert all(duration is not None for duration in durations)
    total = sum(duration for duration in durations if duration is not None)
    assert total == pytest.approx(12, abs=0.5)
    assert parts == sorted(parts)


async def test_split_impossible_raises(webm: pathlib.Path, tmp_path: pathlib.Path) -> None:
    mp4 = await to_mp4(webm, tmp_path / 'o.mp4')
    with pytest.raises(ConversionError, match=f'^{SPLIT_FAILED_REASON}$'):
        await split_mp4(mp4, tmp_path / 'parts', max_part_bytes=1000)


async def test_split_with_unknown_duration_raises(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_duration(path: pathlib.Path) -> VideoInfo:
        return VideoInfo(None, 2, 2)

    monkeypatch.setattr(video, 'probe_video', no_duration)
    source = tmp_path / 'o.mp4'
    source.write_bytes(bytes(200))
    with pytest.raises(ConversionError, match=re.escape(UNKNOWN_DURATION_REASON)):
        await split_mp4(source, tmp_path / 'parts', max_part_bytes=100)


async def test_split_splits_an_oversized_part_again_and_keeps_the_order(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Segments are cut at key frames, so one can come out over the limit; that one is split on its own.
    segment_sizes = {'o.mp4': [100, 150, 50], 'part_001.mp4': [75, 75]}

    async def fake_ffmpeg(args: list[str], **kwargs: object) -> None:
        source = pathlib.Path(args[args.index('-i') + 1])
        pattern = pathlib.Path(args[-1])
        for i, size in enumerate(segment_sizes[source.name]):
            (pattern.parent / (pattern.name % i)).write_bytes(bytes(size))

    async def known_duration(path: pathlib.Path) -> VideoInfo:
        return VideoInfo(10.0, 2, 2)

    monkeypatch.setattr(video, 'run_ffmpeg', fake_ffmpeg)
    monkeypatch.setattr(video, 'probe_video', known_duration)
    source = tmp_path / 'o.mp4'
    source.write_bytes(bytes(300))
    parts = await split_mp4(source, tmp_path / 'parts', max_part_bytes=100)
    assert [part.relative_to(tmp_path).as_posix() for part in parts] == [
        'parts/part_000.mp4',
        'parts/part_001/part_000.mp4',
        'parts/part_001/part_001.mp4',
        'parts/part_002.mp4',
    ]


async def test_thumbnail_created(webm: pathlib.Path, tmp_path: pathlib.Path) -> None:
    output = await make_thumbnail(webm, tmp_path / 't.jpg')
    assert output == tmp_path / 't.jpg' and output.stat().st_size > 0


async def test_thumbnail_none_on_failure(tmp_path: pathlib.Path) -> None:
    bad = tmp_path / 'bad.webm'
    bad.write_bytes(b'nope')
    assert await make_thumbnail(bad, tmp_path / 't.jpg') is None


@pytest.mark.parametrize('size', ['240x426', '426x240'])
async def test_thumbnail_fits_telegram_limits(
    make_webm: Callable[..., pathlib.Path], tmp_path: pathlib.Path, size: str
) -> None:
    output = await make_thumbnail(make_webm(tmp_path / 'v.webm', size=size), tmp_path / 't.jpg')
    assert output is not None
    with PIL.Image.open(output) as image:
        assert max(image.size) <= 320
        assert image.width % 2 == 0 and image.height % 2 == 0
