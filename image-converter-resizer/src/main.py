"""Image Converter & Resizer - Apify Actor.

Downloads the image URLs the user supplies, converts each one with Pillow
(format, quality, resize, metadata handling), stores the result in the default
key-value store and pushes one dataset item per input URL.

The Actor fetches only the URLs it is given. No crawling, no proxies, no logins.
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import io
import math
import os
import random
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from apify import Actor
from PIL import Image, ImageCms, ImageColor, ImageOps, UnidentifiedImageError, features

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

CHARGE_EVENT = 'result'
SYNTHETIC_DATASET_EVENT = 'apify-default-dataset-item'
USER_AGENT = 'ImageConverterResizer/0.1 (Apify Actor; python-httpx)'
PROGRESS_EVERY = 10
CHUNK_SIZE = 64 * 1024
MAX_REDIRECTS = 5
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}
MAX_BACKOFF_SECS = 8.0

# Defaults used when a field is missing (the platform fills the same values
# from .actor/input_schema.json; selftest.py checks that both agree).
DEFAULTS: dict[str, Any] = {
    'outputFormat': 'webp',
    'quality': 82,
    'resizeMode': 'none',
    'neverUpscale': True,
    'stripMetadata': True,
    'keepIccProfile': True,
    'backgroundColor': '#FFFFFF',
    'maxInputSizeMb': 25,
    'maxMegapixels': 60,
    'timeoutSecs': 30,
    'maxConcurrency': 8,
    'maxRetries': 2,
    'outputKeyPattern': '{index}-{name}.{ext}',
}

# Output format -> (Pillow format name, file extension, content type)
OUTPUT_FORMATS: dict[str, tuple[str, str, str]] = {
    'webp': ('WEBP', 'webp', 'image/webp'),
    'jpeg': ('JPEG', 'jpg', 'image/jpeg'),
    'png': ('PNG', 'png', 'image/png'),
    'avif': ('AVIF', 'avif', 'image/avif'),
}
RESIZE_MODES = ('none', 'fit', 'exact', 'cover')

# Largest side each encoder accepts.
MAX_OUTPUT_SIDE = {'webp': 16383, 'jpeg': 65535, 'png': 65535, 'avif': 65535}

# Only these decoders are ever tried. Everything else is "not a supported image".
BASE_INPUT_FORMATS = ['JPEG', 'MPO', 'PNG', 'WEBP', 'GIF', 'BMP', 'TIFF']
# "Animated" is reported only for formats where several frames mean an animation.
ANIMATION_FORMATS = {'GIF', 'WEBP', 'PNG', 'AVIF'}

KEY_PLACEHOLDERS = ('index', 'name', 'ext', 'format', 'hash', 'width', 'height')
KEY_MAX_LENGTH = 200
KEY_INVALID_CHARS = re.compile(r"[^a-zA-Z0-9!\-_.'()]")
RESERVED_KEY_PREFIXES = ('INPUT', '__', 'SDK_', 'CRAWLEE_', 'APIFY_')

# Working-memory model of one conversion (measured, see NOTES.md). Pillow keeps RGB and RGBA
# as 4 bytes per pixel; the estimate allows for one transformed copy (two with alpha) plus the
# encoder's own buffers, which depend on the output format and the output size.
DECODE_BYTES_PER_PIXEL = 8
DECODE_BYTES_PER_PIXEL_ALPHA = 12
ENCODE_BYTES_PER_PIXEL = {'jpeg': 4, 'png': 4, 'webp': 10, 'avif': 30}
BASELINE_MEMORY_MBYTES = 110  # interpreter, SDK and I/O buffers
MEMORY_SAFETY_RATIO = 0.9
DEFAULT_MEMORY_MBYTES = 1024  # assumed when the run's memory is unknown (local runs)
MAX_CONVERSION_THREADS = 4
AVIF_SPEED = 8  # 0 (slowest, smallest) .. 10 (fastest); 8 costs ~2.4x less CPU than 6 for ~9% larger files



def _use_single_malloc_arena() -> None:
    """Keep glibc from giving every conversion thread its own heap.

    With per-thread arenas, memory freed by one thread is not reused by the others, and the
    process grows to several times what the conversions need (measured: 1.3 GB instead of 0.47 GB
    for 12-megapixel AVIF output). Does nothing on systems without glibc.
    """
    try:
        m_arena_max = -8  # M_ARENA_MAX from <malloc.h>
        ctypes.CDLL('libc.so.6').mallopt(m_arena_max, 1)
    except (OSError, AttributeError):
        pass


_use_single_malloc_arena()

# Pillow's own decompression-bomb guard is replaced by the explicit
# maxMegapixels check done on the header, before any pixel data is decoded.
Image.MAX_IMAGE_PIXELS = None


class InputError(ValueError):
    """The Actor input is invalid; the run fails."""


class ItemError(Exception):
    """One image failed; the run continues."""


class TransientError(Exception):
    """A download attempt failed in a way that is worth retrying."""


# --------------------------------------------------------------------------- #
# Input
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Settings:
    """Validated Actor input."""

    urls: list[Any]
    output_format: str
    quality: int
    resize_mode: str
    width: int | None
    height: int | None
    never_upscale: bool
    strip_metadata: bool
    keep_icc_profile: bool
    background_rgb: tuple[int, int, int]
    max_input_bytes: int
    max_pixels: int
    timeout_secs: int
    max_concurrency: int
    max_retries: int
    key_pattern: str


def _opt(raw: dict[str, Any], name: str) -> Any:
    """Read one input field, falling back to its default. `None` counts as missing."""
    value = raw.get(name)
    if value is None:
        return DEFAULTS.get(name)
    return value


def _int_field(raw: dict[str, Any], name: str, minimum: int, maximum: int, *, optional: bool = False) -> int | None:
    value = _opt(raw, name)
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError(f'"{name}" must be a whole number between {minimum} and {maximum}, got {value!r}.')
    if not minimum <= value <= maximum:
        raise InputError(f'"{name}" must be between {minimum} and {maximum}, got {value}.')
    return value


def _bool_field(raw: dict[str, Any], name: str) -> bool:
    value = _opt(raw, name)
    if not isinstance(value, bool):
        raise InputError(f'"{name}" must be true or false, got {value!r}.')
    return value


def _choice_field(raw: dict[str, Any], name: str, choices: tuple[str, ...]) -> str:
    value = _opt(raw, name)
    if not isinstance(value, str) or value not in choices:
        raise InputError(f'"{name}" must be one of {", ".join(choices)}; got {value!r}.')
    return value


def avif_supported() -> bool:
    """True when the installed Pillow build can read and write AVIF."""
    return bool(features.check('avif'))


def validate_key_pattern(pattern: Any) -> str:
    """Check the output key pattern and return it."""
    if not isinstance(pattern, str) or not pattern.strip():
        raise InputError('"outputKeyPattern" must be a non-empty text.')
    pattern = pattern.strip()
    if len(pattern) > 150:
        raise InputError('"outputKeyPattern" must be at most 150 characters long.')
    placeholders = re.findall(r'\{([^{}]*)\}', pattern)
    for placeholder in placeholders:
        if placeholder not in KEY_PLACEHOLDERS:
            allowed = ', '.join('{' + p + '}' for p in KEY_PLACEHOLDERS)
            raise InputError(f'"outputKeyPattern" contains unknown placeholder {{{placeholder}}}. Allowed: {allowed}.')
    leftover = re.sub(r'\{[^{}]*\}', '', pattern)
    if '{' in leftover or '}' in leftover:
        raise InputError('"outputKeyPattern" contains an unmatched "{" or "}".')
    return pattern


def parse_input(raw: Any) -> Settings:
    """Validate the raw Actor input. Raises InputError with a message meant for the user."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise InputError('The input must be a JSON object.')

    urls = _opt(raw, 'imageUrls')
    if urls is None:
        raise InputError('"imageUrls" is required: give a list of image URLs.')
    if not isinstance(urls, list):
        raise InputError('"imageUrls" must be a list of URLs.')
    if not urls:
        raise InputError('"imageUrls" is empty: give at least one image URL.')

    output_format = _choice_field(raw, 'outputFormat', tuple(OUTPUT_FORMATS))
    if output_format == 'avif' and not avif_supported():
        raise InputError('AVIF output is not available: the installed Pillow build has no AVIF support.')

    resize_mode = _choice_field(raw, 'resizeMode', RESIZE_MODES)
    width = _int_field(raw, 'width', 1, 30000, optional=True)
    height = _int_field(raw, 'height', 1, 30000, optional=True)
    if resize_mode == 'fit' and width is None and height is None:
        raise InputError('Resize mode "fit" needs "width", "height" or both.')
    if resize_mode in ('exact', 'cover') and (width is None or height is None):
        raise InputError(f'Resize mode "{resize_mode}" needs both "width" and "height".')
    if resize_mode != 'none':
        side_limit = MAX_OUTPUT_SIDE[output_format]
        if max(width or 0, height or 0) > side_limit:
            raise InputError(f'{output_format.upper()} images can be at most {side_limit} pixels on a side.')

    colour = _opt(raw, 'backgroundColor')
    if not isinstance(colour, str):
        raise InputError('"backgroundColor" must be a colour such as "#FFFFFF" or "white".')
    try:
        background_rgb = tuple(ImageColor.getrgb(colour.strip())[:3])
    except ValueError as exc:
        raise InputError(f'"backgroundColor" is not a colour Pillow understands: {colour!r}.') from exc

    return Settings(
        urls=urls,
        output_format=output_format,
        quality=_int_field(raw, 'quality', 1, 100),  # type: ignore[arg-type]
        resize_mode=resize_mode,
        width=width,
        height=height,
        never_upscale=_bool_field(raw, 'neverUpscale'),
        strip_metadata=_bool_field(raw, 'stripMetadata'),
        keep_icc_profile=_bool_field(raw, 'keepIccProfile'),
        background_rgb=background_rgb,  # type: ignore[arg-type]
        max_input_bytes=_int_field(raw, 'maxInputSizeMb', 1, 500) * 1024 * 1024,  # type: ignore[operator]
        max_pixels=_int_field(raw, 'maxMegapixels', 1, 500) * 1_000_000,  # type: ignore[operator]
        timeout_secs=_int_field(raw, 'timeoutSecs', 1, 600),  # type: ignore[arg-type]
        max_concurrency=_int_field(raw, 'maxConcurrency', 1, 50),  # type: ignore[arg-type]
        max_retries=_int_field(raw, 'maxRetries', 0, 5),  # type: ignore[arg-type]
        key_pattern=validate_key_pattern(_opt(raw, 'outputKeyPattern')),
    )


