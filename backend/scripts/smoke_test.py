#!/usr/bin/env python
"""Smoke test: does a freshly deployed server basically work?

    python scripts/smoke_test.py https://vigilx-staging.duckdns.org --expect-env staging --require-mqtt

It walks through what a real user does (register, log in, use the token, open the live
WebSocket) and prints PASS or FAIL for each step. Exit code 0 = all good, 1 = something failed.

Safety rules built in:
  * --expect-env is mandatory. The first thing it does is read /health. If the server says it
    is a different environment, it stops BEFORE creating anything.
  * Against "production" it runs read-only checks only (no accounts are created).
  * Test accounts are named smoke-*@example.com so they are easy to find and delete later.
"""

from __future__ import annotations

import argparse
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

# (token) -> error message, or None when the live WebSocket behaved correctly
WsCheck = Callable[[str], str | None]


@dataclass
class Result:
    name: str
    ok: bool
    detail: str = ""


class _Stop(Exception):
    """Raised to end the run early (the remaining steps would be meaningless or unsafe)."""


def run_smoke(
    client: httpx.Client,
    *,
    expect_env: str,
    require_mqtt: bool = False,
    ws_check: WsCheck | None = None,
) -> list[Result]:
    results: list[Result] = []

    def step(name: str, fn: Callable[[], str | None], *, fatal: bool = False) -> None:
        try:
            detail = fn() or ""
            results.append(Result(name, True, detail))
        except AssertionError as exc:
            results.append(Result(name, False, str(exc)))
            if fatal:
                raise _Stop from exc
        except httpx.HTTPError as exc:
            results.append(Result(name, False, f"{type(exc).__name__}: {exc}"))
            if fatal:
                raise _Stop from exc

    state: dict[str, str] = {}
    password = secrets.token_urlsafe(18)
    email = f"smoke-{int(time.time())}-{secrets.token_hex(3)}@example.com"
    auth: dict[str, str] = {}

    def health() -> str:
        r = client.get("/health")
        assert r.status_code == 200, f"/health returned {r.status_code}"
        body = r.json()
        assert body.get("environment") == expect_env, (
            f"server says environment={body.get('environment')!r}, expected {expect_env!r}. "
            "Stopping before anything is created."
        )
        assert body.get("status") == "online", f"status is {body.get('status')!r}"
        state["mqtt"] = str(body.get("mqtt_connected"))
        return f"environment={expect_env}"

    def mqtt() -> str:
        if require_mqtt:
            assert state["mqtt"] == "True", "backend is not connected to the MQTT broker"
            return "connected"
        return f"connected={state['mqtt']} (not required)"

    def unauthenticated_is_refused() -> str:
        r = client.get("/api/auth/me")
        assert r.status_code in (401, 403), f"expected 401/403 without a token, got {r.status_code}"
        return f"{r.status_code}"

    def register() -> str:
        r = client.post(
            "/api/auth/register",
            json={"email": email, "full_name": "Smoke Test", "password": password},
        )
        assert r.status_code == 201, f"register returned {r.status_code}: {r.text[:200]}"
        return email

    def wrong_password_is_refused() -> str:
        r = client.post("/api/auth/login", json={"email": email, "password": password + "x"})
        assert r.status_code == 401, f"expected 401 for a wrong password, got {r.status_code}"
        return "401"

    def login() -> str:
        r = client.post("/api/auth/login", json={"email": email, "password": password})
        assert r.status_code == 200, f"login returned {r.status_code}"
        body = r.json()
        assert body.get("access_token") and body.get("refresh_token"), "tokens missing"
        state["access"], state["refresh"] = body["access_token"], body["refresh_token"]
        auth["Authorization"] = f"Bearer {state['access']}"
        return "tokens issued"

    def me() -> str:
        r = client.get("/api/auth/me", headers=auth)
        assert r.status_code == 200, f"/me returned {r.status_code}"
        assert r.json().get("email") == email, "/me returned a different user"
        return "token accepted"

    def refresh() -> str:
        r = client.post("/api/auth/refresh", json={"refresh_token": state["refresh"]})
        assert r.status_code == 200, f"refresh returned {r.status_code}"
        assert r.json().get("access_token"), "no new access token"
        return "new access token issued"

    def vehicle() -> str:
        device_id = f"smoke-{secrets.token_hex(4)}"
        r = client.post(
            "/api/vehicle/register",
            headers=auth,
            json={"name": "Smoke car", "reg_number": device_id.upper(), "device_id": device_id},
        )
        assert r.status_code == 201, f"vehicle register returned {r.status_code}: {r.text[:200]}"
        r = client.get("/api/vehicle/status", headers=auth)
        assert r.status_code == 200, f"vehicle status returned {r.status_code}"
        assert r.json().get("device_id") == device_id, "status shows a different vehicle"
        return device_id

    def ice_servers() -> str:
        r = client.get("/api/vehicle/camera/ice-servers", headers=auth)
        assert r.status_code == 200, f"ice-servers returned {r.status_code}"
        servers = r.json().get("ice_servers") or []
        turn = [s for s in servers if any(u.startswith("turn") for u in _urls(s))]
        assert turn, "no TURN server in the response"
        assert turn[0].get("username") and turn[0].get("credential"), "TURN login missing"
        return f"{len(servers)} server entries"

    def websocket() -> str:
        assert ws_check is not None
        problem = ws_check(state["access"])
        assert problem is None, problem
        return "initial_state received; bad token refused"

    try:
        step("health and environment", health, fatal=True)
        step("MQTT broker", mqtt)
        step("protected route refuses no token", unauthenticated_is_refused)
        if expect_env == "production":
            results.append(Result("account checks", True, "skipped: read-only on production"))
            return results
        step("register", register, fatal=True)
        step("wrong password refused", wrong_password_is_refused)
        step("login", login, fatal=True)
        step("token accepted", me)
        step("refresh token", refresh)
        step("register vehicle + status", vehicle)
        step("TURN credentials", ice_servers)
        if ws_check is not None:
            step("live WebSocket", websocket)
    except _Stop:
        pass
    return results


