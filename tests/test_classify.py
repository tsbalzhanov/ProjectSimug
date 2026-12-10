import pytest

from simug.classify import Action, Incoming, classify


def incoming(
    *,
    is_private: bool = True,
    text: str | None = None,
    has_media: bool = False,
    mime_type: str | None = None,
    file_name: str | None = None,
    is_set_sticker: bool = False,
) -> Incoming:
    return Incoming(
        is_private=is_private,
        text=text,
        has_media=has_media,
        mime_type=mime_type,
        file_name=file_name,
        is_set_sticker=is_set_sticker,
    )


@pytest.mark.parametrize(
    ('message', 'expected'),
    [
        (incoming(is_private=False, mime_type='video/webm'), Action.IGNORE),
        (incoming(is_private=False, text='/start'), Action.IGNORE),
        (incoming(text='/start'), Action.HELP),
        (incoming(text='/help'), Action.HELP),
        (incoming(text='hello'), Action.IGNORE),
        (incoming(has_media=True, mime_type='image/webp', is_set_sticker=True), Action.IGNORE),
        # webp delivered as sticker-without-set
        (incoming(has_media=True, mime_type='image/webp', is_set_sticker=False), Action.CONVERT),
        (incoming(has_media=True, mime_type='video/webm'), Action.CONVERT),
        (incoming(has_media=True, mime_type='application/octet-stream', file_name='Clip.WEBM'), Action.CONVERT),
        (incoming(has_media=True, mime_type='application/pdf', file_name='a.pdf'), Action.UNSUPPORTED),
        # photos/videos sent as media
        (incoming(has_media=True, mime_type='image/jpeg'), Action.UNSUPPORTED),
    ],
)
def test_classify(message: Incoming, expected: Action) -> None:
    assert classify(message) is expected


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('/start@SimugBot', Action.HELP),
        ('/help@SimugBot', Action.HELP),
        ('/start payload', Action.HELP),
        ('/help@SimugBot now', Action.HELP),
        ('/starting', Action.IGNORE),
        ('/helpme', Action.IGNORE),
        ('say /help', Action.IGNORE),
        ('', Action.IGNORE),
    ],
)
def test_classify_commands(text: str, expected: Action) -> None:
    assert classify(incoming(text=text)) is expected