def normalize_url(entry: Any) -> tuple[str, str | None]:
    """Return (url text for the dataset item, error message or None) for one input entry."""
    if isinstance(entry, dict) and isinstance(entry.get('url'), str):
        entry = entry['url']
    if not isinstance(entry, str):
        return str(entry), 'Not a URL: each entry of "imageUrls" must be a text URL.'
    url = entry.strip()
    if not url:
        return entry, 'Empty URL.'
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return url, 'Malformed URL.'
    if parts.scheme.lower() not in ('http', 'https'):
        return url, 'Unsupported URL: only http:// and https:// URLs are accepted.'
    if not host:
        return url, 'Malformed URL: no host name.'
    return url, None


# --------------------------------------------------------------------------- #
# Resize geometry
# --------------------------------------------------------------------------- #


def _round(value: float) -> int:
    return max(1, int(math.floor(value + 0.5)))


def plan_resize(
    src_w: int,
    src_h: int,
    mode: str,
    width: int | None,
    height: int | None,
    never_upscale: bool,
) -> tuple[tuple[int, int], tuple[float, float, float, float] | None]:
    """Work out the output size and, for "cover", the source box that is kept.

    Sizes refer to the upright image (after EXIF orientation is applied).
    Returns ((out_w, out_h), box) where box is in source pixels or None for the whole image.
    """
    if mode == 'none':
        return (src_w, src_h), None

    if mode == 'fit':
        scale = min(
            (width / src_w) if width else math.inf,
            (height / src_h) if height else math.inf,
        )
        if never_upscale:
            scale = min(scale, 1.0)
        if scale == 1.0:
            return (src_w, src_h), None
        return (_round(src_w * scale), _round(src_h * scale)), None

    assert width is not None and height is not None  # guaranteed by parse_input

    if mode == 'exact':
        if never_upscale:
            return (min(width, src_w), min(height, src_h)), None
        return (width, height), None

    if mode == 'cover':
        out_w, out_h = width, height
        scale = max(out_w / src_w, out_h / src_h)
        if scale > 1.0 and never_upscale:
            # Keep the requested aspect ratio, shrink the target so nothing is enlarged.
            out_w = min(src_w, _round(out_w / scale))
            out_h = min(src_h, _round(out_h / scale))
            scale = 1.0
        if scale == 1.0:
            # Pure crop: keep whole-pixel offsets so no resampling is needed.
            left, top = (src_w - out_w) // 2, (src_h - out_h) // 2
            return (out_w, out_h), (left, top, left + out_w, top + out_h)
        crop_w = min(src_w, out_w / scale)
        crop_h = min(src_h, out_h / scale)
        left = (src_w - crop_w) / 2
        top = (src_h - crop_h) / 2
        return (out_w, out_h), (left, top, left + crop_w, top + crop_h)

    raise ValueError(f'Unknown resize mode {mode!r}')


