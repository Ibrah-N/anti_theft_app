"""Talking to the factory API (step 1.3) from the provisioning computer.

Everything goes through one small `transport` function, so the same code runs against the real
network (urllib, no extra packages to install on the provisioning PC) and, in tests, directly
against the FastAPI app.

Rules: plain http:// is refused except for this computer (the login would travel in clear), and
the token lives only in memory.
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

# (method, path, json body or None, bearer token or None) -> (status code, parsed json or None)
Transport = Callable[[str, str, dict[str, Any] | None, str | None], tuple[int, Any]]

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class RegistryError(Exception):
    """The API said no, or could not be reached. The message is safe to show."""


def check_api_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise RegistryError(f"{url!r} is not a web address (use https://...)")
    if parts.scheme == "http" and parts.hostname not in LOCAL_HOSTS:
        raise RegistryError("refusing plain http: the login would travel unencrypted. Use https://")
    return url.rstrip("/")


def urllib_transport(base_url: str, timeout: float = 20.0) -> Transport:
    base = check_api_url(base_url)
    context = ssl.create_default_context()  # verifies the server certificate

    def call(method: str, path: str, body: dict[str, Any] | None, token: str | None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(base + path, data=data, method=method)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
                raw, status = response.read(), response.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read(), exc.code
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RegistryError(f"could not reach {base}: {getattr(exc, 'reason', exc)}") from None
        try:
            return status, (json.loads(raw) if raw else None)
        except ValueError:
            return status, None

    return call


def _detail(payload: Any) -> str:
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str):
            return detail
        if detail is not None:
            return json.dumps(detail)[:300]
    return "no details"


class Registry:
    """The few calls the issuing tool needs."""

    def __init__(self, transport: Transport) -> None:
        self._call = transport
        self._token: str | None = None

    def server_environment(self) -> str:
        status, payload = self._call("GET", "/health", None, None)
        if status != 200 or not isinstance(payload, dict) or "environment" not in payload:
            raise RegistryError(f"the server did not report its environment (HTTP {status})")
        return str(payload["environment"])

    def login(self, email: str, password: str) -> None:
        status, payload = self._call(
            "POST", "/api/auth/login", {"email": email, "password": password}, None
        )
        if status == 429:
            raise RegistryError(_detail(payload))
        if status != 200 or not isinstance(payload, dict) or "access_token" not in payload:
            raise RegistryError("login failed: wrong email or password")
        self._token = str(payload["access_token"])

    def get_device(self, serial: str) -> dict[str, Any] | None:
        status, payload = self._call("GET", f"/api/factory/devices/{serial}", None, self._token)
        if status == 404:
            return None
        self._expect(status, payload, {200})
        return payload

    def register_certificate(self, serial: str, body: dict[str, Any]) -> None:
        status, payload = self._call(
            "POST", f"/api/factory/devices/{serial}/certificates", body, self._token
        )
        self._expect(status, payload, {200, 201})

    # ── renewal and re-enrollment (step 1.10) ───────────────────────────────
    def waiting_requests(self) -> list[dict[str, Any]]:
        status, payload = self._call("GET", "/api/factory/enrollments", None, self._token)
        self._expect(status, payload, {200})
        return payload

    def hand_back(self, request_id: int, certificate_pem: str) -> dict[str, Any]:
        status, payload = self._call(
            "POST",
            f"/api/factory/enrollments/{request_id}/issue",
            {"certificate_pem": certificate_pem},
            self._token,
        )
        self._expect(status, payload, {200, 201})
        return payload

    # ── revocation lists (step 1.6b) ─────────────────────────────────────────
    def revoked_certificates(self) -> dict[str, Any]:
        status, payload = self._call("GET", "/api/crl/revoked", None, self._token)
        self._expect(status, payload, {200})
        return payload

    def crl_status(self) -> dict[str, Any]:
        status, payload = self._call("GET", "/api/crl/status", None, self._token)
        self._expect(status, payload, {200})
        return payload

    def upload_crl(self, pem: str) -> dict[str, Any]:
        status, payload = self._call("POST", "/api/crl", {"pem": pem}, self._token)
        self._expect(status, payload, {200})
        return payload

    def _expect(self, status: int, payload: Any, ok: set[int]) -> None:
        if status in ok:
            return
        if status in (401, 403):
            raise RegistryError(
                "the server refused this account: it needs the 'factory' role and a login "
                "from the last 15 minutes"
            )
        raise RegistryError(f"the server refused the request (HTTP {status}): {_detail(payload)}")