def _urls(server: dict) -> list[str]:
    urls = server.get("urls") or server.get("url") or []
    return [urls] if isinstance(urls, str) else list(urls)


def _real_ws_check(base_url: str) -> WsCheck:
    from websockets.exceptions import ConnectionClosed, InvalidStatus
    from websockets.sync.client import connect

    ws_base = base_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)

    def check(token: str) -> str | None:
        import json

        with connect(f"{ws_base}/ws?token={token}", open_timeout=10) as ws:
            first = json.loads(ws.recv(timeout=10))
            if first.get("type") != "initial_state":
                return f"first message was {first.get('type')!r}, expected 'initial_state'"
        try:
            with connect(f"{ws_base}/ws?token=not-a-real-token", open_timeout=10) as ws:
                ws.recv(timeout=5)
            return "a bad token was NOT refused"
        except (ConnectionClosed, InvalidStatus):
            return None

    return check


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("base_url", help="e.g. https://vigilx-staging.duckdns.org")
    parser.add_argument(
        "--expect-env", required=True, choices=["development", "staging", "production"]
    )
    parser.add_argument("--require-mqtt", action="store_true", help="fail if MQTT is not connected")
    args = parser.parse_args()

    base_url = args.base_url.rstrip("/")
    with httpx.Client(base_url=base_url, timeout=15) as client:
        results = run_smoke(
            client,
            expect_env=args.expect_env,
            require_mqtt=args.require_mqtt,
            ws_check=None if args.expect_env == "production" else _real_ws_check(base_url),
        )

    print(f"\nSmoke test against {base_url} (expecting {args.expect_env})\n")
    for r in results:
        print(f"  {'PASS' if r.ok else 'FAIL'}  {r.name}" + (f"  - {r.detail}" if r.detail else ""))
    failed = [r for r in results if not r.ok]
    print(f"\n{'ALL CHECKS PASSED' if not failed else f'{len(failed)} CHECK(S) FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
