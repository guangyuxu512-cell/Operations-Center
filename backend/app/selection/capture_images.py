"""Fetch, verify, and store source images within the listing size limit."""

from contextlib import suppress
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from io import BytesIO
from ipaddress import ip_address
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
from tempfile import NamedTemporaryFile
from time import monotonic
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, HTTPException as ApiError, Request
from fastapi.responses import FileResponse
from PIL import Image, ImageOps, UnidentifiedImageError


IMAGE_LIMIT = 1_000_000
SOURCE_LIMIT = 24_000_000
PIXEL_LIMIT = 24_000_000
MIN_RESIZE_SIDE = 600
SOURCE_DOMAIN = 'ecombdimg.com'
MEDIA_ROUTE = '/api/v1/collection/images'
STORAGE_MARKER = '.operations-capture-images-v1'
FORMATS = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp', 'GIF': 'gif'}
MIME_TYPES = {'jpg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp', 'gif': 'image/gif'}
STORAGE_ERRORS = {'COLLECTION_IMAGE_STORAGE_UNAVAILABLE', 'COLLECTION_IMAGE_STORAGE_FULL'}
ASSET_NAME = re.compile(r'[0-9a-f]{64}\.(?:jpg|png|webp|gif)')
TLS = ssl.create_default_context()
router = APIRouter(tags=['collection-images'])


class ImageProcessingError(Exception):
    def __init__(self, code: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def image_slots(product):
    """Yield image positions exactly as provided by the collector."""
    for key in ('mainImages', 'detailImages'):
        for index, _ in enumerate(product[key]):
            yield product[key], index
    for sku in product['skus']:
        if sku.get('image'):
            yield sku, 'image'
        for spec in sku['specs']:
            if spec.get('image'):
                yield spec, 'image'


def download_image(url: str) -> bytes:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if (parsed.scheme != 'https' or not host or not host.endswith('.' + SOURCE_DOMAIN)
                or parsed.username or parsed.password or parsed.port not in (None, 443)
                or parsed.fragment):
            raise ImageProcessingError('COLLECTION_IMAGE_SOURCE_UNSUPPORTED')
        path = urlunsplit(('', '', parsed.path or '/', parsed.query, ''))
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ip_address(record[4][0]).is_global for record in addresses):
            raise ImageProcessingError('COLLECTION_IMAGE_SOURCE_UNSUPPORTED')
        connection = HTTPConnection(host, 443, timeout=5)
        deadline = monotonic() + 20
        try:
            address = min(addresses, key=lambda item: item[0] != socket.AF_INET)[4][0]
            with socket.create_connection((address, 443), timeout=5) as tcp:
                with TLS.wrap_socket(tcp, server_hostname=host) as tls:
                    connection.sock = tls
                    connection.request('GET', path, headers={'Accept': 'image/*', 'Accept-Encoding': 'identity'})
                    with connection.getresponse() as response:
                        if response.status != 200:
                            raise ImageProcessingError('COLLECTION_IMAGE_DOWNLOAD_FAILED',
                                                       retryable=response.status in (408, 429) or response.status >= 500)
                        length = response.getheader('Content-Length')
                        if length is not None and (not length.isdecimal() or int(length) > SOURCE_LIMIT):
                            raise ImageProcessingError('COLLECTION_IMAGE_TOO_LARGE')
                        data = bytearray()
                        while (chunk := response.read(64 * 1024)):
                            data.extend(chunk)
                            if len(data) > SOURCE_LIMIT:
                                raise ImageProcessingError('COLLECTION_IMAGE_TOO_LARGE')
                            if monotonic() >= deadline:
                                raise ImageProcessingError('COLLECTION_IMAGE_DOWNLOAD_FAILED', retryable=True)
                        if length is not None and len(data) != int(length):
                            raise ImageProcessingError('COLLECTION_IMAGE_DOWNLOAD_FAILED', retryable=True)
                        return bytes(data)
        finally:
            connection.close()
    except (OSError, HTTPException, UnicodeError, ValueError):
        raise ImageProcessingError('COLLECTION_IMAGE_DOWNLOAD_FAILED', retryable=True) from None


