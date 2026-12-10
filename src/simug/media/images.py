import contextlib
import pathlib
import warnings
from collections.abc import Generator

import PIL.Image

from simug.media.errors import ConversionError
from simug.progress import IMAGE_TOO_ELONGATED_REASON, IMAGE_TOO_LARGE_REASON, MB


MAX_PHOTO_BYTES = 10 * MB  # Telegram accepts a photo of exactly 10 MB and refuses one byte more
MAX_PHOTO_DIMENSION_SUM = 10_000
MAX_PHOTO_ASPECT = 20
# A decoded RGBA image costs 4 bytes per pixel; 64 MP (~244 MB) is what a 1-2 GB server
# can afford for one static image, with room for the white background and the JPEG.
MAX_DECODED_PIXELS = 64_000_000
_QUALITIES = (90, 80, 70, 60)


def webp_to_photo(source: pathlib.Path, destination: pathlib.Path) -> pathlib.Path:
    """Convert a static webp into a JPEG that satisfies Telegram's photo limits."""
    image = _open_flat(source)
    if max(image.size) / min(image.size) > MAX_PHOTO_ASPECT:
        raise ConversionError(IMAGE_TOO_ELONGATED_REASON)
    if sum(image.size) > MAX_PHOTO_DIMENSION_SUM:
        image = _scaled(image, MAX_PHOTO_DIMENSION_SUM / sum(image.size))
    while True:
        for quality in _QUALITIES:
            image.save(destination, 'JPEG', quality=quality)
            if destination.stat().st_size <= MAX_PHOTO_BYTES:
                return destination
        image = _scaled(image, 0.75)


def _open_flat(source: pathlib.Path) -> PIL.Image.Image:
    """Decode a static image (bounded by MAX_DECODED_PIXELS) into RGB on white."""
    with _too_large_guard():
        opened = PIL.Image.open(source)
        try:
            width, height = opened.size
            if width * height > MAX_DECODED_PIXELS:  # header only: nothing decoded yet
                raise ConversionError(IMAGE_TOO_LARGE_REASON)
            opened.load()
            flat = _flatten_on_white(opened)
        except BaseException:
            opened.close()
            raise
    if flat is not opened:
        opened.close()  # free the decoded original before resizing and encoding
    return flat


@contextlib.contextmanager
def _too_large_guard() -> Generator[None]:
    """Turn Pillow's decompression-bomb warning and error into ConversionError(IMAGE_TOO_LARGE_REASON)."""
    with warnings.catch_warnings():
        warnings.simplefilter('error', PIL.Image.DecompressionBombWarning)
        try:
            yield
        except PIL.Image.DecompressionBombWarning, PIL.Image.DecompressionBombError:
            raise ConversionError(IMAGE_TOO_LARGE_REASON) from None


def _flatten_on_white(image: PIL.Image.Image) -> PIL.Image.Image:
    """Return an RGB version of `image`: `image` itself if already RGB, otherwise a new image.

    Avoids full-size intermediate copies: RGBA/LA are pasted straight onto the background
    using their own alpha as the mask.
    """
    if image.mode == 'RGB':
        return image
    background = PIL.Image.new('RGB', image.size, (255, 255, 255))
    if image.mode in ('RGBA', 'LA'):
        background.paste(image, mask=image)
    elif image.mode in ('P', 'PA'):
        rgba = image.convert('RGBA')
        background.paste(rgba, mask=rgba)
        del rgba
    else:
        background = image.convert('RGB')
    return background


def _scaled(image: PIL.Image.Image, factor: float) -> PIL.Image.Image:
    size = (max(1, int(image.width * factor)), max(1, int(image.height * factor)))
    return image.resize(size, PIL.Image.Resampling.LANCZOS)
