"""Validate uploaded screenshot bytes by decoding them with Pillow (T-SS1).

Only PNG, JPEG and WebP are accepted. The format is decided by the file's
signature (magic bytes) and confirmed by Pillow with only that one plugin
enabled; the filename and the client's Content-Type are never consulted.

Checks, in order:

1. Non-empty.
2. Signature is PNG, JPEG or WebP, else 415 `unsupported_media_type` (this
   covers GIF, TIFF, BMP, SVG, text and renamed files).
3. Pillow parses the header with that plugin only and reports the same format
   (e.g. a JPEG-signature MPO file is 415).
4. Width and height are positive and their product is at most the configured
   pixel limit, checked from the header *before* any pixel data is decoded.
   The effective limit is never above Pillow's Image.MAX_IMAGE_PIXELS, and
   Pillow's DecompressionBombError is also mapped to 422.
5. Single frame only (animated PNG/WebP is rejected: frames multiply decode cost).
6. `verify()` (structure and PNG chunk CRCs), then a fresh full `load()` of all
   pixel data, so truncated or corrupt images fail here rather than later.

Every Pillow object is opened in a `with` block and closed. Image content is
never logged or echoed in error messages.
"""

import struct
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from backend.core.errors import UnsupportedMediaTypeError, ValidationError


@dataclass(frozen=True)
class ImageFormat:
    pillow_format: str  # Image.format as reported by Pillow
    media_type: str
    extension: str


PNG = ImageFormat("PNG", "image/png", "png")
JPEG = ImageFormat("JPEG", "image/jpeg", "jpg")
WEBP = ImageFormat("WEBP", "image/webp", "webp")
FORMATS: tuple[ImageFormat, ...] = (PNG, JPEG, WEBP)
FORMAT_BY_EXTENSION: dict[str, ImageFormat] = {f.extension: f for f in FORMATS}

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"

# What Pillow's decoders raise on malformed input (besides DecompressionBombError).
_DECODE_ERRORS = (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError,
                  struct.error, IndexError, KeyError, TypeError, ZeroDivisionError)


class InvalidImageError(ValidationError):
    code = "invalid_image"

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.details = [{"field": "file", "reason": reason}]


class UnsupportedImageTypeError(UnsupportedMediaTypeError):
    code = "unsupported_media_type"


@dataclass(frozen=True)
class ImageInfo:
    format: ImageFormat
    width: int
    height: int


def sniff_format(data: bytes) -> ImageFormat | None:
    """The accepted format whose signature `data` starts with, or None."""
    if data.startswith(_PNG_SIGNATURE):
        return PNG
    if data.startswith(_JPEG_SIGNATURE):
        return JPEG
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return WEBP
    return None


def effective_max_pixels(max_pixels: int) -> int:
    """The configured limit, never above Pillow's own decompression-bomb threshold."""
    pillow_limit = Image.MAX_IMAGE_PIXELS
    return max_pixels if pillow_limit is None else min(max_pixels, int(pillow_limit))


def _check_header(image: Image.Image, fmt: ImageFormat, max_pixels: int) -> tuple[int, int]:
    if image.format != fmt.pillow_format:
        raise UnsupportedImageTypeError("Only PNG, JPEG and WebP images are accepted")
    width, height = image.size
    if width < 1 or height < 1:
        raise InvalidImageError("The image has no pixels", "empty_image")
    if width * height > effective_max_pixels(max_pixels):
        raise InvalidImageError(
            f"The image exceeds the pixel limit ({width} x {height} pixels; "
            f"at most {effective_max_pixels(max_pixels)} allowed)", "pixel_limit_exceeded")
    if getattr(image, "is_animated", False) or getattr(image, "n_frames", 1) != 1:
        raise InvalidImageError("Animated images are not accepted", "animated_image")
    return width, height


def validate_image(data: bytes, *, max_pixels: int) -> ImageInfo:
    """Return the decoded format and dimensions, or raise InvalidImageError (422) or
    UnsupportedImageTypeError (415)."""
    if not data:
        raise InvalidImageError("The uploaded file is empty", "empty_file")
    fmt = sniff_format(data)
    if fmt is None:
        raise UnsupportedImageTypeError("Only PNG, JPEG and WebP images are accepted")
    try:
        with Image.open(BytesIO(data), formats=[fmt.pillow_format]) as image:
            width, height = _check_header(image, fmt, max_pixels)
            image.verify()
        # verify() leaves the image unusable; decode every pixel from a fresh parse.
        with Image.open(BytesIO(data), formats=[fmt.pillow_format]) as image:
            if _check_header(image, fmt, max_pixels) != (width, height):
                raise InvalidImageError("The image could not be decoded", "decode_failed")
            image.load()
    except Image.DecompressionBombError:
        raise InvalidImageError("The image exceeds the pixel limit",
                                "pixel_limit_exceeded") from None
    except _DECODE_ERRORS:
        raise InvalidImageError("The image is truncated or malformed and could not be decoded",
                                "decode_failed") from None
    return ImageInfo(fmt, width, height)


def read_stored_header(path: Path, fmt: ImageFormat) -> tuple[int, int]:
    """Dimensions of an already validated, stored screenshot (header only)."""
    with Image.open(path, formats=[fmt.pillow_format]) as image:
        if image.format != fmt.pillow_format:
            raise OSError("stored screenshot has an unexpected format")
        return image.size