# --------------------------------------------------------------------------- #
# Conversion (runs in a worker thread)
# --------------------------------------------------------------------------- #


@dataclass
class Probe:
    """What the image header says, read without decoding pixel data."""

    format: str
    width: int
    height: int
    memory_bytes: int


@dataclass
class Converted:
    """Result of one successful conversion."""

    data: bytes
    input_format: str
    input_width: int
    input_height: int
    output_width: int
    output_height: int
    animated_input: bool


_INPUT_FORMATS: list[str] | None = None


def allowed_input_formats() -> list[str]:
    """Decoders that may be tried, limited to those this Pillow build really has."""
    global _INPUT_FORMATS  # noqa: PLW0603
    if _INPUT_FORMATS is None:
        Image.init()  # registers every bundled plugin; Image.open(formats=...) needs them loaded
        wanted = [*BASE_INPUT_FORMATS, 'AVIF'] if avif_supported() else list(BASE_INPUT_FORMATS)
        _INPUT_FORMATS = [name for name in wanted if name in Image.OPEN]
    return _INPUT_FORMATS


def _open_image(path: str) -> Image.Image:
    try:
        return Image.open(path, formats=allowed_input_formats())
    except UnidentifiedImageError:
        raise ItemError('Not a supported image: the file is not a readable JPEG, PNG, WebP, GIF, BMP, TIFF or AVIF.') from None
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
        raise ItemError(f'Could not read the image header: {_short(exc)}') from None


def _short(exc: BaseException) -> str:
    text = str(exc).strip().replace('\n', ' ') or type(exc).__name__
    return text[:200]


def _check_pixels(width: int, height: int, max_pixels: int) -> None:
    if width * height > max_pixels:
        megapixels = width * height / 1_000_000
        raise ItemError(
            f'Image is too large: {width}x{height} = {megapixels:.1f} megapixels, '
            f'the limit is {max_pixels / 1_000_000:g} megapixels.'
        )


def _draft_size(image: Image.Image, settings: Settings) -> tuple[int, int] | None:
    """For JPEG input that will be shrunk, the reduced size the decoder may produce directly.

    Returns the size to request with Image.draft() in stored (not upright) orientation, or None.
    """
    if image.format not in ('JPEG', 'MPO') or settings.resize_mode == 'none':
        return None
    stored_w, stored_h = image.size
    rotated = _exif_orientation(image) in (5, 6, 7, 8)
    up_w, up_h = (stored_h, stored_w) if rotated else (stored_w, stored_h)
    (out_w, out_h), box = plan_resize(
        up_w, up_h, settings.resize_mode, settings.width, settings.height, settings.never_upscale
    )
    box_w, box_h = (box[2] - box[0], box[3] - box[1]) if box else (up_w, up_h)
    # Keep twice the needed resolution so the final high-quality resample still has detail to work with.
    need_w = math.ceil(up_w * out_w / box_w * 2)
    need_h = math.ceil(up_h * out_h / box_h * 2)
    if need_w >= up_w or need_h >= up_h:
        return None
    return (need_h, need_w) if rotated else (need_w, need_h)


def _exif_orientation(image: Image.Image) -> int:
    try:
        value = image.getexif().get(0x0112, 1)
    except Exception:  # noqa: BLE001 - broken EXIF must not break the conversion
        return 1
    return value if isinstance(value, int) else 1


