"""Interim service-token authentication (T6.1).

`Authorization: Bearer <SERVICE_TOKEN>`, compared in constant time. Fails
closed: if SERVICE_TOKEN is empty, every protected request is refused with 503
`service_auth_not_configured`; there is no development fallback token. The
token value is never logged or echoed.

This is NOT the final authentication design: hashed, scoped, rotatable service
tokens with client identities remain T9.2 (TD-45).
"""

import hmac

from fastapi import Depends, Header

from backend.core.config import Settings, get_settings
from backend.core.errors import AuthenticationError, ServiceNotConfiguredError


class ServiceAuthNotConfiguredError(ServiceNotConfiguredError):
    code = "service_auth_not_configured"


def require_service_token(
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    expected = settings.SERVICE_TOKEN or ""
    if not expected.strip():
        raise ServiceAuthNotConfiguredError("Service authentication is not configured")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AuthenticationError("Missing or invalid bearer token")
    if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        raise AuthenticationError("Missing or invalid bearer token")
