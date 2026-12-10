import pathlib

import PIL.Image
import pytest

from simug.media import images
from simug.media.errors import ConversionError
from simug.media.images import MAX_PHOTO_BYTES, webp_to_photo
from simug.progress import IMAGE_TOO_ELONGATED_REASON, IMAGE_TOO_LARGE_REASON


def _red(image: PIL.Image.Image, xy: tuple[int, int]) -> int:
    pixel = image.getpixel(xy)
    assert isinstance(pixel, tuple)
    return int(pixel[0])


def test_photo_is_jpeg_and_flattens_transparency_on_white(
    transparent_webp: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    output = webp_to_photo(transparent_webp, tmp_path / 'o.jpg')
    image = PIL.Image.open(output)
    assert image.format == 'JPEG' and image.size == (64, 48)
    assert _red(image, (2, 2)) > 245


def test_photo_downscaled_to_dimension_limit(tmp_path: pathlib.Path) -> None:
    source = tmp_path / 'big.webp'
    PIL.Image.new('RGB', (9000, 3000), 'red').save(source, 'WEBP')
    width, height = PIL.Image.open(webp_to_photo(source, tmp_path / 'o.jpg')).size
    assert width + height <= 10_000 and abs(width / height - 3) < 0.01


def test_photo_too_elongated(tmp_path: pathlib.Path) -> None:
    source = tmp_path / 'strip.webp'
    PIL.Image.new('RGB', (2100, 100)).save(source, 'WEBP')
    with pytest.raises(ConversionError, match=f'^{IMAGE_TOO_ELONGATED_REASON}$'):
        webp_to_photo(source, tmp_path / 'o.jpg')


def test_photo_fits_byte_limit(tmp_path: pathlib.Path) -> None:
    source = tmp_path / 'noise.webp'
    PIL.Image.effect_noise((4800, 4800), 128).convert('RGB').save(source, 'WEBP', lossless=True)
    assert webp_to_photo(source, tmp_path / 'o.jpg').stat().st_size <= MAX_PHOTO_BYTES


@pytest.mark.parametrize(('size', 'qualities'), [(MAX_PHOTO_BYTES, [90]), (MAX_PHOTO_BYTES + 1, [90, 80])])
def test_photo_byte_limit_is_inclusive(
    static_webp: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, size: int, qualities: list[int]
) -> None:
    saved: list[int] = []

    def fake_save(image: PIL.Image.Image, destination: pathlib.Path, image_format: str, *, quality: int) -> None:
        saved.append(quality)
        # Only the first attempt is oversized, so a refused size steps down exactly once.
        destination.write_bytes(bytes(size if len(saved) == 1 else 1))

    monkeypatch.setattr(PIL.Image.Image, 'save', fake_save)
    webp_to_photo(static_webp, tmp_path / 'o.jpg')
    assert saved == qualities


def test_photo_over_pixel_cap_is_too_large(
    static_webp: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(images, 'MAX_DECODED_PIXELS', 64 * 48 - 1)  # fixture is 64x48
    with pytest.raises(ConversionError, match=f'^{IMAGE_TOO_LARGE_REASON}$'):
        webp_to_photo(static_webp, tmp_path / 'o.jpg')
    assert not (tmp_path / 'o.jpg').exists()


def test_photo_at_pixel_cap_converts(
    static_webp: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(images, 'MAX_DECODED_PIXELS', 64 * 48)
    assert webp_to_photo(static_webp, tmp_path / 'o.jpg').exists()


def test_photo_flattens_la_and_palette_with_transparency(tmp_path: pathlib.Path) -> None:
    for mode in ('LA', 'P'):
        source = tmp_path / f'{mode}.png'
        image = PIL.Image.new('RGBA', (8, 8), (0, 0, 0, 0)).convert(mode)
        image.save(source)
        output = webp_to_photo(source, tmp_path / f'{mode}.jpg')
        assert _red(PIL.Image.open(output), (1, 1)) > 245


@pytest.mark.parametrize('limit', [2000, 1000])  # 3072 px: Pillow warns (>limit) / errors (>2x)
def test_decompression_bomb_is_too_large(
    static_webp: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    monkeypatch.setattr(PIL.Image, 'MAX_IMAGE_PIXELS', limit)
    with pytest.raises(ConversionError, match=f'^{IMAGE_TOO_LARGE_REASON}$'):
        webp_to_photo(static_webp, tmp_path / 'o.jpg')