def probe_image(path: str, settings: Settings) -> Probe:
    """Read the header, enforce the pixel limit and estimate the memory needed. No pixel data is decoded."""
    image = _open_image(path)
    try:
        width, height = image.size
        fmt = image.format or 'UNKNOWN'
        if width < 1 or height < 1:
            raise ItemError('Image has no pixels.')
        _check_pixels(width, height, settings.max_pixels)

        decode_pixels = width * height
        upright = (width, height)
        if fmt in ('JPEG', 'MPO'):
            # JPEG keeps EXIF in the header, so this decodes nothing (see convert_image).
            if _exif_orientation(image) in (5, 6, 7, 8):
                upright = (height, width)
            draft = _draft_size(image, settings)
            if draft is not None:
                # The JPEG decoder can only scale by 1/2, 1/4 or 1/8.
                for scale in (8, 4, 2):
                    if math.ceil(width / scale) >= draft[0] and math.ceil(height / scale) >= draft[1]:
                        decode_pixels = math.ceil(width / scale) * math.ceil(height / scale)
                        break
        (out_w, out_h), _ = plan_resize(
            upright[0], upright[1], settings.resize_mode, settings.width, settings.height, settings.never_upscale
        )
        has_alpha = image.mode in ('RGBA', 'LA', 'PA', 'RGBa', 'La') or 'transparency' in image.info
        memory_bytes = (
            decode_pixels * (DECODE_BYTES_PER_PIXEL_ALPHA if has_alpha else DECODE_BYTES_PER_PIXEL)
            + out_w * out_h * ENCODE_BYTES_PER_PIXEL[settings.output_format]
        )
        return Probe(format=fmt, width=width, height=height, memory_bytes=memory_bytes)
    finally:
        image.close()


_SRGB_PROFILE_BYTES: bytes | None = None


def _srgb_profile_bytes() -> bytes:
    global _SRGB_PROFILE_BYTES  # noqa: PLW0603
    if _SRGB_PROFILE_BYTES is None:
        _SRGB_PROFILE_BYTES = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
    return _SRGB_PROFILE_BYTES


def _cmyk_to_rgb(image: Image.Image, icc: bytes | None) -> tuple[Image.Image, bytes | None]:
    """Convert CMYK to RGB. Uses the embedded ICC profile when there is one (result is sRGB)."""
    if icc:
        try:
            source = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            target = ImageCms.ImageCmsProfile(io.BytesIO(_srgb_profile_bytes()))
            converted = ImageCms.profileToProfile(image, source, target, outputMode='RGB')
            if converted is not None:
                return converted, _srgb_profile_bytes()
        except Exception:  # noqa: BLE001 - a broken profile falls back to the plain conversion
            pass
    # No usable profile: Pillow's plain CMYK -> RGB formula. A CMYK profile must not be attached to RGB data.
    return image.convert('RGB'), None


def _normalize_mode(image: Image.Image, output_format: str, icc: bytes | None) -> tuple[Image.Image, bytes | None]:
    """Bring the image to L, LA, RGB or RGBA. CMYK is kept for JPEG output and handled by the caller otherwise."""
    mode = image.mode
    if mode in ('RGB', 'RGBA', 'L', 'LA') or (mode == 'CMYK' and output_format == 'jpeg'):
        return image, icc
    if mode == 'P':
        return image.convert('RGBA' if 'transparency' in image.info else 'RGB'), icc
    if mode == 'PA':
        return image.convert('RGBA'), icc
    if mode == '1':
        return image.convert('L'), icc
    if mode.startswith('I;16') or mode == 'I':
        # 16-bit greyscale: scale to 8 bits (a plain convert() would clip instead).
        wide = image if mode == 'I' else image.convert('I')
        return wide.point(lambda value: value * (1 / 256)).convert('L'), icc
    if mode == 'La':
        return image.convert('LA'), icc
    if mode == 'RGBa':
        return image.convert('RGBA'), icc
    # RGBX, YCbCr, LAB, HSV, F and anything else Pillow can decode.
    return image.convert('RGB'), (icc if mode in ('RGBX', 'YCbCr') else None)


def _icc_fits_mode(icc: bytes, mode: str) -> bool:
    """True when the profile's colour space (bytes 16-19 of the ICC header) suits the image mode."""
    colour_space = icc[16:20] if len(icc) >= 20 else b''
    expected = {'RGB': b'RGB ', 'RGBA': b'RGB ', 'L': b'GRAY', 'LA': b'GRAY', 'CMYK': b'CMYK'}.get(mode)
    return expected is not None and colour_space == expected


def _resize(image: Image.Image, size: tuple[int, int], box: tuple[float, float, float, float] | None) -> Image.Image:
    """High-quality resample; alpha is premultiplied first so transparent edges do not bleed colour."""
    premultiplied = {'RGBA': 'RGBa', 'LA': 'La'}.get(image.mode)
    work = image.convert(premultiplied) if premultiplied else image
    work = work.resize(size, Image.Resampling.LANCZOS, box=box, reducing_gap=2.0)
    return work.convert(image.mode) if premultiplied else work


def _flatten(image: Image.Image, background_rgb: tuple[int, int, int]) -> Image.Image:
    """Put an image with alpha onto a solid background."""
    rgba = image if image.mode == 'RGBA' else image.convert('RGBA')
    canvas = Image.new('RGB', rgba.size, background_rgb)
    canvas.paste(rgba, mask=rgba.getchannel('A'))
    return canvas


