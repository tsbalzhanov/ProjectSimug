import pathlib
import subprocess
from collections.abc import Callable

import PIL.Image
import pytest

from simug.config import PathSettings, Settings, TelegramSettings


@pytest.fixture
def settings(tmp_path: pathlib.Path) -> Settings:
    work = tmp_path / 'work'
    work.mkdir()
    return Settings(
        telegram=TelegramSettings(bot_token='t', api_id=1, api_hash='h'),
        paths=PathSettings(data_dir=tmp_path / 'data', work_dir=work),
    )


@pytest.fixture
def break_state_saving() -> Callable[[pathlib.Path], pathlib.Path]:
    """Make every save of `<directory>/state.json` fail with an OSError; remove the returned path to undo."""

    def _break(directory: pathlib.Path) -> pathlib.Path:
        blocker = directory / 'state.json.tmp'  # the temp file's name, taken by a directory
        blocker.mkdir()
        return blocker

    return _break


@pytest.fixture
def static_webp(tmp_path: pathlib.Path) -> pathlib.Path:
    path = tmp_path / 'static.webp'
    PIL.Image.new('RGB', (64, 48), (200, 30, 30)).save(path, format='WEBP')
    return path


@pytest.fixture
def transparent_webp(tmp_path: pathlib.Path) -> pathlib.Path:
    path = tmp_path / 'transparent.webp'
    image = PIL.Image.new('RGBA', (64, 48), (30, 200, 30, 255))
    image.paste((0, 0, 0, 0), (0, 0, 32, 48))
    image.save(path, format='WEBP', lossless=True)
    return path


@pytest.fixture
def animated_webp(tmp_path: pathlib.Path) -> pathlib.Path:
    path = tmp_path / 'animated.webp'
    colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255)]
    frames = [PIL.Image.new('RGB', (32, 32), color) for color in colors]
    frames[0].save(path, format='WEBP', save_all=True, append_images=frames[1:], duration=100, loop=0)
    return path


@pytest.fixture
def make_animated_webp() -> Callable[..., pathlib.Path]:
    """Save frames as a lossless animated webp; `durations` is per frame, in milliseconds."""

    def _make(path: pathlib.Path, frames: list[PIL.Image.Image], durations: list[int]) -> pathlib.Path:
        frames[0].save(
            path, format='WEBP', save_all=True, append_images=frames[1:], duration=durations, loop=0, lossless=True
        )
        return path

    return _make


@pytest.fixture
def make_webm() -> Callable[..., pathlib.Path]:
    def _make(
        path: pathlib.Path, *, seconds: float = 2.0, size: str = '320x240', audio: bool = True, seekable: bool = True
    ) -> pathlib.Path:
        command = [
            'ffmpeg',
            '-v',
            'error',
            '-y',
            '-f',
            'lavfi',
            '-i',
            f'testsrc=duration={seconds}:size={size}:rate=25',
        ]
        if audio:
            command += ['-f', 'lavfi', '-i', f'sine=duration={seconds}']
        command += ['-c:v', 'libvpx-vp9', '-deadline', 'realtime', '-g', '25']
        if audio:
            command += ['-c:a', 'libopus']
        command += ['-f', 'webm']
        if seekable:
            subprocess.run([*command, str(path)], check=True)
        else:
            with path.open('wb') as file:
                subprocess.run([*command, 'pipe:1'], check=True, stdout=file)
        return path

    return _make


@pytest.fixture
def webm(tmp_path: pathlib.Path, make_webm: Callable[..., pathlib.Path]) -> pathlib.Path:
    return make_webm(tmp_path / 'clip.webm')


@pytest.fixture
def webm_no_audio(tmp_path: pathlib.Path, make_webm: Callable[..., pathlib.Path]) -> pathlib.Path:
    return make_webm(tmp_path / 'silent.webm', audio=False)


@pytest.fixture
def webm_odd_dimensions(tmp_path: pathlib.Path, make_webm: Callable[..., pathlib.Path]) -> pathlib.Path:
    return make_webm(tmp_path / 'odd.webm', size='321x241')


@pytest.fixture
def webm_audio_only(tmp_path: pathlib.Path) -> pathlib.Path:
    path = tmp_path / 'audio.webm'
    subprocess.run(
        ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'sine=duration=1', '-c:a', 'libopus', str(path)],
        check=True,
    )
    return path


@pytest.fixture
def webm_no_duration(tmp_path: pathlib.Path, make_webm: Callable[..., pathlib.Path]) -> pathlib.Path:
    return make_webm(tmp_path / 'nodur.webm', seekable=False)
