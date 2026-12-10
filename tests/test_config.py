import pathlib

import pytest

from simug.config import ConfigError, load_settings


BASE = """
[telegram]
bot_token = "t"
api_id = 42
api_hash = "h"
"""


def write_config(tmp_path: pathlib.Path, text: str) -> pathlib.Path:
    path = tmp_path / 'simug.toml'
    path.write_text(text, encoding='utf-8')
    return path


def test_loads_required_and_defaults(tmp_path: pathlib.Path) -> None:
    settings = load_settings(write_config(tmp_path, BASE))
    assert (settings.telegram.bot_token, settings.telegram.api_id, settings.telegram.api_hash) == ('t', 42, 'h')
    assert settings.paths.data_dir == pathlib.Path('/workspace/simug/data')
    assert settings.paths.work_dir == pathlib.Path('/workspace/simug/app')
    assert settings.limits.job_time_limit_seconds == 10800.0 and settings.limits.max_gif_pixels == 60_000_000


def test_overrides(tmp_path: pathlib.Path) -> None:
    settings = load_settings(
        write_config(
            tmp_path,
            BASE
            + """
[paths]
data_dir = "/x"
work_dir = "/w"

[limits]
job_time_limit_seconds = 60
max_gif_pixels = 1000
""",
        )
    )
    assert settings.paths.data_dir == pathlib.Path('/x') and settings.paths.work_dir == pathlib.Path('/w')
    assert settings.limits.job_time_limit_seconds == 60.0 and settings.limits.max_gif_pixels == 1000


def test_fractional_time_limit_allowed(tmp_path: pathlib.Path) -> None:
    settings = load_settings(write_config(tmp_path, BASE + '[limits]\njob_time_limit_seconds = 0.5\n'))
    assert settings.limits.job_time_limit_seconds == 0.5


def test_missing_file(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ConfigError, match=r'config file not found: .*nope\.toml'):
        load_settings(tmp_path / 'nope.toml')


def test_invalid_toml(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ConfigError, match='not valid TOML'):
        load_settings(write_config(tmp_path, '[telegram\n'))


def test_missing_required_lists_all(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ConfigError, match=r'telegram\.api_id, telegram\.api_hash'):
        load_settings(write_config(tmp_path, '[telegram]\nbot_token = "t"\n'))


def test_missing_telegram_table(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ConfigError, match=r'telegram\.bot_token'):
        load_settings(write_config(tmp_path, ''))


@pytest.mark.parametrize(
    ('line', 'key'),
    [
        ('api_id = "abc"', 'telegram.api_id'),
        ('api_id = true', 'telegram.api_id'),
        ('api_id = 1.5', 'telegram.api_id'),
        ('bot_token = 5', 'telegram.bot_token'),
        ('bot_token = ""', 'telegram.bot_token'),
        ('api_hash = "  "', 'telegram.api_hash'),
    ],
)
def test_bad_telegram_values(tmp_path: pathlib.Path, line: str, key: str) -> None:
    good = {'bot_token': '"t"', 'api_id': '42', 'api_hash': '"h"'}
    name = line.split(' = ')[0]
    lines = [f'{setting} = {value}' for setting, value in good.items() if setting != name] + [line]
    text = '[telegram]\n' + '\n'.join(lines) + '\n'
    with pytest.raises(ConfigError, match=key.replace('.', r'\.')):
        load_settings(write_config(tmp_path, text))


@pytest.mark.parametrize(
    ('section', 'line', 'key'),
    [
        ('limits', 'job_time_limit_seconds = 0', 'limits.job_time_limit_seconds'),
        ('limits', 'job_time_limit_seconds = -5', 'limits.job_time_limit_seconds'),
        ('limits', 'job_time_limit_seconds = nan', 'limits.job_time_limit_seconds'),
        ('limits', 'job_time_limit_seconds = inf', 'limits.job_time_limit_seconds'),
        ('limits', 'job_time_limit_seconds = "1h"', 'limits.job_time_limit_seconds'),
        ('limits', 'max_gif_pixels = 0', 'limits.max_gif_pixels'),
        ('limits', 'max_gif_pixels = 1.5', 'limits.max_gif_pixels'),
        ('paths', 'data_dir = ""', 'paths.data_dir'),
        ('paths', 'work_dir = 3', 'paths.work_dir'),
    ],
)
def test_bad_optional_values(tmp_path: pathlib.Path, section: str, line: str, key: str) -> None:
    with pytest.raises(ConfigError, match=key.replace('.', r'\.')):
        load_settings(write_config(tmp_path, BASE + f'[{section}]\n{line}\n'))


@pytest.mark.parametrize(
    ('extra', 'name'),
    [
        ('[telegram.extra]\n', 'telegram.extra'),
        ('[limits]\njob_time_limit = 60\n', 'limits.job_time_limit'),
        ('[limit]\nmax_gif_pixels = 5\n', 'limit'),
        ('top = 1\n', 'top'),
    ],
)
def test_unknown_keys_rejected(tmp_path: pathlib.Path, extra: str, name: str) -> None:
    text = extra + BASE if extra.startswith('top') else BASE + extra
    with pytest.raises(ConfigError, match=rf'unknown setting.*{name.replace(".", r"\.")}'):
        load_settings(write_config(tmp_path, text))


def test_directory_instead_of_file(tmp_path: pathlib.Path) -> None:
    # docker compose creates a directory when the bind-mounted file is missing
    with pytest.raises(ConfigError, match=r'cannot read config file .*is a directory'):
        load_settings(tmp_path)