def convert_image(path: str, settings: Settings) -> Converted:
    """Decode, orient, resize and encode one image file. Raises ItemError for anything image-related."""
    source = _open_image(path)
    image = source
    try:
        input_format = (image.format or 'unknown').lower()
        input_w, input_h = image.size
        _check_pixels(input_w, input_h, settings.max_pixels)
        animated = image.format in ANIMATION_FORMATS and bool(getattr(image, 'is_animated', False))
        if animated:
            image.seek(0)

        # For JPEG the EXIF block sits in the header, so reading it here decodes nothing. For other
        # formats (PNG in particular) reading EXIF can trigger a full decode, so it waits until
        # after load(), where a decoding error is reported instead of being swallowed.
        draft = _draft_size(image, settings)
        if draft is not None:
            image.draft(None, draft)
        try:
            image.load()
        except Exception as exc:  # noqa: BLE001 - every decoder failure becomes an item error
            raise ItemError(f'Corrupt or truncated image: {_short(exc)}') from None

        scale_x, scale_y = image.size[0] / input_w, image.size[1] / input_h
        rotated = _exif_orientation(image) in (5, 6, 7, 8)
        upright_w, upright_h = (input_h, input_w) if rotated else (input_w, input_h)
        if rotated:
            scale_x, scale_y = scale_y, scale_x
        try:
            # Always apply the EXIF orientation to the pixels, whether or not metadata is kept.
            ImageOps.exif_transpose(image, in_place=True)
        except Exception as exc:  # noqa: BLE001
            raise ItemError(f'Could not apply the EXIF orientation: {_short(exc)}') from None

        icc = image.info.get('icc_profile') if settings.keep_icc_profile else None
        if not isinstance(icc, bytes) or not icc:
            icc = None
        cmyk_icc = image.info.get('icc_profile') if image.mode == 'CMYK' else None
        exif_bytes: bytes | None = None
        xmp: bytes | None = None
        if not settings.strip_metadata:
            try:
                exif = image.getexif()
                exif_bytes = exif.tobytes() if len(exif) else None
            except Exception:  # noqa: BLE001 - unreadable EXIF is dropped rather than failing the image
                exif_bytes = None
            raw_xmp = image.info.get('xmp')
            xmp = raw_xmp if isinstance(raw_xmp, bytes) and raw_xmp else None

        fmt = settings.output_format
        if image.mode == 'CMYK' and fmt != 'jpeg':
            image, converted_icc = _cmyk_to_rgb(image, cmyk_icc if isinstance(cmyk_icc, bytes) else None)
            icc = converted_icc if settings.keep_icc_profile else None
        else:
            image, icc = _normalize_mode(image, fmt, icc)

        out_size, box = plan_resize(
            upright_w, upright_h, settings.resize_mode, settings.width, settings.height, settings.never_upscale
        )
        if max(out_size) > MAX_OUTPUT_SIDE[fmt]:
            raise ItemError(
                f'Output would be {out_size[0]}x{out_size[1]}; {fmt.upper()} allows at most '
                f'{MAX_OUTPUT_SIDE[fmt]} pixels on a side. Use a resize mode to make it smaller.'
            )
        if box is not None and (scale_x != 1.0 or scale_y != 1.0):
            box = (box[0] * scale_x, box[1] * scale_y, box[2] * scale_x, box[3] * scale_y)
        if box is not None and tuple(box) == (0, 0, image.size[0], image.size[1]):
            box = None
        if box is not None and all(isinstance(edge, int) for edge in box) and (
            (box[2] - box[0], box[3] - box[1]) == out_size
        ):
            image = image.crop(box)  # type: ignore[arg-type]
        elif box is not None or out_size != image.size:
            image = _resize(image, out_size, box)

        if fmt == 'jpeg':
            if image.mode in ('RGBA', 'LA'):
                image = _flatten(image, settings.background_rgb)
            elif image.mode not in ('RGB', 'L', 'CMYK'):
                image = image.convert('RGB')
        elif fmt in ('webp', 'avif'):
            if image.mode == 'L':
                image = image.convert('RGB')
            elif image.mode == 'LA':
                image = image.convert('RGBA')

        # Nothing from the source file may leak into the output implicitly:
        # some encoders pick up comments, profiles or EXIF from image.info.
        image.info = {}
        params: dict[str, Any] = {}
        # A profile is only written when it describes the colour space the pixels are now in
        # (for example, a greyscale profile is dropped when WebP output turned the image into RGB).
        if icc and _icc_fits_mode(icc, image.mode):
            params['icc_profile'] = icc
        if exif_bytes:
            params['exif'] = exif_bytes
        if fmt == 'jpeg':
            params.update(quality=settings.quality, optimize=True, progressive=True)
            if xmp:
                params['xmp'] = xmp
        elif fmt == 'webp':
            params.update(quality=settings.quality, method=4)
            if xmp:
                params['xmp'] = xmp
        elif fmt == 'avif':
            params.update(quality=settings.quality, speed=AVIF_SPEED)
            if xmp:
                params['xmp'] = xmp
        elif fmt == 'png':
            params.update(compress_level=6)

        buffer = io.BytesIO()
        try:
            image.save(buffer, OUTPUT_FORMATS[fmt][0], **params)
        except Exception as exc:  # noqa: BLE001
            raise ItemError(f'Could not encode the image as {fmt.upper()}: {_short(exc)}') from None

        return Converted(
            data=buffer.getvalue(),
            input_format=input_format,
            input_width=input_w,
            input_height=input_h,
            output_width=image.size[0],
            output_height=image.size[1],
            animated_input=animated,
        )
    except ItemError:
        raise
    except MemoryError:
        raise ItemError('Not enough memory to convert this image. Lower "maxMegapixels" or give the run more memory.') from None
    except Exception as exc:  # noqa: BLE001 - Pillow raises many exception types for broken files
        raise ItemError(f'Could not convert the image: {_short(exc)}') from None
    finally:
        source.close()


# --------------------------------------------------------------------------- #
# Download
# --------------------------------------------------------------------------- #


