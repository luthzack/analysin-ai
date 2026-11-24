"""Interim service-token authentication (T6.1).

`Authorization: Bearer <SERVICE_TOKEN>`, compared in constant time. Fails
closed: if SERVICE_TOKEN is empty, every protected request is refused with 503
`service_auth_not_configured`; there is no development fallback token. The
token value is never logged or echoed.

Workflow runs add a second, separate bearer token for the UiPath robot
(ROBOT_SERVICE_TOKEN, `require_robot_token`), so the website's token cannot
claim a run or complete it. Both tokens fail closed the same way. The robot uses
only ROBOT_SERVICE_TOKEN: the existing endpoints it drives accept either token
(`require_service_or_robot_token`); website-only endpoints accept only SERVICE_TOKEN.

This is NOT the final authentication design: hashed, scoped, rotatable service
tokens with client identities remain T9.2 (TD-45).
"""

import hmac

from fastapi import Depends, Header

from backend.core.config import Settings, get_settings
from backend.core.errors import AuthenticationError, ServiceNotConfiguredError


class ServiceAuthNotConfiguredError(ServiceNotConfiguredError):
    code = "service_auth_not_configured"


class RobotAuthNotConfiguredError(ServiceNotConfiguredError):
    code = "robot_auth_not_configured"


def _bearer(authorization: str | None) -> str:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AuthenticationError("Missing or invalid bearer token")
    return token


def _matches(token: str, expected: str) -> bool:
    return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))


def require_service_token(
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    expected = settings.SERVICE_TOKEN or ""
    if not expected.strip():
        raise ServiceAuthNotConfiguredError("Service authentication is not configured")
    if not _matches(_bearer(authorization), expected):
        raise AuthenticationError("Missing or invalid bearer token")


def robot_token(settings: Settings) -> str:
    """The configured ROBOT_SERVICE_TOKEN, or 503 when it is unusable.

    It must be set and must differ from SERVICE_TOKEN; otherwise a website client
    could act as the robot, so the robot endpoints fail closed instead.
    """
    secret = getattr(settings, "ROBOT_SERVICE_TOKEN", None)
    value = secret.get_secret_value() if secret is not None else ""
    if not value.strip():
        raise RobotAuthNotConfiguredError("Robot authentication is not configured")
    if _matches(value, settings.SERVICE_TOKEN or ""):
        raise RobotAuthNotConfiguredError(
            "Robot authentication is misconfigured (must differ from the service token)")
    return value


def require_robot_token(
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    """Workflow-run robot endpoints: `Authorization: Bearer <ROBOT_SERVICE_TOKEN>`."""
    expected = robot_token(settings)
    if not _matches(_bearer(authorization), expected):
        raise AuthenticationError("Missing or invalid bearer token")


def require_service_or_robot_token(
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> str:
    """Endpoints both clients need. Returns "service" or "robot".

    Used by the workflow-run read endpoint and by the existing endpoints the robot
    drives (screenshot extraction, analysis-job submission/status/result,
    interpretation), so the robot never needs SERVICE_TOKEN. Website-only endpoints
    (screenshot upload/read, workflow create/confirm/cancel/report) keep
    `require_service_token`; robot-only endpoints keep `require_robot_token`.

    A robot token that is unset, blank or equal to SERVICE_TOKEN is ignored here
    (and makes the robot-only endpoints 503). If neither token is usable the
    request is refused with 503 before the header is inspected, exactly like
    `require_service_token`.
    """
    service = settings.SERVICE_TOKEN or ""
    try:
        robot = robot_token(settings)
    except RobotAuthNotConfiguredError:
        robot = ""
    if not service.strip() and not robot:
        raise ServiceAuthNotConfiguredError("Service authentication is not configured")
    token = _bearer(authorization)
    if service.strip() and _matches(token, service):
        return "service"
    if robot and _matches(token, robot):
        return "robot"
    raise AuthenticationError("Missing or invalid bearer token")
