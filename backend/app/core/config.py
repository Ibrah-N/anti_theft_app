# app/core/config.py

import hashlib
import os
import sys
from typing import Literal

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_KEY_LENGTH = 32

# SHA-256 fingerprints of secrets that were once committed to git. The secrets
# themselves are NOT stored here: a fingerprint can recognise a value but cannot be
# turned back into it. The app refuses to start if a setting still has one of these.
KNOWN_COMPROMISED_SECRET_HASHES = {
    # TURN_SECRET default that was hardcoded in config.py (commit 6373aef)
    "2e4be1c6152271f8d08347dc46f162d12614ff4cae505c3c6963ab3ef0bcd1df",
}


def _is_compromised(value: str) -> bool:
    return hashlib.sha256(value.encode()).hexdigest() in KNOWN_COMPROMISED_SECRET_HASHES


class Settings(BaseSettings):
    # Database
    DATABASE_URL: str

    # JWT
    SECRET_KEY: str
    ALGORITHM: Literal["HS256", "HS384", "HS512"] = "HS256"  # never "none"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=30, gt=0)
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(default=7, gt=0)
    # Admin and factory accounts get short tokens and no refresh token: a stolen one dies quickly.
    PRIVILEGED_TOKEN_MINUTES: int = Field(default=15, gt=0, le=60)

    # DEVICE CERTIFICATES (step 1.6b): the public file listing the operating root and issuing CA(s),
    # the same file the broker trusts. The server uses it ONLY to check a revocation list before
    # storing it (it holds no CA key and cannot sign). Empty = revocation lists are switched off.
    OPERATING_TRUST_FILE: str = ""
    # DEVICE HTTP API (step 1.8): the public file listing the ENROLLMENT root and issuing CA(s). Only
    # the enrollment endpoint uses it, and it never mixes with OPERATING_TRUST_FILE. Empty = the
    # enrollment endpoint is switched off (fail closed).
    ENROLLMENT_TRUST_FILE: str = ""

    # LOGIN THROTTLING: failed logins counted over a sliding window (see services/login_throttle.py)
    LOGIN_THROTTLE_WINDOW_MINUTES: int = Field(default=15, gt=0, le=1440)
    LOGIN_LIMIT_PER_ACCOUNT_AND_IP: int = Field(default=5, gt=0)
    LOGIN_LIMIT_PER_IP: int = Field(default=30, gt=0)
    LOGIN_LIMIT_PER_ACCOUNT: int = Field(default=20, gt=0)
    # Admin and factory accounts are stricter.
    LOGIN_LIMIT_PER_ACCOUNT_AND_IP_PRIVILEGED: int = Field(default=3, gt=0)
    LOGIN_LIMIT_PER_ACCOUNT_PRIVILEGED: int = Field(default=10, gt=0)

    # APP
    APP_NAME: str = "SmartGuard"
    DEBUG: bool = True
    # Which copy of the system this is. Shown by /health, so a test can check it is
    # talking to the server it thinks it is. "staging" and "production" are stricter.
    ENVIRONMENT: Literal["development", "staging", "production"] = "development"

    # Error tracking (Sentry). Empty = off, which is what laptops and tests want.
    # The DSN is the project's address; treat it like a secret (anyone with it can
    # flood the monthly quota). Production and staging use different projects.
    SENTRY_DSN: str = ""

    # MQTT
    MQTT_HOST: str
    MQTT_PORT: int = Field(default=8883, ge=1, le=65535)
    MQTT_USERNAME: str
    MQTT_PASSWORD: str
    MQTT_CLIENT_ID: str = "smartguard_backend"

    # TURN (coturn) — must match static-auth-secret in /etc/turnserver.conf
    # No default here on purpose — this must come from .env only. (A real
    # secret was previously hardcoded here as a default and got committed to
    # git; treat that value as burned and rotate it again in
    # /etc/turnserver.conf + every .env that references it.)
    TURN_SECRET: str = Field(min_length=1)
    TURN_HOST: str = "vigilx.duckdns.org"

    # Camera media (snapshots / recordings) — uploaded by whichever side
    # currently holds the WebRTC video (the app today, the camera firmware
    # later), since video no longer passes through this backend at all.
    MEDIA_ROOT: str = "/var/vigilx-media"

    # Firebase service-account key (push notifications). A relative path is resolved
    # from the directory the server is started in (systemd WorkingDirectory=backend/).
    FIREBASE_CREDENTIALS: str = "firebase_credentials.json"
    # False = never contact Firebase: no key file needed, pushes are only logged.
    # Staging sets this to False so it cannot notify real phones.
    PUSH_ENABLED: bool = True
    MEDIA_MIN_FREE_BYTES: int = 500 * 1024 * 1024  # refuse uploads below 500 MB free
    MEDIA_MAX_SNAPSHOT_BYTES: int = 5 * 1024 * 1024  # 5 MB
    MEDIA_MAX_RECORDING_BYTES: int = 200 * 1024 * 1024  # matches the 5-min session cap

    # Event clips uploaded by the camera in numbered segments
    CLIP_MAX_SECONDS: int = 300  # 5 minutes, same as the firmware cap
    CLIP_MAX_SEGMENTS: int = 40  # sanity limit on pieces per clip
    CLIP_MAX_SEGMENT_BYTES: int = 30 * 1024 * 1024  # 30 MB per piece
    CLIP_STALE_HOURS: int = 24  # abandoned partial uploads are deleted after this

    # ── Validation: a wrong setting must stop the server at boot, not fail later ──
    @field_validator("SECRET_KEY")
    @classmethod
    def _check_secret_key(cls, value: str) -> str:
        if len(value) < MIN_SECRET_KEY_LENGTH:
            raise ValueError(
                f"must be at least {MIN_SECRET_KEY_LENGTH} characters. Generate one with: "
                'python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        if _is_compromised(value):
            raise ValueError("is a value that was published in git. Generate a new one")
        return value

    @field_validator("TURN_SECRET")
    @classmethod
    def _check_turn_secret(cls, value: str) -> str:
        if _is_compromised(value):
            raise ValueError(
                "is the old value that was published in git. Generate a new one with "
                "`openssl rand -hex 32` and update /etc/turnserver.conf to match"
            )
        return value

    @field_validator("SENTRY_DSN")
    @classmethod
    def _check_sentry_dsn(cls, value: str) -> str:
        value = value.strip()
        if value and not value.startswith("https://"):
            raise ValueError("must be empty (error tracking off) or start with https://")
        return value

    @field_validator("DATABASE_URL")
    @classmethod
    def _check_database_url(cls, value: str) -> str:
        if not value.startswith("postgresql"):
            raise ValueError("must start with postgresql:// or postgresql+psycopg2://")
        return value

    @model_validator(mode="after")
    def _shared_servers_must_not_run_in_debug(self) -> "Settings":
        if self.ENVIRONMENT != "development" and self.DEBUG:
            raise ValueError(
                f"DEBUG must be False when ENVIRONMENT={self.ENVIRONMENT} "
                "(DEBUG logs every SQL statement and shows internal errors)"
            )
        return self

    model_config = SettingsConfigDict(
        # Which env file to read. Tests set VIGILX_ENV_FILE="" so no file is read
        # at all and a developer's .env can never leak into the test run.
        env_file=os.environ.get("VIGILX_ENV_FILE", ".env") or None,
        case_sensitive=True,
        # The same .env on a laptop also holds simulator settings (BACKEND_URL,
        # DEVICE_KEY, ...). Ignore keys this class doesn't define instead of
        # refusing to start. Required settings still fail loudly when missing.
        extra="ignore",
    )


def describe_errors(exc: ValidationError) -> str:
    """One readable line per bad setting. Never prints the values themselves (secrets)."""
    lines = []
    for err in exc.errors():
        name = ".".join(str(part) for part in err["loc"]) or "settings"
        message = err["msg"].removeprefix("Value error, ")
        lines.append(f"  - {name}: {message}")
    return "\n".join(lines)


def _load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        sys.exit("Invalid configuration (check backend/.env):\n" + describe_errors(exc))


# Single instance imported everywhere
settings = _load_settings()