async def _download_once(client: httpx.AsyncClient, url: str, dest_path: str, settings: Settings) -> int:
    limit_mb = settings.max_input_bytes / (1024 * 1024)
    async with client.stream('GET', url) as response:
        status = response.status_code
        if status in RETRY_STATUSES:
            raise TransientError(f'HTTP {status}')
        if status < 200 or status >= 300:
            raise ItemError(f'HTTP {status}')
        declared = response.headers.get('content-length')
        if declared and declared.isdigit() and int(declared) > settings.max_input_bytes:
            raise ItemError(
                f'File is too large: {int(declared) / (1024 * 1024):.1f} MB, the limit is {limit_mb:g} MB.'
            )
        total = 0
        with open(dest_path, 'wb') as handle:
            async for chunk in response.aiter_bytes(CHUNK_SIZE):
                total += len(chunk)
                if total > settings.max_input_bytes:
                    raise ItemError(f'File is too large: more than {limit_mb:g} MB, download stopped.')
                handle.write(chunk)
        if total == 0:
            raise ItemError('Empty response body.')
        return total


async def download(client: httpx.AsyncClient, url: str, dest_path: str, settings: Settings) -> int:
    """Stream one URL to a file with a size cap, a total timeout per attempt and retries. Returns the byte count."""
    attempts = settings.max_retries + 1
    last_error = 'unknown error'
    for attempt in range(1, attempts + 1):
        try:
            async with asyncio.timeout(settings.timeout_secs):
                return await _download_once(client, url, dest_path, settings)
        except ItemError:
            raise
        except TransientError as exc:
            last_error = str(exc)
        except (TimeoutError, httpx.TimeoutException):
            last_error = f'Timed out after {settings.timeout_secs} s'
        except httpx.TooManyRedirects:
            raise ItemError(f'Too many redirects (more than {MAX_REDIRECTS}).') from None
        except (httpx.UnsupportedProtocol, httpx.InvalidURL) as exc:
            raise ItemError(f'Unsupported or malformed URL: {_short(exc)}') from None
        except httpx.DecodingError as exc:
            raise ItemError(f'Response could not be decoded: {_short(exc)}') from None
        except httpx.TransportError as exc:
            last_error = f'Network error: {_short(exc)}'
        except httpx.HTTPError as exc:
            raise ItemError(f'Download failed: {_short(exc)}') from None
        if attempt < attempts:
            await asyncio.sleep(min(MAX_BACKOFF_SECS, 0.5 * 2 ** (attempt - 1)) + random.uniform(0, 0.25))
    tries = 'attempt' if attempts == 1 else 'attempts'
    raise ItemError(f'{last_error} ({attempts} {tries}).')


# --------------------------------------------------------------------------- #
# Output keys
# --------------------------------------------------------------------------- #


def url_basename(url: str) -> str:
    """A safe file-name stem taken from the URL path."""
    path = unquote(urlsplit(url).path)
    stem = path.rstrip('/').rsplit('/', 1)[-1]
    if '.' in stem:
        stem = stem.rsplit('.', 1)[0]
    stem = re.sub(r'[^A-Za-z0-9_\-]+', '-', stem).strip('-_')
    return stem[:80] or 'image'


def make_key(
    pattern: str,
    *,
    index: int,
    url: str,
    output_format: str,
    width: int,
    height: int,
    used: set[str],
) -> str:
    """Build a unique key-value store key from the pattern."""
    ext = OUTPUT_FORMATS[output_format][1]
    values = {
        'index': f'{index:04d}',
        'name': url_basename(url),
        'ext': ext,
        'format': output_format,
        'hash': hashlib.sha1(url.encode('utf-8', 'replace')).hexdigest()[:10],  # noqa: S324 - not security
        'width': str(width),
        'height': str(height),
    }
    key = re.sub(r'\{([^{}]*)\}', lambda match: values[match.group(1)], pattern)
    key = KEY_INVALID_CHARS.sub('-', key).strip('-') or f'image-{index:04d}.{ext}'
    if key.upper().startswith(RESERVED_KEY_PREFIXES):
        key = f'img-{key}'
    key = _truncate_key(key, KEY_MAX_LENGTH)
    if key in used:
        stem, dot, suffix = key.rpartition('.')
        if not dot:
            stem, suffix = key, ''
        counter = index
        while True:
            tail = f'-{counter}' + (f'.{suffix}' if dot else '')
            candidate = _truncate_key(stem, KEY_MAX_LENGTH - len(tail)) + tail
            if candidate not in used:
                key = candidate
                break
            counter += 1
    used.add(key)
    return key


def _truncate_key(key: str, limit: int) -> str:
    if len(key) <= limit:
        return key
    stem, dot, suffix = key.rpartition('.')
    if dot and len(suffix) <= 5:
        return stem[: limit - len(suffix) - 1] + '.' + suffix
    return key[:limit]


# --------------------------------------------------------------------------- #
# Concurrency helpers
# --------------------------------------------------------------------------- #


class MemoryGate:
    """Limits the summed memory estimate of conversions that run at the same time."""

    def __init__(self, budget_bytes: int) -> None:
        self.budget = max(1, budget_bytes)
        self.used = 0
        self._condition = asyncio.Condition()

    async def acquire(self, cost: int) -> int:
        cost = max(1, min(cost, self.budget))  # a single image may always run on its own
        async with self._condition:
            while self.used + cost > self.budget:
                await self._condition.wait()
            self.used += cost
        return cost

    async def release(self, cost: int) -> None:
        async with self._condition:
            self.used -= cost
            self._condition.notify_all()


