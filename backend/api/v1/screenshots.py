"""/api/v1/screenshots: upload a chart screenshot and read its metadata (T-SS1).

    POST /api/v1/screenshots              multipart/form-data, one field `file`
      201  stored now           {screenshot_id, media_type, width, height, size_bytes,
                                 created: true}   + Location header
      200  identical bytes already stored (same body, created: false)
      413  screenshot_too_large       415 unsupported_media_type
      422  invalid_image | invalid_request
      503  screenshot_storage_unavailable

    GET /api/v1/screenshots/{screenshot_id}
      200  {screenshot_id, media_type, width, height, size_bytes}
      404  screenshot_not_found       422 invalid_screenshot_id

Both require the service token (401/503 as for the job endpoints). Storage is
checked before the upload body is read, an id is validated before any
filesystem access, and responses never contain storage paths. Nothing here
analyses the image; see docs/SCREENSHOTS.md.
"""

from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from backend.api.auth import require_service_token
from backend.api.errors import ErrorResponse
from backend.core.config import Settings, get_settings
from backend.screenshots.multipart import FILE_FIELD, read_file_field
from backend.screenshots.storage import (
    InvalidScreenshotIdError,
    ScreenshotStore,
    StoredScreenshot,
    is_valid_screenshot_id,
    open_store,
)
from backend.screenshots.validation import validate_image

PATH = "/api/v1/screenshots"

MediaType = Literal["image/png", "image/jpeg", "image/webp"]

router = APIRouter(
    prefix="/screenshots",
    tags=["screenshots"],
    dependencies=[Depends(require_service_token)],
    responses={
        401: {"model": ErrorResponse, "description": "Missing or invalid bearer token"},
        422: {"model": ErrorResponse, "description": "Invalid request"},
        503: {"model": ErrorResponse,
              "description": "Service authentication or screenshot storage not available"},
    },
)


class ScreenshotInfo(BaseModel):
    screenshot_id: str
    media_type: MediaType
    width: int
    height: int
    size_bytes: int


class ScreenshotUpload(ScreenshotInfo):
    created: bool


_MULTIPART_BODY = {
    "requestBody": {
        "required": True,
        "content": {"multipart/form-data": {"schema": {
            "type": "object",
            "required": [FILE_FIELD],
            "properties": {FILE_FIELD: {"type": "string", "format": "binary",
                                        "description": "PNG, JPEG or WebP chart screenshot"}},
        }}},
    }
}


def _info(stored: StoredScreenshot) -> dict:
    return {"screenshot_id": stored.screenshot_id, "media_type": stored.media_type,
            "width": stored.width, "height": stored.height, "size_bytes": stored.size_bytes}


def _validate_and_store(store: ScreenshotStore, data: bytes, max_pixels: int) -> StoredScreenshot:
    return store.save(data, validate_image(data, max_pixels=max_pixels))


@router.post(
    "",
    status_code=201,
    response_model=ScreenshotUpload,
    openapi_extra=_MULTIPART_BODY,
    responses={
        200: {"model": ScreenshotUpload, "description": "Identical screenshot already stored"},
        413: {"model": ErrorResponse, "description": "screenshot_too_large"},
        415: {"model": ErrorResponse, "description": "unsupported_media_type"},
    },
)
async def upload_screenshot(
    request: Request,
    response: Response,
    settings: Settings = Depends(get_settings),
) -> ScreenshotUpload:
    store = open_store(settings.SCREENSHOT_STORAGE_DIR)  # fail closed before reading the body
    data = await read_file_field(request.headers, request.stream(),
                                 max_bytes=settings.SCREENSHOT_MAX_BYTES)
    stored = await run_in_threadpool(_validate_and_store, store, data,
                                     settings.SCREENSHOT_MAX_PIXELS)
    if stored.created:
        response.status_code = 201
        response.headers["Location"] = f"{PATH}/{stored.screenshot_id}"
    else:
        response.status_code = 200
    return ScreenshotUpload(**_info(stored), created=stored.created)


@router.get(
    "/{screenshot_id}",
    response_model=ScreenshotInfo,
    responses={404: {"model": ErrorResponse, "description": "screenshot_not_found"}},
)
def read_screenshot(screenshot_id: str,
                    settings: Settings = Depends(get_settings)) -> ScreenshotInfo:
    if not is_valid_screenshot_id(screenshot_id):
        raise InvalidScreenshotIdError("screenshot_id must be 64 lowercase hexadecimal characters")
    store = open_store(settings.SCREENSHOT_STORAGE_DIR)
    return ScreenshotInfo(**_info(store.get(screenshot_id)))
