import { callBackend, proxyError, TIMEOUTS } from "@/lib/server/analysin-api";
import { MAX_SCREENSHOT_BYTES, sniffImageType } from "@/lib/validation";

/** Room for multipart boundaries and part headers on top of the file itself. */
const MULTIPART_OVERHEAD = 64 * 1024;

const EXTENSIONS = { "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp" } as const;

/**
 * POST /api/screenshots -> POST /api/v1/screenshots
 *
 * Expects multipart/form-data with exactly one file in the field `file`
 * (PNG, JPEG or WebP, at most 16 MiB). The file is checked by its bytes and
 * forwarded in a new FormData; nothing else from the browser's request is sent.
 */
export async function POST(request: Request): Promise<Response> {
  const contentType = request.headers.get("content-type") ?? "";
  if (!contentType.toLowerCase().startsWith("multipart/form-data")) {
    return proxyError(415, "unsupported_media_type", "Send the screenshot as multipart/form-data.");
  }

  const declaredLength = Number(request.headers.get("content-length"));
  if (Number.isFinite(declaredLength) && declaredLength > MAX_SCREENSHOT_BYTES + MULTIPART_OVERHEAD) {
    return proxyError(413, "screenshot_too_large", "The screenshot is larger than 16 MiB.");
  }

  let form: FormData;
  try {
    form = await request.formData();
  } catch {
    return proxyError(422, "invalid_request", "The multipart body could not be read.");
  }

  const files = form.getAll("file");
  const file = files[0];
  if (files.length !== 1 || !(file instanceof File)) {
    return proxyError(422, "invalid_request", "Request validation failed", [
      { location: "body.file", message: "Exactly one file in the field 'file' is required" },
    ]);
  }
  if (file.size === 0) {
    return proxyError(422, "invalid_image", "The screenshot file is empty.");
  }
  if (file.size > MAX_SCREENSHOT_BYTES) {
    return proxyError(413, "screenshot_too_large", "The screenshot is larger than 16 MiB.");
  }

  const mediaType = sniffImageType(new Uint8Array(await file.slice(0, 12).arrayBuffer()));
  if (!mediaType) {
    return proxyError(415, "unsupported_media_type", "Only PNG, JPEG and WebP screenshots are accepted.");
  }

  // Rebuilt: only the file, with a neutral name and the sniffed type.
  const forward = new FormData();
  forward.append("file", file.slice(0, file.size, mediaType), `screenshot.${EXTENSIONS[mediaType]}`);

  return callBackend({
    method: "POST",
    path: "/api/v1/screenshots",
    label: "POST /api/v1/screenshots",
    timeoutMs: TIMEOUTS.upload,
    body: forward,
  });
}