class ChargeGate:
    """Starts work on an image only while the user's charge limit still has room for its `result` event."""

    def __init__(self, charging_manager: Any) -> None:
        self._manager = charging_manager
        self._in_flight = 0
        self.stopped = False
        self._condition = asyncio.Condition()

    async def acquire(self) -> bool:
        async with self._condition:
            while True:
                if self.stopped:
                    return False
                remaining = self._manager.calculate_max_event_charge_count_within_limit(CHARGE_EVENT)
                if remaining is None or self._in_flight < remaining:
                    self._in_flight += 1
                    return True
                if self._in_flight == 0:
                    self.stopped = True
                    self._condition.notify_all()
                    return False
                await self._condition.wait()

    async def release(self, *, stop: bool = False) -> None:
        async with self._condition:
            self._in_flight -= 1
            if stop:
                self.stopped = True
            self._condition.notify_all()


def empty_item(url: str) -> dict[str, Any]:
    """A dataset item with every field present, so all rows have the same columns."""
    return {
        'url': url,
        'status': 'error',
        'error': None,
        'key': None,
        'output_url': None,
        'input_format': None,
        'output_format': None,
        'input_bytes': None,
        'output_bytes': None,
        'saved_percent': None,
        'input_width': None,
        'input_height': None,
        'output_width': None,
        'output_height': None,
        'animated_input': None,
    }


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #


class Run:
    """State shared by the workers of one Actor run."""

    def __init__(
        self,
        settings: Settings,
        store: Any,
        charging_manager: Any,
        temp_dir: str,
        delivered: dict[str, Any],
    ) -> None:
        self.settings = settings
        self.store = store
        self.manager = charging_manager
        self.pay_per_event = bool(charging_manager.get_pricing_info().is_pay_per_event)
        self.temp_dir = temp_dir
        self.total = len(settings.urls)
        # `delivered` maps the position of every input entry whose dataset item was already pushed to
        # its output key (None for a failed one). It is persisted by the SDK, so a run that the
        # platform restarts or migrates continues where it stopped instead of pushing and charging twice.
        self.delivered = delivered
        self.used_keys: set[str] = {key for key in delivered.values() if isinstance(key, str)}
        self.ok = len(self.used_keys)
        self.done = len(delivered)
        self.failed = self.done - self.ok
        self.resumed = self.done
        self.charged = 0
        self.limit_logged = False
        self.push_lock = asyncio.Lock()
        self.charge_gate = ChargeGate(charging_manager)
        # Memory the conversions may use together. On the platform the run's memory is known and an
        # image that cannot fit is refused with a clear error instead of crashing the whole run.
        known_memory = Actor.configuration.memory_mbytes
        usable = ((known_memory or DEFAULT_MEMORY_MBYTES) - BASELINE_MEMORY_MBYTES) * MEMORY_SAFETY_RATIO
        self.memory_budget = int(max(32, usable) * 1024 * 1024)
        self.memory_known = bool(known_memory)
        self.memory_gate = MemoryGate(self.memory_budget)
        self.pool = ThreadPoolExecutor(
            max_workers=min(settings.max_concurrency, MAX_CONVERSION_THREADS),
            thread_name_prefix='convert',
        )
        self.queue: asyncio.Queue[tuple[int, Any]] = asyncio.Queue()
        for position, entry in enumerate(settings.urls, start=1):
            if str(position) not in delivered:
                self.queue.put_nowait((position, entry))

    def _limit_reached(self) -> None:
        self.charge_gate.stopped = True
        if not self.limit_logged:
            self.limit_logged = True
            Actor.log.info(
                'Charge limit reached: the maximum cost set for this run does not allow more results. '
                'Stopping; images not yet delivered are skipped.'
            )

    async def push_ok(self, item: dict[str, Any]) -> bool:
        """Push a successful item and charge one `result` event. Returns False if the limit blocked the push."""
        async with self.push_lock:
            if not self.pay_per_event:
                await Actor.push_data(item)
                return True
            if (
                self.limit_logged
                or self.manager.is_event_charge_limit_reached(CHARGE_EVENT)
                or self.manager.compute_push_data_limit(1, CHARGE_EVENT, is_default_dataset=True) < 1
            ):
                self._limit_reached()
                return False
            result = await Actor.push_data(item, charged_event_name=CHARGE_EVENT)
            self.charged += result.charged_count
            if result.event_charge_limit_reached or result.charged_count < 1:
                self._limit_reached()
            return True

    async def push_error(self, item: dict[str, Any]) -> bool:
        """Push a failed item. No `result` event is charged for it."""
        async with self.push_lock:
            if self.pay_per_event and (
                self.limit_logged
                or self.manager.compute_push_data_limit(1, SYNTHETIC_DATASET_EVENT, is_default_dataset=False) < 1
            ):
                self._limit_reached()
                return False
            await Actor.push_data(item)
            return True

    async def _convert(self, path: str) -> Converted:
        loop = asyncio.get_running_loop()
        probe = await loop.run_in_executor(self.pool, probe_image, path, self.settings)
        if self.memory_known and probe.memory_bytes > self.memory_budget:
            megabyte = 1024 * 1024
            raise ItemError(
                f'Not enough memory for this image: converting {probe.width}x{probe.height} to '
                f'{self.settings.output_format.upper()} needs about {probe.memory_bytes // megabyte} MB, '
                f'this run can use about {self.memory_budget // megabyte} MB. '
                'Give the run more memory or use a resize mode.'
            )
        cost = await self.memory_gate.acquire(probe.memory_bytes)
        try:
            return await loop.run_in_executor(self.pool, convert_image, path, self.settings)
        finally:
            await self.memory_gate.release(cost)

    async def process(self, client: httpx.AsyncClient, position: int, entry: Any) -> None:
        url, problem = normalize_url(entry)
        item = empty_item(url)
        path = os.path.join(self.temp_dir, f'input-{position}')
        stored_key: str | None = None
        try:
            if problem:
                raise ItemError(problem)
            item['input_bytes'] = await download(client, url, path, self.settings)
            converted = await self._convert(path)
            fmt = self.settings.output_format
            key = make_key(
                self.settings.key_pattern,
                index=position,
                url=url,
                output_format=fmt,
                width=converted.output_width,
                height=converted.output_height,
                used=self.used_keys,
            )
            try:
                await self.store.set_value(key, converted.data, content_type=OUTPUT_FORMATS[fmt][2])
            except Exception as exc:  # noqa: BLE001
                self.used_keys.discard(key)
                raise ItemError(f'Could not store the converted image: {_short(exc)}') from None
            stored_key = key
            try:
                output_url = await self.store.get_public_url(key)
            except Exception as exc:  # noqa: BLE001 - the file is stored; a missing link must not fail the image
                Actor.log.warning(f'Could not get a public URL for {key}: {_short(exc)}')
                output_url = None
            output_bytes = len(converted.data)
            item.update(
                status='ok',
                key=key,
                output_url=output_url,
                input_format=converted.input_format,
                output_format=fmt,
                output_bytes=output_bytes,
                saved_percent=round((1 - output_bytes / item['input_bytes']) * 100, 2),
                input_width=converted.input_width,
                input_height=converted.input_height,
                output_width=converted.output_width,
                output_height=converted.output_height,
                animated_input=converted.animated_input,
            )
            del converted
        except ItemError as exc:
            item.update(status='error', error=str(exc))
        except Exception as exc:  # noqa: BLE001 - one bad image must never stop the run
            Actor.log.exception(f'Unexpected error for {url}')
            item.update(status='error', error=f'Unexpected error: {_short(exc)}')
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

        if item['status'] == 'ok':
            pushed = await self.push_ok(item)
            if not pushed and stored_key:
                # The result could not be delivered as a dataset item, so do not leave an unbilled file behind.
                try:
                    await self.store.delete_value(stored_key)
                except Exception:  # noqa: BLE001
                    Actor.log.warning(f'Could not remove undelivered record {stored_key}')
        else:
            pushed = await self.push_error(item)
            if pushed:
                Actor.log.warning(f'Failed: {url} - {item["error"]}')
        if not pushed:
            return

        self.delivered[str(position)] = item['key']
        self.done += 1
        if item['status'] == 'ok':
            self.ok += 1
        else:
            self.failed += 1
        if self.done % PROGRESS_EVERY == 0 or self.done == self.total:
            message = f'Processed {self.done}/{self.total} images ({self.ok} converted, {self.failed} failed)'
            Actor.log.info(message)
            try:
                await Actor.set_status_message(message)
            except Exception:  # noqa: BLE001 - a status message is not worth failing for
                pass

    async def worker(self, client: httpx.AsyncClient) -> None:
        while True:
            try:
                position, entry = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if not await self.charge_gate.acquire():
                return
            try:
                await self.process(client, position, entry)
            finally:
                await self.charge_gate.release()


