"""Decide what to do with an incoming message (no Telegram library dependency)."""

import dataclasses
import enum


_MIME_TYPES = frozenset({'image/webp', 'video/webm'})
_EXTENSIONS = ('.webp', '.webm')
_HELP_COMMANDS = frozenset({'/start', '/help'})


class Action(enum.StrEnum):
    IGNORE = enum.auto()
    HELP = enum.auto()
    UNSUPPORTED = enum.auto()
    CONVERT = enum.auto()


@dataclasses.dataclass(frozen=True, slots=True)
class Incoming:
    is_private: bool
    text: str | None
    has_media: bool
    mime_type: str | None
    file_name: str | None
    is_set_sticker: bool


def classify(message: Incoming) -> Action:
    if not message.is_private:
        return Action.IGNORE
    if not message.has_media:
        return Action.HELP if message.text and _is_help_command(message.text) else Action.IGNORE
    if message.is_set_sticker:
        return Action.IGNORE
    if message.mime_type in _MIME_TYPES:
        return Action.CONVERT
    if message.file_name and message.file_name.lower().endswith(_EXTENSIONS):
        return Action.CONVERT
    return Action.UNSUPPORTED


def _is_help_command(text: str) -> bool:
    if not (words := text.split(maxsplit=1)):
        return False
    command = words[0].partition('@')[0]
    return command in _HELP_COMMANDS
