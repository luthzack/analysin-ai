"""Read the `file` field of a multipart/form-data upload with a streaming byte limit.

FastAPI's `UploadFile` lets Starlette receive and spool the whole request body
before the route runs, so its size can only be checked afterwards. This reader
feeds the raw request stream into python-multipart's push parser instead and
stops as soon as a limit is exceeded:

- a declared `Content-Length` above `max_bytes + MULTIPART_OVERHEAD` is
  rejected before any body byte is read;
- the body actually received is counted chunk by chunk (also without, or with
  a lying, Content-Length) against the same bound;
- the `file` part's data is counted against `max_bytes` exactly.

Exceeding a limit raises ScreenshotTooLargeError (413). Exactly one part named
`file` is required; other fields are read and discarded (they count against
the body bound). The part's filename and Content-Type are ignored.
"""

from collections.abc import AsyncIterator, Mapping

from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header

from backend.core.errors import PayloadTooLargeError, UnsupportedMediaTypeError, ValidationError

FILE_FIELD = "file"
# Room for boundaries, part headers and small extra form fields.
MULTIPART_OVERHEAD = 64 * 1024


class ScreenshotTooLargeError(PayloadTooLargeError):
    code = "screenshot_too_large"


class InvalidUploadError(ValidationError):
    """The request is not a well-formed upload with exactly one `file` field."""

    code = "invalid_request"

    def __init__(self, message: str):
        super().__init__(message)
        self.details = [{"location": f"body.{FILE_FIELD}", "message": message}]


def _too_large(max_bytes: int) -> ScreenshotTooLargeError:
    return ScreenshotTooLargeError(f"The screenshot exceeds the size limit of {max_bytes} bytes")


class _FileFieldCollector:
    """python-multipart callbacks: keeps the data of the single `file` part."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.data: bytearray | None = None
        self.finished = False
        self._target: bytearray | None = None
        self._headers: dict[bytes, bytes] = {}
        self._field = bytearray()
        self._value = bytearray()

    def on_part_begin(self) -> None:
        self._headers = {}
        self._target = None

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._field += data[start:end]

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._value += data[start:end]

    def on_header_end(self) -> None:
        self._headers[bytes(self._field).lower()] = bytes(self._value)
        self._field.clear()
        self._value.clear()

    def on_headers_finished(self) -> None:
        disposition, options = parse_options_header(self._headers.get(b"content-disposition"))
        if disposition != b"form-data" or options.get(b"name") != FILE_FIELD.encode():
            return  # another field: read and discarded
        if self.data is not None:
            raise InvalidUploadError(f"Exactly one '{FILE_FIELD}' field is allowed")
        self.data = self._target = bytearray()

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._target is None:
            return
        self._target += data[start:end]
        if len(self._target) > self.max_bytes:
            raise _too_large(self.max_bytes)

    def on_part_end(self) -> None:
        self._target = None

    def on_end(self) -> None:
        self.finished = True

    def callbacks(self) -> dict:
        return {name: getattr(self, name) for name in (
            "on_part_begin", "on_part_data", "on_part_end", "on_header_field",
            "on_header_value", "on_header_end", "on_headers_finished", "on_end")}


async def read_file_field(headers: Mapping[str, str], stream: AsyncIterator[bytes], *,
                          max_bytes: int) -> bytes:
    """Return the bytes of the request's single `file` field (at most `max_bytes`)."""
    content_type, options = parse_options_header(headers.get("content-type"))
    if content_type != b"multipart/form-data":
        raise UnsupportedMediaTypeError("The request body must be multipart/form-data")
    boundary = options.get(b"boundary")
    if not boundary:
        raise InvalidUploadError("The multipart boundary is missing")

    body_limit = max_bytes + MULTIPART_OVERHEAD
    declared = headers.get("content-length")
    if declared is not None:
        try:
            declared_length = int(declared)
        except ValueError:
            raise InvalidUploadError("Invalid Content-Length header") from None
        if declared_length > body_limit:
            raise _too_large(max_bytes)

    collector = _FileFieldCollector(max_bytes)
    received = 0
    try:
        parser = MultipartParser(boundary, collector.callbacks())
        async for chunk in stream:
            received += len(chunk)
            if received > body_limit:
                raise _too_large(max_bytes)
            parser.write(chunk)
        parser.finalize()
    except FormParserError:
        raise InvalidUploadError("The multipart body is malformed") from None
    if not collector.finished:
        raise InvalidUploadError("The multipart body is incomplete")
    if collector.data is None:
        raise InvalidUploadError(f"The '{FILE_FIELD}' field is required")
    return bytes(collector.data)