async def main() -> None:
    """Actor entry point."""
    async with Actor:
        try:
            settings = parse_input(await Actor.get_input())
        except InputError as exc:
            Actor.log.error(f'Invalid input: {exc}')
            await Actor.fail(status_message=f'Invalid input: {exc}')
            return

        store = await Actor.open_key_value_store()
        manager = Actor.get_charging_manager()
        state = await Actor.use_state({'delivered': {}})
        delivered = state.get('delivered')
        if not isinstance(delivered, dict):
            delivered = state['delivered'] = {}
        temp_dir = tempfile.mkdtemp(prefix='image-converter-')
        run = Run(settings, store, manager, temp_dir, delivered)
        started = time.monotonic()
        if run.resumed:
            Actor.log.info(
                f'Resuming: {run.resumed} of {run.total} images were already delivered earlier in this run '
                f'({run.ok} converted, {run.failed} failed); they are not processed or charged again.'
            )
        Actor.log.info(
            f'Converting {run.total} image(s) to {settings.output_format.upper()} '
            f'(quality {settings.quality}, resize "{settings.resize_mode}", concurrency {settings.max_concurrency}, '
            f'pay-per-event {"on" if run.pay_per_event else "off"})'
        )

        timeout = httpx.Timeout(settings.timeout_secs)
        limits = httpx.Limits(max_connections=settings.max_concurrency, max_keepalive_connections=settings.max_concurrency)
        headers = {'User-Agent': USER_AGENT, 'Accept': 'image/*,*/*;q=0.5'}
        try:
            async with httpx.AsyncClient(
                follow_redirects=True,
                max_redirects=MAX_REDIRECTS,
                timeout=timeout,
                limits=limits,
                headers=headers,
                trust_env=False,  # never pick up proxy settings from the environment
            ) as client:
                workers = [
                    asyncio.create_task(run.worker(client))
                    for _ in range(min(settings.max_concurrency, run.queue.qsize()))
                ]
                await asyncio.gather(*workers)
        finally:
            run.pool.shutdown(wait=False, cancel_futures=True)
            shutil.rmtree(temp_dir, ignore_errors=True)

        elapsed = time.monotonic() - started
        skipped = run.total - run.done
        summary = (
            f'Finished: {run.ok} converted, {run.failed} failed'
            + (f', {skipped} not processed (charge limit reached)' if skipped else '')
            + f' in {elapsed:.1f} s'
        )
        if run.pay_per_event:
            summary += f'; charged {run.charged} "{CHARGE_EVENT}" event(s)'
        Actor.log.info(summary)

        if run.ok == 0 and run.failed > 0:
            await Actor.fail(status_message=f'No image could be converted. {summary}')
            return
        await Actor.exit(status_message=summary)
