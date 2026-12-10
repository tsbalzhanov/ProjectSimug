import asyncio
import logging
import pathlib
import warnings

import click

from simug.app import run_bot
from simug.config import DEFAULT_CONFIG_PATH, ConfigError, load_settings


@click.command(context_settings={'help_option_names': ['-h', '--help']})
@click.option(
    '--config',
    'config_path',
    type=click.Path(path_type=pathlib.Path),
    default=DEFAULT_CONFIG_PATH,
    show_default=True,
    help='Path to the TOML config file.',
)
def main(config_path: pathlib.Path) -> None:
    """Telegram webp/webm converter bot."""
    try:
        settings = load_settings(config_path)
    except ConfigError as error:
        click.echo(f'simug: config error: {error}', err=True)
        raise SystemExit(2) from None

    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    logging.getLogger('telethon').setLevel(logging.WARNING)
    # Telethon's is_image() tries to read every non-png/jpg upload path as a base64 file ID;
    # Python 3.15 warns about the '/' in the path. The check still correctly returns False.
    warnings.filterwarnings(
        'ignore', message=r'invalid character .* in URL-safe Base64', category=FutureWarning, module=r'telethon\.utils'
    )
    asyncio.run(run_bot(settings))


if __name__ == '__main__':
    main(prog_name='simug')
