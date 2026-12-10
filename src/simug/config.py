import pathlib
import tomllib
from typing import Annotated

import pydantic


DEFAULT_CONFIG_PATH = pathlib.Path('/config/simug.toml')


class ConfigError(Exception):
    pass


def _not_blank[T](value: T) -> T:
    if isinstance(value, str) and not value.strip():
        raise ValueError('must not be blank')
    return value


_NonBlankText = Annotated[str, pydantic.AfterValidator(_not_blank)]
# TOML has no path type, so paths are the one place a string is converted.
_Path = Annotated[pathlib.Path, pydantic.Field(strict=False), pydantic.BeforeValidator(_not_blank)]
_Seconds = Annotated[float, pydantic.Field(gt=0, allow_inf_nan=False)]


class _Section(pydantic.BaseModel):
    # strict: no coercion, so `api_id = "42"` or `api_id = true` is an error, not 42 or 1.
    model_config = pydantic.ConfigDict(strict=True, extra='forbid', frozen=True)


class TelegramSettings(_Section):
    bot_token: _NonBlankText
    api_id: pydantic.PositiveInt
    api_hash: _NonBlankText


class PathSettings(_Section):
    data_dir: _Path = pathlib.Path('/workspace/simug/data')
    work_dir: _Path = pathlib.Path('/workspace/simug/app')


class LimitSettings(_Section):
    job_time_limit_seconds: _Seconds = 10800.0
    # Frames * width * height of an animated webp: bounds the encoding work. Named for the GIF output it once had;
    # kept because renaming a key breaks existing config.toml files.
    max_gif_pixels: pydantic.PositiveInt = 60_000_000


class Settings(_Section):
    """The config file: one model per TOML table."""

    telegram: TelegramSettings
    paths: PathSettings = PathSettings()
    limits: LimitSettings = LimitSettings()


def load_settings(path: pathlib.Path) -> Settings:
    try:
        with path.open('rb') as file:
            data = tomllib.load(file)
    except FileNotFoundError:
        raise ConfigError(f'config file not found: {path}') from None
    except IsADirectoryError:
        raise ConfigError(
            f'cannot read config file {path}: it is a directory '
            '(docker creates one when ./config.toml is missing on the host)'
        ) from None
    except OSError as error:
        raise ConfigError(f'cannot read config file {path}: {error.strerror}') from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f'{path} is not valid TOML: {error}') from None

    # An absent [telegram] table should report its missing keys, not just "telegram".
    data.setdefault('telegram', {})
    try:
        return Settings.model_validate(data)
    except pydantic.ValidationError as error:
        raise ConfigError(_describe_validation_error(error)) from None


def _describe_validation_error(error: pydantic.ValidationError) -> str:
    """Summarise validation errors using dotted TOML keys, e.g. `telegram.api_id`."""
    missing, unknown, invalid = [], [], []
    for detail in error.errors():
        key = '.'.join(str(part) for part in detail['loc'])
        match detail['type']:
            case 'missing':
                missing.append(key)
            case 'extra_forbidden':
                unknown.append(key)
            case _:
                message = detail['msg'].removeprefix('Value error, ')
                invalid.append(f'{key}: {message}, got {detail["input"]!r}')
    parts = []
    if missing:
        parts.append('missing required settings: ' + ', '.join(missing))
    if unknown:
        parts.append('unknown setting(s): ' + ', '.join(unknown))
    parts += invalid
    return '; '.join(parts)