def prepare_image(data: bytes) -> tuple[bytes, str]:
    try:
        with Image.open(BytesIO(data), formats=list(FORMATS)) as image:
            image_format = image.format
            if image.width * image.height > PIXEL_LIMIT:
                raise ImageProcessingError('COLLECTION_IMAGE_TOO_LARGE')
            image.verify()
        with Image.open(BytesIO(data), formats=list(FORMATS)) as image:
            frames = getattr(image, 'n_frames', 1)
            if frames > 1:
                if frames > 120 or frames * image.width * image.height > PIXEL_LIMIT or len(data) >= IMAGE_LIMIT:
                    raise ImageProcessingError('COLLECTION_IMAGE_ANIMATION_TOO_LARGE')
                for frame in range(frames):
                    image.seek(frame)
                    image.load()
                return data, FORMATS[image_format]
            image.load()
            if len(data) < IMAGE_LIMIT:
                return data, FORMATS[image_format]
            picture = ImageOps.exif_transpose(image)
            transparent = picture.has_transparency_data
            picture = picture.convert('RGBA' if transparent else 'RGB')
            floor = tuple(min(side, MIN_RESIZE_SIDE) for side in picture.size)
            target_format = 'PNG' if transparent else 'JPEG'
            options = ({'compress_level': 6},) if transparent else (
                {'quality': 88, 'optimize': True}, {'quality': 74, 'optimize': True},
                {'quality': 60, 'optimize': True},
            )
            for _ in range(12):
                for settings in options:
                    output = BytesIO()
                    picture.save(output, format=target_format, **settings)
                    if output.tell() < IMAGE_LIMIT:
                        return output.getvalue(), FORMATS[target_format]
                factor = max(.76, *(minimum / side for minimum, side in zip(floor, picture.size)))
                size = tuple(max(minimum, int(side * factor)) for minimum, side in zip(floor, picture.size))
                if size == picture.size:
                    break
                picture = picture.resize(size, Image.Resampling.LANCZOS)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        raise ImageProcessingError('COLLECTION_IMAGE_INVALID') from None
    raise ImageProcessingError('COLLECTION_IMAGE_SIZE_CONFLICT')


class CaptureImageStorage:
    def __init__(self, root: Path, public_base: str, *, local_schema: bool = False, min_free_bytes: int = 0):
        parsed = urlsplit(public_base)
        if (len(public_base) > 512 or parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or not parsed.path.endswith(MEDIA_ROUTE)):
            raise ValueError('采集图片公开地址配置无效')
        if min_free_bytes < 0:
            raise ValueError('采集图片存储预留空间值无效')
        self.root = root.absolute()
        self.require_mount = not local_schema
        self.public_base = public_base
        self.min_free_bytes = min_free_bytes

    def require_ready(self, *, writable=False):
        try:
            if self.root.is_dir() and (not self.require_mount or self.root.is_mount()):
                with (self.root / STORAGE_MARKER).open('rb') as marker:
                    if marker.read(64) == b'operations-capture-images-v1\n' and (
                            not writable or os.access(self.root, os.W_OK)):
                        return
        except OSError:
            pass
        raise ImageProcessingError('COLLECTION_IMAGE_STORAGE_UNAVAILABLE', retryable=True)

    def locate(self, name: str) -> Path | None:
        if not ASSET_NAME.fullmatch(name):
            return None
        self.require_ready()
        return self._locate(name)

    def _locate(self, name: str) -> Path | None:
        target = self.root / name[:2] / name
        if target.parent.is_symlink() or target.is_symlink() or not target.is_file():
            return None
        if not 0 < target.stat().st_size < IMAGE_LIMIT:
            return None
        return target

    def put(self, contents: bytes, extension: str) -> str:
        if extension not in MIME_TYPES or not 0 < len(contents) < IMAGE_LIMIT:
            raise ImageProcessingError('COLLECTION_IMAGE_TOO_LARGE')
        self.require_ready(writable=True)
        name = f'{sha256(contents).hexdigest()}.{extension}'
        target = self.root / name[:2] / name
        temporary = None
        try:
            target.parent.mkdir(exist_ok=True)
            if target.parent.is_symlink():
                raise OSError('unsafe image subdirectory')
            existing = self._locate(name)
            if existing is None or existing.read_bytes() != contents:
                if shutil.disk_usage(self.root).free < self.min_free_bytes + len(contents):
                    raise ImageProcessingError('COLLECTION_IMAGE_STORAGE_FULL', retryable=True)
                with NamedTemporaryFile(dir=target.parent, delete=False) as pending:
                    temporary = Path(pending.name)
                    pending.write(contents)
                    pending.flush()
                    os.fsync(pending.fileno())
                os.replace(temporary, target)
            return f'{self.public_base}/{name}'
        except OSError:
            raise ImageProcessingError('COLLECTION_IMAGE_STORAGE_UNAVAILABLE', retryable=True) from None
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)


@router.get(MEDIA_ROUTE + '/{name}', response_class=FileResponse)
@router.head(MEDIA_ROUTE + '/{name}', response_class=FileResponse)
def get_image(name: str, request: Request):
    storage = request.app.state.capture_image_storage
    try:
        target = storage.locate(name) if storage else None
    except (OSError, ImageProcessingError):
        raise ApiError(503, '采集图片暂不可用') from None
    if target is None:
        raise ApiError(404, '找不到采集图片')
    return FileResponse(target, media_type=MIME_TYPES[target.suffix[1:]], headers={
        'Cache-Control': 'public, max-age=31536000, immutable',
        'X-Content-Type-Options': 'nosniff',
    })
