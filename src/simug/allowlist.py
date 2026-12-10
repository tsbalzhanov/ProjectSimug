"""File-based allowlist of Telegram user IDs with live reload."""

import logging
import pathlib


_logger = logging.getLogger(__name__)

_Signature = tuple[int, int, int]


class Allowlist:
    """Allowlist backed by a file, re-read when its signature changes."""

    def __init__(self, path: pathlib.Path) -> None:
        self._path = path
        self._signature: _Signature | None = None
        self._ids: frozenset[int] = frozenset()
        self._unreadable = False

    def is_allowed(self, user_id: int) -> bool:
        self._refresh()
        return user_id in self._ids

    def _refresh(self) -> None:
        try:
            file_stat = self._path.stat()
            signature = (file_stat.st_ino, file_stat.st_size, file_stat.st_mtime_ns)
            if signature == self._signature:
                return
            text = self._path.read_text(encoding='utf-8-sig')  # tolerate a BOM
        except (OSError, UnicodeDecodeError) as error:
            self._signature = None
            self._ids = frozenset()
            if not self._unreadable:
                _logger.warning('allowlist %s unreadable (%s); allowing nobody', self._path, error)
                self._unreadable = True
            return
        if self._unreadable:
            _logger.info('allowlist %s readable again', self._path)
            self._unreadable = False
        self._signature = signature
        self._ids = parse_allowlist(text)
        _logger.info('allowlist loaded: %d user(s)', len(self._ids))


def parse_allowlist(text: str) -> frozenset[int]:
    """Parse one positive integer user ID per line; `#` starts a comment."""
    ids: set[int] = set()
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not (line := raw_line.split('#', 1)[0].strip()):
            continue
        if line.isascii() and line.isdecimal() and int(line) > 0:
            ids.add(int(line))
        else:
            _logger.warning('allowlist: ignoring malformed line %d: %r', line_number, raw_line)
    return frozenset(ids)
