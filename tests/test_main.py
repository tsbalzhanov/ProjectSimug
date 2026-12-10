import pathlib

import click.testing

from simug.__main__ import main
from simug.config import DEFAULT_CONFIG_PATH


def test_help_shows_default_config_path() -> None:
    result = click.testing.CliRunner().invoke(main, ['--help'])
    assert result.exit_code == 0
    assert '--config' in result.output and str(DEFAULT_CONFIG_PATH) in result.output


def test_config_error_exits_2(tmp_path: pathlib.Path) -> None:
    result = click.testing.CliRunner().invoke(main, ['--config', str(tmp_path / 'nope.toml')])
    assert result.exit_code == 2
    assert 'simug: config error: config file not found' in result.stderr
