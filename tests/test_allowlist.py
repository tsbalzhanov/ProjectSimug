import logging
import os
import pathlib

import pytest

from simug.allowlist import Allowlist, parse_allowlist


def bump_mtime(path: pathlib.Path) -> None:
    mtime = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(mtime, mtime))


def test_missing_file_allows_nobody(tmp_path: pathlib.Path) -> None:
    assert not Allowlist(tmp_path / 'allowlist.txt').is_allowed(123)


def test_picks_up_in_place_edit(tmp_path: pathlib.Path) -> None:
    path = tmp_path / 'allowlist.txt'
    path.write_text('1\n')
    allowlist = Allowlist(path)
    assert allowlist.is_allowed(1) and not allowlist.is_allowed(2)
    path.write_text('1\n2\n')
    bump_mtime(path)
    assert allowlist.is_allowed(2)


def test_picks_up_a_size_change_with_the_same_mtime(tmp_path: pathlib.Path) -> None:
    path = tmp_path / 'allowlist.txt'
    path.write_text('1\n')
    allowlist = Allowlist(path)
    assert allowlist.is_allowed(1)
    mtime = path.stat().st_mtime_ns
    path.write_text('1\n22\n')
    os.utime(path, ns=(mtime, mtime))  # coarse mtime resolution can leave it unchanged after an edit
    assert allowlist.is_allowed(22)


def test_picks_up_replace_by_rename(tmp_path: pathlib.Path) -> None:
    path = tmp_path / 'allowlist.txt'
    path.write_text('1\n')
    allowlist = Allowlist(path)
    assert allowlist.is_allowed(1)
    replacement = tmp_path / 'new'
    replacement.write_text('2\n')
    replacement.replace(path)
    assert allowlist.is_allowed(2) and not allowlist.is_allowed(1)


def test_deleted_file_fails_closed(tmp_path: pathlib.Path) -> None:
    path = tmp_path / 'allowlist.txt'
    path.write_text('1\n')
    allowlist = Allowlist(path)
    assert allowlist.is_allowed(1)
    path.unlink()
    assert not allowlist.is_allowed(1)


def test_readable_again_after_deletion(tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / 'allowlist.txt'
    path.write_text('1\n')
    allowlist = Allowlist(path)
    assert allowlist.is_allowed(1)
    path.unlink()
    with caplog.at_level(logging.INFO):
        assert not allowlist.is_allowed(1) and not allowlist.is_allowed(1)
        assert caplog.text.count('unreadable') == 1  # warned once, not on every check
        assert 'readable again' not in caplog.text
        path.write_text('2\n')
        assert allowlist.is_allowed(2) and not allowlist.is_allowed(1)
    assert 'readable again' in caplog.text


def test_utf8_bom_does_not_break_first_line(tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / 'allowlist.txt'
    path.write_bytes(b'\xef\xbb\xbf123 # me\n456\n')  # as saved by some Windows editors
    allowlist = Allowlist(path)
    assert allowlist.is_allowed(123) and allowlist.is_allowed(456)
    assert 'malformed' not in caplog.text


def test_parse_ids_comments_blanks_and_bad_lines(caplog: pytest.LogCaptureFixture) -> None:
    text = '123  # me\n\n# header\n456\nabc\n-7\n 789 \n\u0661\u0662\u0663\n0\n'  # Arabic-Indic 123
    assert parse_allowlist(text) == frozenset({123, 456, 789})
    assert all(f'line {number}' in caplog.text for number in (5, 6, 8, 9))  # non-ASCII digits and 0 too
