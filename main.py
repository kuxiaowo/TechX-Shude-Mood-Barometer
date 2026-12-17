from __future__ import annotations

import calendar
import json
import logging
import os
import random
import secrets
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
import uvicorn
from authlib.integrations.base_client import OAuthError
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from joserfc.errors import JoseError
from starlette.routing import NoMatchFound

from database_adapter import D1GatewayAdapter, SQLiteAdapter
from techx_auth import (
    DatabaseSessionMiddleware,
    configure_oidc,
    validate_backchannel_logout,
)


def load_env_file(path: Path) -> None:
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue

        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]

        os.environ.setdefault(key, value)


BASE_DIR = Path(__file__).resolve().parent
load_env_file(BASE_DIR / ".env")

DEFAULT_DATABASE = BASE_DIR / "data" / "mood_barometer.sqlite3"


class TurnstileUnavailable(Exception):
    pass


async def verify_turnstile(config: dict[str, Any], token: str, action: str) -> bool:
    if not token or len(token) > 2048:
        return False
    secret = str(config.get("TURNSTILE_SECRET_KEY") or "")
    if not secret:
        raise TurnstileUnavailable
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            response = await client.post(
                "https://challenges.cloudflare.com/turnstile/v0/siteverify",
                data={"secret": secret, "response": token},
            )
            response.raise_for_status()
            result = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise TurnstileUnavailable from exc
    return (
        result.get("success") is True
        and result.get("hostname") == urlsplit(config["PUBLIC_BASE_URL"]).hostname
        and result.get("action") == action
    )
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"
AUTH_BACKGROUND_DIR = STATIC_DIR / "login-backgrounds"
AUTH_BACKGROUND_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

PANAS_ITEMS = (
    {"key": "cheerful", "label": "心情愉快的", "dimension": "positive"},
    {"key": "lively", "label": "有活力的", "dimension": "positive"},
    {"key": "happy", "label": "快乐的", "dimension": "positive"},
    {"key": "joyful", "label": "喜悦的", "dimension": "positive"},
    {"key": "proud", "label": "自豪的", "dimension": "positive"},
    {"key": "miserable", "label": "痛苦、难受的", "dimension": "negative"},
    {"key": "mad", "label": "生气的", "dimension": "negative"},
    {"key": "afraid", "label": "害怕的", "dimension": "negative"},
    {"key": "scared", "label": "受到惊吓的", "dimension": "negative"},
    {"key": "sad", "label": "悲伤、难过的", "dimension": "negative"},
)

PANAS_RESPONSE_OPTIONS = (
    {"value": 1, "label": "几乎没有"},
    {"value": 2, "label": "有一点"},
    {"value": 3, "label": "中等程度"},
    {"value": 4, "label": "比较强烈"},
    {"value": 5, "label": "非常强烈"},
)

DAILY_NOTE_MAX_LENGTH = 2000

MOOD_SCORE_BANDS = (
    {
        "min": 0,
        "max": 49,
        "emoji": "↘",
        "range_label": "-20～-1",
        "label": "负性较多",
    },
    {
        "min": 50,
        "max": 50,
        "emoji": "↔",
        "range_label": "0",
        "label": "正负相等",
    },
    {
        "min": 51,
        "max": 100,
        "emoji": "↗",
        "range_label": "+1～+20",
        "label": "正性较多",
    },
)

GRADES = ("2024", "2025", "2026")
PROGRAMS = ("AP", "IB")
REGISTRATION_IP_LIMIT_SETTING = "registration_ip_limit_per_24h"
DEFAULT_REGISTRATION_IP_LIMIT = 5
REGISTRATION_IP_LIMIT_MAX = 100
REGISTRATION_WINDOW_HOURS = 24
AUDIT_RETENTION_DAYS = 30
TRUSTED_PROXY_HOSTS = {"127.0.0.1", "::1", "localhost"}
ADMIN_PAGE_SIZE_DEFAULT = 50
ADMIN_PAGE_SIZE_MAX = 100

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
LOGGER = logging.getLogger("techx")
_USER_NOT_LOADED = object()


def validate_service_origin(value: str, setting: str) -> None:
    parts = urlsplit(value)
    is_loopback_http = parts.scheme == "http" and parts.hostname in {
        "127.0.0.1",
        "::1",
        "localhost",
    }
    if (
        (parts.scheme != "https" and not is_loopback_http)
        or not parts.netloc
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path not in {"", "/"}
    ):
        raise ValueError(
            f"{setting} must be an HTTPS origin without a path "
            "(loopback HTTP is allowed for development)"
        )


def browser_request_is_same_origin(request: Request, public_base_url: str) -> bool:
    fetch_site = request.headers.get("sec-fetch-site", "").casefold()
    if fetch_site and fetch_site != "same-origin":
        return False
    origin = request.headers.get("origin")
    if not origin:
        # Non-browser clients generally omit both Origin and Sec-Fetch-Site.
        return not fetch_site
    expected = urlsplit(public_base_url)
    actual = urlsplit(origin)
    return (
        actual.scheme.casefold() == expected.scheme.casefold()
        and actual.netloc.casefold() == expected.netloc.casefold()
        and not actual.path.rstrip("/")
        and not actual.query
        and not actual.fragment
    )


def create_app(test_config: dict[str, Any] | None = None) -> FastAPI:
    app = FastAPI()
    config = {
        "TESTING": False,
        "DATABASE": os.environ.get("MOOD_DB_PATH", str(DEFAULT_DATABASE)),
        "DB_BACKEND": os.environ.get("MOOD_DB_BACKEND", "sqlite").strip().lower(),
        "D1_GATEWAY_URL": os.environ.get("MOOD_D1_GATEWAY_URL", "").strip(),
        "D1_GATEWAY_SECRET": os.environ.get("MOOD_D1_GATEWAY_SECRET", ""),
        "D1_GATEWAY_TIMEOUT": float(os.environ.get("MOOD_D1_GATEWAY_TIMEOUT", "10")),
        "PUBLIC_BASE_URL": os.environ.get(
            "MOOD_PUBLIC_BASE_URL", "http://127.0.0.1:5000"
        ).rstrip("/"),
        "SESSION_COOKIE_SECURE": os.environ.get(
            "MOOD_SESSION_COOKIE_SECURE", "true"
        ).lower()
        in {"1", "true", "yes", "on"},
        "OIDC_ISSUER": os.environ.get(
            "ACCOUNTS_ISSUER", "https://auth.nethub.wiki"
        ).rstrip("/"),
        "OIDC_CLIENT_ID": os.environ.get("ACCOUNTS_CLIENT_ID", "techx"),
        "OIDC_CLIENT_SECRET": os.environ.get("ACCOUNTS_CLIENT_SECRET", ""),
        "TURNSTILE_SITE_KEY": os.environ.get("TURNSTILE_SITE_KEY", "").strip(),
        "TURNSTILE_SECRET_KEY": os.environ.get("TURNSTILE_SECRET_KEY", "").strip(),
        "OIDC_JWKS": None,
        "ADMIN_SUB": os.environ.get("MOOD_ADMIN_SUB", "").strip(),
    }

    if test_config:
        config.update(test_config)
        if test_config.get("TESTING") and "SESSION_COOKIE_SECURE" not in test_config:
            config["SESSION_COOKIE_SECURE"] = False

    validate_service_origin(config["PUBLIC_BASE_URL"], "MOOD_PUBLIC_BASE_URL")
    validate_service_origin(config["OIDC_ISSUER"], "ACCOUNTS_ISSUER")
    if not str(config["OIDC_CLIENT_ID"]).strip():
        raise ValueError("ACCOUNTS_CLIENT_ID cannot be empty")
    backend = str(config.get("DB_BACKEND") or "sqlite").strip().lower()
    if backend != "sqlite":
        raise ValueError("MOOD_DB_BACKEND must be sqlite")
    if backend == "d1" and (
        not str(config.get("D1_GATEWAY_URL") or "").strip()
        or not str(config.get("D1_GATEWAY_SECRET") or "")
    ):
        raise ValueError("D1 backend requires gateway URL and secret")

    app.state.config = config
    app.add_middleware(
        DatabaseSessionMiddleware,
        database=config["DATABASE"],
        backend=str(config.get("DB_BACKEND") or "sqlite"),
        d1_gateway_url=str(config.get("D1_GATEWAY_URL") or ""),
        d1_gateway_secret=str(config.get("D1_GATEWAY_SECRET") or ""),
        d1_gateway_timeout=float(config.get("D1_GATEWAY_TIMEOUT") or 10),
        secure=bool(config["SESSION_COOKIE_SECURE"]),
    )
    app.state.oauth = configure_oidc(config)
    app.state.oidc_jwks = config.get("OIDC_JWKS")
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def close_database_after_request(request: Request, call_next):
        response = None
        try:
            if (
                request.method in {"POST", "PUT", "PATCH", "DELETE"}
                and request.url.path != "/auth/backchannel-logout"
                and not browser_request_is_same_origin(request, config["PUBLIC_BASE_URL"])
            ):
                return JSONResponse(
                    status_code=403, content={"detail": "拒绝跨站请求"}
                )
            response = await call_next(request)
            user = get_current_user(request) if request.session.get("sub") else None
            if user is not None and user["sub"]:
                response.headers["X-Nethub-User-Sub"] = str(user["sub"])
            endpoint = request.scope.get("endpoint")
            if (endpoint and request.method in {"POST","PUT","PATCH","DELETE"}) or hasattr(request.state,"audit_action"):
                response.headers["X-Nethub-Operation"] = getattr(request.state,"audit_action",getattr(endpoint,"__name__",""))
            return response
        finally:
            close_db(request)

    register_template_helpers()
    register_routes(app)
    init_db(app)

    return app


def database_path(app: FastAPI) -> Path:
    return Path(app.state.config["DATABASE"])


def get_db(request: Request):
    db = getattr(request.state, "db", None)
    if db is None:
        config = request.app.state.config
        backend = str(config.get("DB_BACKEND") or "sqlite").strip().lower()
        gateway_url = str(config.get("D1_GATEWAY_URL") or "").strip()
        if backend == "d1":
            if not gateway_url:
                raise RuntimeError("MOOD_D1_GATEWAY_URL is required with D1 backend")
            secret = str(config.get("D1_GATEWAY_SECRET") or "")
            if not secret:
                raise RuntimeError("MOOD_D1_GATEWAY_SECRET is required with D1 gateway")
            db = D1GatewayAdapter(
                gateway_url,
                secret,
                timeout=float(config.get("D1_GATEWAY_TIMEOUT") or 10),
            )
        elif backend == "sqlite":
            path = database_path(request.app)
            path.parent.mkdir(parents=True, exist_ok=True)
            db = SQLiteAdapter.connect(path)
        else:
            raise RuntimeError(f"Unsupported MOOD_DB_BACKEND: {backend}")
        request.state.db = db
    return db


def close_db(request: Request) -> None:
    db = getattr(request.state, "db", None)
    if db is not None:
        db.close()
        request.state.db = None


def init_db(app: FastAPI) -> None:
    # D1 schema is deployed by the separate migration workflow.  Never run
    # DDL or compatibility ALTER TABLE statements against the production API.
    if str(app.state.config.get("DB_BACKEND") or "sqlite").strip().lower() == "d1":
        return
    path = database_path(app)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous = FULL")
        columns = {row[1] for row in db.execute("PRAGMA table_info(users)")}
        if columns and (not {"sub","username","nickname"} <= columns or "password_hash" in columns):
            raise RuntimeError("新版统一账号需要空数据库，请保留旧库并配置新路径。")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                nickname TEXT NOT NULL,
                grade TEXT NOT NULL DEFAULT '',
                program TEXT NOT NULL DEFAULT '',
                is_admin INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                privacy_consent_at TEXT NOT NULL DEFAULT '',
                sub TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS web_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER,
                sub TEXT NOT NULL DEFAULT '',
                oidc_sid TEXT NOT NULL DEFAULT '',
                data_json TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                last_seen_at INTEGER NOT NULL,
                idle_expires_at INTEGER NOT NULL,
                absolute_expires_at INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_web_sessions_user
                ON web_sessions (user_id);

            CREATE INDEX IF NOT EXISTS idx_web_sessions_auth_sub
                ON web_sessions (sub);

            CREATE INDEX IF NOT EXISTS idx_web_sessions_oidc_sid
                ON web_sessions (oidc_sid);

            CREATE TABLE IF NOT EXISTS backchannel_logout_events (
                jti TEXT PRIMARY KEY,
                received_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mood_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                panas_responses TEXT NOT NULL DEFAULT '{}',
                positive_score INTEGER NOT NULL,
                negative_score INTEGER NOT NULL,
                mood_score INTEGER NOT NULL,
                daily_note TEXT NOT NULL DEFAULT '',
                entry_date TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (id)
            );

            CREATE INDEX IF NOT EXISTS idx_mood_entries_user_date
                ON mood_entries (user_id, entry_date);

            CREATE TABLE IF NOT EXISTS legacy_mood_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_entry_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                mood_emoji TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                entry_date TEXT NOT NULL,
                created_at TEXT NOT NULL,
                archived_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (id),
                UNIQUE (user_id, source_entry_id)
            );

            CREATE INDEX IF NOT EXISTS idx_legacy_mood_entries_user_date
                ON legacy_mood_entries (user_id, entry_date);

            """
        )
        ensure_panas_mood_entries_schema(db)
        ensure_mood_entry_daily_note(db)
        prune_expired_sessions(db)
        db.commit()


def ensure_panas_mood_entries_schema(db: sqlite3.Connection) -> None:
    columns = {
        row["name"] for row in db.execute("PRAGMA table_info(mood_entries)").fetchall()
    }
    if "mood_emoji" not in columns and "reason" not in columns:
        return

    archived_at = datetime.now().isoformat(timespec="seconds")
    legacy_rows = [
        dict(row) for row in db.execute("SELECT * FROM mood_entries ORDER BY id")
    ]
    modern_values = []
    archive_values = []
    for row in legacy_rows:
        mood_score = row.get("mood_score")
        if mood_score is not None:
            modern_values.append(
                (
                    row["id"],
                    row["user_id"],
                    row.get("panas_responses") or "{}",
                    int(row.get("positive_score") or 0),
                    int(row.get("negative_score") or 0),
                    int(mood_score),
                    str(row.get("daily_note") or ""),
                    row["entry_date"],
                    row["created_at"],
                )
            )
            continue

        mood_emoji = str(row.get("mood_emoji") or "").strip()
        if mood_emoji:
            archive_values.append(
                (
                    row["id"],
                    row["user_id"],
                    mood_emoji,
                    str(row.get("reason") or ""),
                    row["entry_date"],
                    row["created_at"],
                    archived_at,
                )
            )

    db.execute("DROP INDEX IF EXISTS idx_mood_entries_user_date")
    db.execute("ALTER TABLE mood_entries RENAME TO mood_entries_legacy")
    db.execute(
        """
        CREATE TABLE mood_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            panas_responses TEXT NOT NULL DEFAULT '{}',
            positive_score INTEGER NOT NULL,
            negative_score INTEGER NOT NULL,
            mood_score INTEGER NOT NULL,
            daily_note TEXT NOT NULL DEFAULT '',
            entry_date TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users (id)
        )
        """
    )
    db.executemany(
        """
        INSERT INTO mood_entries (
            id,
            user_id,
            panas_responses,
            positive_score,
            negative_score,
            mood_score,
            daily_note,
            entry_date,
            created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        modern_values,
    )
    db.executemany(
        """
        INSERT OR IGNORE INTO legacy_mood_entries (
            source_entry_id,
            user_id,
            mood_emoji,
            reason,
            entry_date,
            created_at,
            archived_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        archive_values,
    )
    db.execute("DROP TABLE mood_entries_legacy")
    db.execute(
        """
        CREATE INDEX idx_mood_entries_user_date
            ON mood_entries (user_id, entry_date)
        """
    )


def ensure_mood_entry_daily_note(db: sqlite3.Connection) -> None:
    """Add the optional note after any legacy mood-table archive migration."""
    columns = {
        row["name"] for row in db.execute("PRAGMA table_info(mood_entries)").fetchall()
    }
    if "daily_note" not in columns:
        db.execute(
            "ALTER TABLE mood_entries "
            "ADD COLUMN daily_note TEXT NOT NULL DEFAULT ''"
        )


def prune_expired_sessions(db: sqlite3.Connection) -> None:
    now = int(datetime.now().timestamp())
    db.execute(
        "DELETE FROM web_sessions WHERE idle_expires_at <= ? OR absolute_expires_at <= ?",
        (now, now),
    )


def get_current_user(request: Request) -> sqlite3.Row | None:
    cached_user = getattr(request.state, "user", _USER_NOT_LOADED)
    if cached_user is not _USER_NOT_LOADED:
        return cached_user

    user_id = request.session.get("user_id")
    sub = request.session.get("sub")
    if user_id is None or not sub:
        request.state.user = None
        return None

    where_clause = "id = ? AND sub = ?" if sub else "id = ?"
    parameters = (user_id, sub) if sub else (user_id,)
    request.state.user = (
        get_db(request)
        .execute(
            f"""
        SELECT
            id,
            username,
            nickname,
            grade,
            program,
            is_admin,
            is_active,
            privacy_consent_at,
            sub,
            created_at
        FROM users
        WHERE {where_clause}
        """,
            parameters,
        )
        .fetchone()
    )
    if request.state.user is not None and not request.state.user["is_active"]:
        request.session.clear()
        request.state.user = None
    return request.state.user


def require_user(request: Request) -> sqlite3.Row | RedirectResponse:
    user = get_current_user(request)
    if user is None:
        return redirect_to(request, "login", next=request_return_url(request))
    from nethub_status import AccountStatusUnavailable, read_account_status
    status = getattr(request.state, "central_account_status", None)
    if status is None:
        config = request.app.state.config
        try:
            status = read_account_status(config["OIDC_ISSUER"], config["OIDC_CLIENT_ID"], config["OIDC_CLIENT_SECRET"], user["sub"])
        except AccountStatusUnavailable:
            raise HTTPException(503, "账号中心暂时不可用，请稍后重试") from None
        request.state.central_account_status = status
    if not status["active"]:
        request.session.clear()
        request.state.user = None
        raise HTTPException(403, "账号已被全站封禁或停用")
    if status.get("username") and (user["username"],user["nickname"]) != (status["username"],status["nickname"]):
        db = get_db(request)
        db.execute("UPDATE users SET username=?,nickname=? WHERE sub=?", (status["username"],status["nickname"],user["sub"]))
        db.commit()
        request.state.user = dict(user,username=status["username"],nickname=status["nickname"])
        return request.state.user
    return user


def require_admin(request: Request) -> sqlite3.Row | RedirectResponse:
    user = require_user(request)
    if isinstance(user, RedirectResponse):
        return user

    if not user["is_admin"]:
        flash(request, "只有管理员可以访问后台。", "error")
        return redirect_to(request, "profile")

    return user


def require_privacy_consent(request: Request) -> sqlite3.Row | RedirectResponse:
    user = require_user(request)
    if isinstance(user, RedirectResponse):
        return user
    if not user["privacy_consent_at"]:
        return redirect_to(request, "profile")
    return user


def get_client_ip(request: Request) -> str:
    direct_ip = request.client.host if request.client else ""
    if direct_ip in TRUSTED_PROXY_HOSTS:
        forwarded_for = request.headers.get("x-forwarded-for", "")
        forwarded_ip = forwarded_for.split(",", 1)[0].strip()
        if forwarded_ip:
            return forwarded_ip
    return direct_ip or "unknown"


def record_activity(request, event_type, action, **kwargs):
    # Only the operation code crosses the proxy boundary. Never log mood data.
    request.state.audit_action = action


def execute_with_activity(
    request: Request,
    statements: list[tuple[str, tuple[Any, ...]]],
    action: str,
    *,
    status_code: int = 302,
    metadata: dict[str, Any] | None = None,
    user_id: int | None = None,
    user_nickname: str | None = None,
    audit_only_if_user_exists: int | None = None,
    ip_address: str | None = None,
) -> list[Any]:
    request.state.audit_action = action
    db = get_db(request)
    if isinstance(db, D1GatewayAdapter):
        return db.batch(statements)
    try:
        cursors = [db.execute(sql, params) for sql, params in statements]
        db.commit()
        return cursors
    except Exception:
        db.rollback()
        raise


def flash(request: Request, message: str, category: str = "message") -> None:
    messages = list(request.session.get("_flashes", []))
    messages.append((category, message))
    request.session["_flashes"] = messages


@pass_context
def get_flashed_messages(context, with_categories: bool = False):
    request: Request = context["request"]
    messages = request.session.pop("_flashes", [])
    if with_categories:
        return messages
    return [message for _, message in messages]


@pass_context
def template_url_for(context, endpoint: str, **values: Any) -> str:
    request: Request = context["request"]
    path_values = {key: value for key, value in values.items() if value is not None}

    if endpoint == "static" and "filename" in path_values:
        filename = str(path_values.pop("filename"))
        path_values["path"] = "/" + filename.lstrip("/")

    try:
        url = request.url_for(endpoint, **path_values)
        query_values = {}
    except NoMatchFound:
        url = request.url_for(endpoint)
        query_values = path_values

    return relative_url(url, query_values)


def relative_url(url: Any, query_values: dict[str, Any] | None = None) -> str:
    parts = urlsplit(str(url))
    query = parts.query
    filtered_values = {
        key: value for key, value in (query_values or {}).items() if value is not None
    }
    if filtered_values:
        extra_query = urlencode(filtered_values, doseq=True)
        query = f"{query}&{extra_query}" if query else extra_query
    return urlunsplit(("", "", parts.path, query, parts.fragment))


def url_path_for(request: Request, endpoint: str, **query_values: Any) -> str:
    path = str(request.app.url_path_for(endpoint))
    query = {key: value for key, value in query_values.items() if value is not None}
    if query:
        return f"{path}?{urlencode(query, doseq=True)}"
    return path


def redirect_to(
    request: Request,
    endpoint: str,
    status_code: int = 302,
    **query_values: Any,
) -> RedirectResponse:
    return RedirectResponse(
        url=url_path_for(request, endpoint, **query_values),
        status_code=status_code,
    )


def register_template_helpers() -> None:
    templates.env.globals["get_flashed_messages"] = get_flashed_messages
    templates.env.globals["url_for"] = template_url_for
    templates.env.globals["score_mood"] = score_mood
    templates.env.globals["panas_display_scores"] = panas_display_scores
    templates.env.filters["datetime_cn"] = datetime_cn
    templates.env.filters["date_cn"] = date_cn
    templates.env.filters["panas_response_details"] = panas_response_details
    templates.env.filters["mood_reason_parts"] = mood_reason_parts


def render_template(
    request: Request,
    template_name: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
):
    issuer = request.app.state.config["OIDC_ISSUER"].rstrip("/")

    def accounts_avatar_url(user: sqlite3.Row | dict[str, Any]) -> str:
        try:
            subject = str(user["sub"] or "").strip()
        except (KeyError, TypeError, IndexError):
            subject = ""
        return f"{issuer}/avatars/{subject}" if subject else ""

    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context={
            "panas_items": PANAS_ITEMS,
            "panas_response_options": PANAS_RESPONSE_OPTIONS,
            "mood_score_bands": MOOD_SCORE_BANDS,
            "grades": GRADES,
            "programs": PROGRAMS,
            "current_user": get_current_user(request),
            "auth_background_url": get_auth_background_url(),
            "accounts_account_url": f"{issuer}/account",
            "accounts_logout_url": f"{issuer}/oauth/logout",
            "accounts_avatar_url": accounts_avatar_url,
            "turnstile_site_key": request.app.state.config["TURNSTILE_SITE_KEY"],
            **(context or {}),
        },
        status_code=status_code,
    )


def get_auth_background_url() -> str:
    if not AUTH_BACKGROUND_DIR.exists():
        return "/static/login-campus.png"

    filenames = sorted(
        path.name
        for path in AUTH_BACKGROUND_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in AUTH_BACKGROUND_EXTENSIONS
    )
    if not filenames:
        return "/static/login-campus.png"

    return f"/static/login-backgrounds/{random.choice(filenames)}"


def safe_next_url(value: str | None, default: str = "/profile") -> str:
    if not value:
        return default
    parts = urlsplit(value)
    if (
        parts.scheme
        or parts.netloc
        or not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or any(ord(character) < 32 for character in value)
    ):
        return default
    return value


def request_return_url(request: Request) -> str:
    value = request.url.path
    if request.url.query:
        value += f"?{request.url.query}"
    return safe_next_url(value)


def find_or_create_oidc_user(
    request: Request,
    userinfo: dict[str, Any],
) -> tuple[sqlite3.Row, bool]:
    sub = str(userinfo.get("sub", "")).strip()
    preferred = str(userinfo.get("preferred_username", "")).strip()
    display_name = str(userinfo.get("name", "")).strip() or preferred
    if not sub or not preferred:
        raise ValueError("OIDC userinfo is missing sub or preferred_username")
    picture = str(userinfo.get("picture") or "").strip()
    expected_picture = f"{request.app.state.config['OIDC_ISSUER']}/avatars/{sub}"
    if picture and picture != expected_picture:
        raise ValueError("OIDC userinfo contains an untrusted picture URL")
    db = get_db(request)
    before = db.execute("SELECT id FROM users WHERE sub=?", (sub,)).fetchone()
    db.execute("""INSERT INTO users(username,nickname,sub,created_at,is_admin)
                  VALUES (?,?,?,?,?) ON CONFLICT(sub) DO UPDATE SET
                  username=excluded.username,nickname=excluded.nickname""",
               (preferred, display_name, sub, datetime.now().isoformat(timespec="seconds"),
                int(sub == request.app.state.config["ADMIN_SUB"])))
    db.commit()
    return db.execute("SELECT * FROM users WHERE sub=?", (sub,)).fetchone(), before is None


async def oidc_jwks(request: Request, *, force_refresh: bool = False) -> dict[str, Any]:
    cached = request.app.state.oidc_jwks
    if cached and not force_refresh:
        return cached
    issuer = request.app.state.config["OIDC_ISSUER"]
    async with httpx.AsyncClient(timeout=3) as client:
        response = await client.get(f"{issuer}/.well-known/jwks.json")
        response.raise_for_status()
        payload = response.json()
    request.app.state.oidc_jwks = payload
    return payload


def datetime_cn(value: str | None) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return value


def date_cn(value: str | None) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d")
    except ValueError:
        return value


def mood_reason_parts(value: str | None) -> list[dict[str, str]]:
    if not value:
        return []

    parts = []
    for block in str(value).split("\n\n"):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if len(lines) == 1:
            parts.append({"question": "", "answer": lines[0]})
        else:
            parts.append(
                {
                    "question": lines[0],
                    "answer": "\n".join(lines[1:]),
                }
            )
    return parts


def panas_response_details(value: str | None) -> list[dict[str, Any]]:
    try:
        responses = json.loads(value or "{}")
    except (TypeError, json.JSONDecodeError):
        responses = {}

    option_labels = {
        int(option["value"]): str(option["label"]) for option in PANAS_RESPONSE_OPTIONS
    }
    details = []
    for item in PANAS_ITEMS:
        try:
            score = int(responses.get(item["key"]))
        except (TypeError, ValueError):
            score = None
        details.append(
            {
                **item,
                "score": score,
                "score_label": option_labels.get(score, "未记录"),
            }
        )
    return details


def score_mood(value: int | str | None) -> dict[str, Any]:
    try:
        score = max(0, min(100, int(value)))
    except (TypeError, ValueError):
        score = 0
    for band in MOOD_SCORE_BANDS:
        if band["min"] <= score <= band["max"]:
            return band
    return MOOD_SCORE_BANDS[-1]


def panas_display_scores(
    positive_score: int | str | None,
    negative_score: int | str | None,
) -> dict[str, Any]:
    """Convert stored 0–100 dimension scores back to PANAS raw scores."""
    try:
        positive_percent = max(0, min(100, int(positive_score)))
        negative_percent = max(0, min(100, int(negative_score)))
    except (TypeError, ValueError):
        return {
            "positive_raw": None,
            "negative_raw": None,
            "balance": None,
            "balance_label": "--",
        }

    positive_raw = positive_percent // 5 + 5
    negative_raw = negative_percent // 5 + 5
    balance = positive_raw - negative_raw
    return {
        "positive_raw": positive_raw,
        "negative_raw": negative_raw,
        "balance": balance,
        "balance_label": f"{balance:+d}" if balance else "0",
    }


def register_routes(app: FastAPI) -> None:
    @app.get("/", name="index")
    async def index(request: Request):
        if get_current_user(request) is None:
            if request.session.get("sso_checked"):
                return redirect_to(request, "login")
            return redirect_to(request, "auth_login", prompt="none")
        return redirect_to(request, "profile")

    @app.get("/auth/login", name="auth_login")
    async def auth_login(request: Request):
        next_url = safe_next_url(request.query_params.get("next"))
        if get_current_user(request) is not None:
            return RedirectResponse(next_url, status_code=302)
        config = request.app.state.config
        prompt = "none" if request.query_params.get("prompt") == "none" else None
        if prompt is None:
            request.session.pop("sso_checked", None)
        if not config["OIDC_CLIENT_SECRET"]:
            return render_template(
                request,
                "auth_error.html",
                {
                    "auth_error": "TechX 尚未配置统一账号客户端密钥。",
                    "next_url": next_url,
                },
                status_code=503,
            )
        request.session["oidc_next"] = next_url
        request.session["oidc_silent"] = prompt == "none"
        redirect_uri = f"{config['PUBLIC_BASE_URL']}/auth/callback"
        try:
            extra = {}
            if prompt:
                extra["prompt"] = prompt
            return await request.app.state.oauth.nethub.authorize_redirect(
                request, redirect_uri, **extra
            )
        except (OAuthError, httpx.HTTPError, RuntimeError) as exc:
            LOGGER.error("OIDC authorization failed: %s", exc)
            return render_template(
                request,
                "auth_error.html",
                {
                    "auth_error": "统一账号服务暂时不可用，请稍后重试。",
                    "next_url": next_url,
                },
                status_code=502,
            )

    @app.get("/auth/callback", name="auth_callback")
    async def auth_callback(request: Request):
        next_url = safe_next_url(request.session.get("oidc_next"))
        if request.query_params.get("error") == "login_required":
            if get_current_user(request) is not None:
                return RedirectResponse(next_url, status_code=302)
            request.session.clear()
            request.session["sso_checked"] = True
            return redirect_to(request, "login", next=next_url)
        try:
            token = await request.app.state.oauth.nethub.authorize_access_token(request)
            userinfo = dict(token.get("userinfo") or {})
            oidc_sid = str(userinfo.get("sid", "")).strip()
            if not oidc_sid:
                raise ValueError("OIDC ID Token is missing sid")
            user, created = find_or_create_oidc_user(request, userinfo)
            if not user["is_active"]:
                request.session.clear()
                return render_template(
                    request,
                    "auth_error.html",
                    {
                        "auth_error": "此 TechX 本地成员已被停用，请联系网站管理员。",
                        "next_url": next_url,
                    },
                    status_code=403,
                )
        except (
            OAuthError,
            JoseError,
            httpx.HTTPError,
            KeyError,
            ValueError,
            sqlite3.Error,
        ) as exc:
            LOGGER.warning("OIDC callback failed: %s", exc)
            request.session.clear()
            return render_template(
                request,
                "auth_error.html",
                {
                    "auth_error": "统一登录验证失败，请返回后重新登录。",
                    "next_url": next_url,
                },
                status_code=400,
            )

        request.session.clear()
        request.session.update(
            {
                "user_id": int(user["id"]),
                "nickname": str(user["nickname"]),
                "sub": str(user["sub"]),
                "oidc_sid": oidc_sid,
                "_rotate": True,
            }
        )
        request.state.user = None
        record_activity(
            request,
            "operation",
            "oidc_member_created" if created else "oidc_login_success",
            status_code=302,
            user_id=user["id"],
            user_nickname=user["nickname"],
        )
        return RedirectResponse(next_url, status_code=302)

    @app.post("/auth/backchannel-logout", name="auth_backchannel_logout")
    async def auth_backchannel_logout(request: Request):
        try:
            content_length = int(request.headers.get("content-length", "0"))
            if content_length <= 0 or content_length > 32768:
                raise ValueError("invalid request body size")
            form = await request.form()
            logout_token = str(form.get("logout_token", ""))
            if not logout_token:
                raise ValueError("missing logout_token")
            try:
                claims = validate_backchannel_logout(
                    logout_token,
                    jwks=await oidc_jwks(request),
                    issuer=request.app.state.config["OIDC_ISSUER"],
                    client_id=request.app.state.config["OIDC_CLIENT_ID"],
                )
            except JoseError:
                claims = validate_backchannel_logout(
                    logout_token,
                    jwks=await oidc_jwks(request, force_refresh=True),
                    issuer=request.app.state.config["OIDC_ISSUER"],
                    client_id=request.app.state.config["OIDC_CLIENT_ID"],
                )
        except (JoseError, ValueError, httpx.HTTPError) as exc:
            LOGGER.warning("Invalid back-channel logout: %s", exc)
            return JSONResponse({"error": "invalid_logout_token"}, status_code=400)

        db = get_db(request)
        is_d1 = str(request.app.state.config.get("DB_BACKEND") or "sqlite").lower() == "d1"
        # D1 has no connection-level BEGIN IMMEDIATE.  Keep the replay check,
        # session revocation and audit in one gateway batch instead.
        if not is_d1:
            db.execute("BEGIN IMMEDIATE")
        if db.execute(
            "SELECT 1 FROM backchannel_logout_events WHERE jti = ?",
            (str(claims["jti"]),),
        ).fetchone():
            db.commit()
            return JSONResponse({"ok": True, "revoked": 0})
        if claims.get("sid"):
            revoke_sql, revoke_params = "DELETE FROM web_sessions WHERE oidc_sid = ?", (str(claims["sid"]),)
        else:
            revoke_sql, revoke_params = "DELETE FROM web_sessions WHERE sub = ?", (str(claims["sub"]),)
        # This per-request suffix proves which concurrent delivery won the JTI claim.
        received_at = datetime.now().isoformat(timespec="microseconds") + "-" + secrets.token_hex(8)
        cutoff = (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")
        if is_d1:
            conditional_revoke_sql = revoke_sql + (
                " AND EXISTS (SELECT 1 FROM backchannel_logout_events "
                "WHERE jti = ? AND received_at = ?)"
            )
            cursors = db.batch([
                ("INSERT OR IGNORE INTO backchannel_logout_events (jti, received_at) VALUES (?, ?)", (str(claims["jti"]), received_at)),
                (conditional_revoke_sql, (*revoke_params, str(claims["jti"]), received_at)),
                ("DELETE FROM backchannel_logout_events WHERE received_at < ?", (cutoff,)),
            ])
            cursor = cursors[1]
        else:
            cursor = db.execute(revoke_sql, revoke_params)
            db.execute(
                "INSERT INTO backchannel_logout_events (jti, received_at) VALUES (?, ?)",
                (str(claims["jti"]), received_at),
            )
        if not is_d1:
            db.execute(
                "DELETE FROM backchannel_logout_events WHERE received_at < ?", (cutoff,)
            )
            db.commit()
        return JSONResponse({"ok": True, "revoked": cursor.rowcount})

    @app.get("/auth/logged-out", name="auth_logged_out")
    async def auth_logged_out(request: Request):
        return render_template(request, "logged_out.html")

    @app.get("/login", name="login")
    async def login(request: Request):
        if get_current_user(request) is not None:
            return RedirectResponse(
                safe_next_url(request.query_params.get("next")), status_code=302
            )
        return render_template(request, "login.html")

    @app.post("/logout", name="logout")
    async def logout(request: Request):
        user = get_current_user(request)
        record_activity(
            request,
            "operation",
            "logout",
            status_code=302,
            user_id=user["id"] if user is not None else None,
            user_nickname=user["nickname"] if user is not None else "",
        )
        request.session.clear()
        request.session["sso_checked"] = True
        return redirect_to(request, "auth_logged_out")

    @app.post("/privacy-consent", name="accept_privacy_consent")
    async def accept_privacy_consent(request: Request):
        user = require_user(request)
        if isinstance(user, RedirectResponse):
            return user

        form = await request.form()
        next_url = str(form.get("next", "")).strip()
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = url_path_for(request, "profile")

        if form.get("privacy_consent") != "yes":
            record_activity(
                request,
                "operation",
                "privacy_consent_failed",
                status_code=400,
                user_id=user["id"],
                user_nickname=user["nickname"],
            )
            flash(
                request,
                "\u8bf7\u5148\u52fe\u9009\u9690\u79c1\u89c4\u5219\u540c\u610f\u9879\u3002",
                "error",
            )
            return RedirectResponse(url=next_url, status_code=302)

        execute_with_activity(
            request,
            [("UPDATE users SET privacy_consent_at = ? WHERE id = ?", (
                datetime.now().isoformat(timespec="seconds"), user["id"]
            ))],
            "privacy_consent_accepted",
            status_code=302,
            user_id=user["id"],
            user_nickname=user["nickname"],
            audit_only_if_user_exists=user["id"],
        )
        request.state.user = None
        flash(
            request,
            "\u5df2\u8bb0\u5f55\u9690\u79c1\u89c4\u5219\u540c\u610f\u72b6\u6001\u3002",
            "success",
        )
        return RedirectResponse(url=next_url, status_code=302)

    @app.get("/profile", name="profile")
    async def profile(request: Request):
        user = require_user(request)
        if isinstance(user, RedirectResponse):
            return user
        return render_template(
            request,
            "profile.html",
            {
                "active_page": "profile",
                "recent_entries": get_recent_entries(request, user["id"]),
            },
        )

    @app.post("/profile/details", name="update_profile_details")
    async def update_profile_details(request: Request):
        user = require_user(request)
        if isinstance(user, RedirectResponse):
            return user

        form = await request.form()
        grade = str(form.get("grade", "")).strip()
        program = str(form.get("program", "")).strip()

        if not is_valid_optional_choice(grade, GRADES) or not is_valid_optional_choice(
            program,
            PROGRAMS,
        ):
            record_activity(
                request,
                "operation",
                "profile_details_failed",
                status_code=400,
                metadata={"reason": "invalid_profile"},
                user_id=user["id"],
                user_nickname=user["nickname"],
            )
            flash(request, "请选择有效的年级和项目。", "error")
            return redirect_to(request, "profile")

        execute_with_activity(
            request,
            [("UPDATE users SET grade = ?, program = ? WHERE id = ?", (
                grade, program, user["id"]
            ))],
            "profile_details_updated",
            status_code=302,
            metadata={"grade": grade, "program": program},
            user_id=user["id"],
            user_nickname=user["nickname"],
            audit_only_if_user_exists=user["id"],
        )
        request.state.user = None
        flash(request, "个人资料已更新。", "success")
        return redirect_to(request, "profile")

    @app.api_route("/mood-report", methods=["GET", "POST"], name="mood_report")
    async def mood_report(request: Request):
        user = require_privacy_consent(request)
        if isinstance(user, RedirectResponse):
            return user

        if request.method == "POST":
            form = await request.form()
            daily_note = str(form.get("daily_note", "")).strip()
            responses = {
                item["key"]: str(form.get(item["key"], "")).strip()
                for item in PANAS_ITEMS
            }
            try:
                verified = await verify_turnstile(
                    request.app.state.config,
                    str(form.get("cf-turnstile-response", "")),
                    "mood-report",
                )
            except TurnstileUnavailable:
                verified = False
                status_code = 503
                message = "人机验证暂不可用，请稍后重试。"
            else:
                status_code = 400
                message = "请完成人机验证后重试。"
            if not verified:
                flash(request, message, "error")
                return render_template(
                    request,
                    "mood_report.html",
                    {
                        "active_page": "mood_report",
                        "recent_entries": get_recent_entries(request, user["id"]),
                        "submitted_responses": responses,
                        "submitted_daily_note": daily_note,
                    },
                    status_code=status_code,
                )
            scores = calculate_panas_scores(responses)

            if len(daily_note) > DAILY_NOTE_MAX_LENGTH:
                record_activity(
                    request,
                    "operation",
                    "mood_report_failed",
                    status_code=400,
                    metadata={"reason": "daily_note_too_long"},
                    user_id=user["id"],
                    user_nickname=user["nickname"],
                )
                flash(
                    request,
                    f"经历记录不能超过 {DAILY_NOTE_MAX_LENGTH} 个字符。",
                    "error",
                )
                return render_template(
                    request,
                    "mood_report.html",
                    {
                        "active_page": "mood_report",
                        "recent_entries": get_recent_entries(request, user["id"]),
                        "submitted_responses": responses,
                        "submitted_daily_note": daily_note,
                    },
                    status_code=400,
                )

            if scores is None:
                record_activity(
                    request,
                    "operation",
                    "mood_report_failed",
                    status_code=400,
                    metadata={"reason": "invalid_panas_responses"},
                    user_id=user["id"],
                    user_nickname=user["nickname"],
                )
                flash(request, "请完成全部 10 项，每项选择 1 至 5。", "error")
                return render_template(
                    request,
                    "mood_report.html",
                    {
                        "active_page": "mood_report",
                        "recent_entries": get_recent_entries(request, user["id"]),
                        "submitted_responses": responses,
                        "submitted_daily_note": daily_note,
                    },
                    status_code=400,
                )

            now = datetime.now()
            mood_sql = """
                INSERT INTO mood_entries
                    (
                        user_id,
                        panas_responses,
                        positive_score,
                        negative_score,
                        mood_score,
                        daily_note,
                        entry_date,
                        created_at
                    )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """
            mood_params = (
                    user["id"],
                    json.dumps(scores["responses"], ensure_ascii=False),
                    scores["positive_score"],
                    scores["negative_score"],
                    scores["mood_score"],
                    daily_note,
                    date.today().isoformat(),
                    now.isoformat(timespec="seconds"),
            )
            execute_with_activity(request, [(mood_sql, mood_params)], "mood_report_created")
            balance_label = (
                f"{scores['balance_score']:+d}" if scores["balance_score"] else "0"
            )
            flash(
                request,
                (
                    "量表已保存："
                    f"正性情感 {scores['positive_raw']}/25，"
                    f"负性情感 {scores['negative_raw']}/25，"
                    f"情感平衡 {balance_label}。"
                ),
                "success",
            )
            return redirect_to(request, "mood_calendar")

        return render_template(
            request,
            "mood_report.html",
            {
                "active_page": "mood_report",
                "recent_entries": get_recent_entries(request, user["id"]),
            },
        )

    @app.get("/mood-calendar", name="mood_calendar")
    async def mood_calendar(request: Request):
        user = require_privacy_consent(request)
        if isinstance(user, RedirectResponse):
            return user

        selected_month = parse_month(request.query_params.get("month"))
        rows, month_entries = build_calendar(request, user["id"], selected_month)
        prev_month, next_month = adjacent_months(selected_month)
        scored_month_entries = [
            entry for entry in month_entries if entry["record_type"] == "panas"
        ]
        month_average_balance = (
            round(
                sum(
                    (entry["positive_score"] - entry["negative_score"]) / 5
                    for entry in scored_month_entries
                )
                / len(scored_month_entries),
                1,
            )
            if scored_month_entries
            else None
        )
        return render_template(
            request,
            "mood_calendar.html",
            {
                "active_page": "mood_calendar",
                "selected_month": selected_month,
                "prev_month": prev_month,
                "next_month": next_month,
                "calendar_rows": rows,
                "month_entries": month_entries,
                "month_average_balance": month_average_balance,
                "month_archive_count": sum(
                    entry["record_type"] == "legacy" for entry in month_entries
                ),
                "recent_entries": get_recent_entries(request, user["id"]),
            },
        )

    @app.get("/mood-trends", name="mood_trends")
    async def mood_trends(request: Request):
        user = require_privacy_consent(request)
        if isinstance(user, RedirectResponse):
            return user

        return render_template(
            request,
            "mood_trends.html",
            {
                "active_page": "mood_trends",
                "week_chart": get_mood_chart_data(request, user["id"], 7),
                "month_chart": get_mood_chart_data(request, user["id"], 30),
                "recent_entries": get_recent_entries(request, user["id"]),
            },
        )

    @app.get("/mood-history", name="mood_history")
    async def mood_history(request: Request):
        user = require_privacy_consent(request)
        if isinstance(user, RedirectResponse):
            return user

        return render_template(
            request,
            "mood_history.html",
            {
                "active_page": "mood_history",
                "entries": get_user_entries(request, user["id"]),
                "legacy_entries": get_legacy_user_entries(request, user["id"]),
                "recent_entries": get_recent_entries(request, user["id"]),
            },
        )

    @app.get("/admin", name="admin_dashboard")
    async def admin_dashboard(request: Request):
        user = require_admin(request)
        if isinstance(user, RedirectResponse):
            return user

        search_query = request.query_params.get("q", "").strip()
        requested_page, page_size = parse_admin_pagination(request)
        user_count = count_admin_users(request, search_query)
        pagination = build_pagination(
            request, user_count, requested_page, page_size
        )
        users = get_admin_users(
            request,
            search_query,
            limit=page_size,
            offset=pagination["offset"],
        )
        return render_template(
            request,
            "admin.html",
            {
                "active_page": "admin_dashboard",
                "users": users,
                "admin_stats": get_admin_stats(request),
                "search_query": search_query,
                "pagination": pagination,
                "recent_entries": [],
            },
        )

    @app.get("/admin/users/{user_id}", name="admin_user_detail")
    async def admin_user_detail(request: Request, user_id: int):
        user = require_admin(request)
        if isinstance(user, RedirectResponse):
            return user

        requested_page, page_size = parse_admin_pagination(request)
        target_user = get_admin_user(request, user_id)
        if target_user is None:
            flash(request, "没有找到这个用户。", "error")
            return redirect_to(request, "admin_dashboard")

        pagination = build_pagination(
            request,
            int(target_user["entry_count"]),
            requested_page,
            page_size,
        )
        entries, legacy_entries = get_admin_user_records(
            request,
            user_id,
            limit=page_size,
            offset=pagination["offset"],
        )

        return render_template(
            request,
            "admin_user.html",
            {
                "active_page": "admin_dashboard",
                "target_user": target_user,
                "entries": entries,
                "legacy_entries": legacy_entries,
                "pagination": pagination,
                "week_chart": get_mood_chart_data(request, user_id, 7),
                "month_chart": get_mood_chart_data(request, user_id, 30),
                "recent_entries": [],
            },
        )

    @app.post("/admin/users/delete", name="delete_users")
    async def delete_users(request: Request):
        user = require_admin(request)
        if isinstance(user, RedirectResponse):
            return user

        form = await request.form()
        selected_ids: list[int] = []
        for raw_user_id in form.getlist("user_ids"):
            try:
                selected_id = int(str(raw_user_id))
            except ValueError:
                continue
            if selected_id not in selected_ids:
                selected_ids.append(selected_id)

        if not selected_ids:
            record_activity(
                request,
                "operation",
                "admin_delete_users_failed",
                status_code=400,
                metadata={"reason": "no_selection"},
                user_id=user["id"],
                user_nickname=user["nickname"],
            )
            flash(request, "请先选择要删除的用户。", "error")
            return redirect_to(request, "admin_dashboard")

        deletable_ids = [
            selected_id for selected_id in selected_ids if selected_id != user["id"]
        ]
        skipped_self = len(deletable_ids) != len(selected_ids)
        if not deletable_ids:
            record_activity(
                request,
                "operation",
                "admin_delete_users_failed",
                status_code=400,
                metadata={"reason": "self_only", "selected_user_ids": selected_ids},
                user_id=user["id"],
                user_nickname=user["nickname"],
            )
            flash(request, "不能删除当前登录的管理员账号。", "error")
            return redirect_to(request, "admin_dashboard")

        placeholders = sql_placeholders(deletable_ids)
        target_users = (
            get_db(request)
            .execute(
                f"""
            SELECT id, nickname
            FROM users
            WHERE id IN ({placeholders})
            """,
                tuple(deletable_ids),
            )
            .fetchall()
        )
        if not target_users:
            record_activity(
                request,
                "operation",
                "admin_delete_users_failed",
                status_code=404,
                metadata={
                    "reason": "no_matching_users",
                    "selected_user_ids": selected_ids,
                },
                user_id=user["id"],
                user_nickname=user["nickname"],
            )
            flash(request, "没有找到可删除的用户。", "error")
            return redirect_to(request, "admin_dashboard")

        target_ids = [int(target_user["id"]) for target_user in target_users]
        target_nicknames = [
            str(target_user["nickname"]) for target_user in target_users
        ]
        target_placeholders = sql_placeholders(target_ids)
        target_params = tuple(target_ids)
        delete_statements = [
            (f"DELETE FROM mood_entries WHERE user_id IN ({target_placeholders})", target_params),
            (f"DELETE FROM legacy_mood_entries WHERE user_id IN ({target_placeholders})", target_params),
            (f"DELETE FROM users WHERE id IN ({target_placeholders})", target_params),
        ]
        execute_with_activity(
            request,
            delete_statements,
            "admin_deleted_users",
            status_code=302,
            metadata={
                "deleted_count": len(target_ids),
                "target_user_ids": target_ids,
                "target_nicknames": target_nicknames,
                "skipped_self": skipped_self,
            },
            user_id=user["id"],
            user_nickname=user["nickname"],
            audit_only_if_user_exists=user["id"],
        )

        message = f"已删除 {len(target_ids)} 个用户。"
        if skipped_self:
            message += " 当前登录账号已自动跳过。"
        flash(request, message, "success")
        return redirect_to(request, "admin_dashboard")

    @app.post("/admin/users/{user_id}/role", name="update_user_role")
    async def update_user_role(request: Request, user_id: int):
        user = require_admin(request)
        if isinstance(user, RedirectResponse):
            return user

        form = await request.form()
        role = str(form.get("role", "")).strip()
        target_user = (
            get_db(request)
            .execute(
                "SELECT id, nickname, is_admin FROM users WHERE id = ?",
                (user_id,),
            )
            .fetchone()
        )
        if target_user is None:
            flash(request, "没有找到这个用户。", "error")
            return redirect_to(request, "admin_dashboard")

        if role not in {"admin", "member"}:
            flash(request, "请选择有效的用户角色。", "error")
            return RedirectResponse(url=f"/admin/users/{user_id}", status_code=302)
        if user_id == user["id"] and role != "admin":
            flash(request, "不能取消当前登录账号的管理员权限。", "error")
            return RedirectResponse(url=f"/admin/users/{user_id}", status_code=302)

        is_admin = 1 if role == "admin" else 0
        execute_with_activity(
            request,
            [("UPDATE users SET is_admin = ? WHERE id = ?", (is_admin, user_id))],
            "admin_updated_user_role",
            status_code=302,
            metadata={
                "target_user_id": user_id,
                "target_nickname": target_user["nickname"],
                "role": role,
            },
            user_id=user["id"],
            user_nickname=user["nickname"],
            audit_only_if_user_exists=user_id,
        )
        flash(
            request,
            f"已将 @{target_user['nickname']} 设为{'管理员' if is_admin else '普通用户'}。",
            "success",
        )

        return RedirectResponse(url=f"/admin/users/{user_id}", status_code=302)

    @app.post("/admin/users/{user_id}/status", name="update_user_status")
    async def update_user_status(request: Request, user_id: int):
        user = require_admin(request)
        if isinstance(user, RedirectResponse):
            return user

        form = await request.form()
        status = str(form.get("status", "")).strip()
        target_user = (
            get_db(request)
            .execute(
                "SELECT id, nickname, is_active FROM users WHERE id = ?",
                (user_id,),
            )
            .fetchone()
        )
        if target_user is None:
            flash(request, "没有找到这个用户。", "error")
            return redirect_to(request, "admin_dashboard")
        if status not in {"active", "disabled"}:
            flash(request, "请选择有效的账号状态。", "error")
            return RedirectResponse(url=f"/admin/users/{user_id}", status_code=302)
        if user_id == user["id"] and status == "disabled":
            flash(request, "不能停用当前登录的管理员账号。", "error")
            return RedirectResponse(url=f"/admin/users/{user_id}", status_code=302)

        is_active = 1 if status == "active" else 0
        execute_with_activity(
            request,
            [("UPDATE users SET is_active = ? WHERE id = ?", (is_active, user_id))],
            "admin_updated_user_status",
            status_code=302,
            metadata={
                "target_user_id": user_id,
                "target_nickname": target_user["nickname"],
                "status": status,
            },
            user_id=user["id"],
            user_nickname=user["nickname"],
            audit_only_if_user_exists=user_id,
        )
        flash(
            request,
            f"@{target_user['nickname']} 已{'启用' if is_active else '停用'}。",
            "success",
        )

        return RedirectResponse(url=f"/admin/users/{user_id}", status_code=302)


def is_valid_optional_choice(value: str, choices: tuple[str, ...]) -> bool:
    return value == "" or value in choices


def sql_placeholders(values: list[int]) -> str:
    return ",".join("?" for _ in values)


def calculate_panas_scores(responses: dict[str, str]) -> dict[str, Any] | None:
    expected_keys = {item["key"] for item in PANAS_ITEMS}
    if set(responses) != expected_keys:
        return None

    try:
        numeric_responses = {key: int(value) for key, value in responses.items()}
    except (TypeError, ValueError):
        return None

    if any(value < 1 or value > 5 for value in numeric_responses.values()):
        return None

    positive_sum = sum(
        numeric_responses[item["key"]]
        for item in PANAS_ITEMS
        if item["dimension"] == "positive"
    )
    negative_sum = sum(
        numeric_responses[item["key"]]
        for item in PANAS_ITEMS
        if item["dimension"] == "negative"
    )
    positive_score = (positive_sum - 5) * 5
    negative_score = (negative_sum - 5) * 5
    mood_score = (positive_score + 100 - negative_score + 1) // 2
    balance_score = positive_sum - negative_sum

    return {
        "responses": numeric_responses,
        "positive_raw": positive_sum,
        "negative_raw": negative_sum,
        "balance_score": balance_score,
        "positive_score": positive_score,
        "negative_score": negative_score,
        "mood_score": mood_score,
    }


def get_recent_entries(
    request: Request,
    user_id: int,
    limit: int = 3,
) -> list[sqlite3.Row]:
    return (
        get_db(request)
        .execute(
            """
        SELECT
            id,
            panas_responses,
            positive_score,
            negative_score,
            mood_score,
            daily_note,
            entry_date,
            created_at
        FROM mood_entries
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        """,
            (user_id, limit),
        )
        .fetchall()
    )


def get_user_entries(request: Request, user_id: int) -> list[sqlite3.Row]:
    return (
        get_db(request)
        .execute(
            """
        SELECT
            id,
            panas_responses,
            positive_score,
            negative_score,
            mood_score,
            daily_note,
            entry_date,
            created_at
        FROM mood_entries
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
        """,
            (user_id,),
        )
        .fetchall()
    )


def get_legacy_user_entries(request: Request, user_id: int) -> list[sqlite3.Row]:
    return (
        get_db(request)
        .execute(
            """
        SELECT
            id,
            source_entry_id,
            user_id,
            mood_emoji,
            reason,
            entry_date,
            created_at,
            archived_at
        FROM legacy_mood_entries
        WHERE user_id = ?
        ORDER BY created_at DESC, id DESC
        """,
            (user_id,),
        )
        .fetchall()
    )


def get_mood_chart_data(
    request: Request,
    user_id: int,
    days: int,
) -> list[dict[str, Any]]:
    start_date = date.today() - timedelta(days=days - 1)
    entries = (
        get_db(request)
        .execute(
            """
        SELECT
            mood_score,
            positive_score,
            negative_score,
            entry_date,
            created_at,
            id
        FROM mood_entries
        WHERE user_id = ? AND entry_date BETWEEN ? AND ?
        ORDER BY entry_date ASC, created_at ASC, id ASC
        """,
            (user_id, start_date.isoformat(), date.today().isoformat()),
        )
        .fetchall()
    )

    latest_by_day = {entry["entry_date"]: entry for entry in entries}
    chart_data = []
    for offset in range(days):
        chart_date = start_date + timedelta(days=offset)
        entry = latest_by_day.get(chart_date.isoformat())
        chart_data.append(
            {
                "date": chart_date.isoformat(),
                "label": f"{chart_date.month}/{chart_date.day}",
                "score": entry["mood_score"] if entry else None,
                "positive": entry["positive_score"] if entry else None,
                "negative": entry["negative_score"] if entry else None,
            }
        )
    return chart_data


def get_admin_stats(request: Request) -> dict[str, int]:
    row = (
        get_db(request)
        .execute(
            """
        SELECT
            COUNT(*) AS user_count,
            SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_count,
            SUM(CASE WHEN is_admin = 1 THEN 1 ELSE 0 END) AS admin_count
        FROM users
        """
        )
        .fetchone()
    )
    entry_count = (
        get_db(request)
        .execute("SELECT COUNT(*) AS count FROM mood_entries")
        .fetchone()["count"]
    )
    return {
        "user_count": int(row["user_count"] or 0),
        "active_count": int(row["active_count"] or 0),
        "admin_count": int(row["admin_count"] or 0),
        "entry_count": int(entry_count or 0),
    }


def parse_positive_int(value: str | None, default: int) -> int:
    try:
        parsed = int(value or "")
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def parse_admin_pagination(request: Request) -> tuple[int, int]:
    page = parse_positive_int(request.query_params.get("page"), 1)
    page_size = min(
        parse_positive_int(
            request.query_params.get("page_size"), ADMIN_PAGE_SIZE_DEFAULT
        ),
        ADMIN_PAGE_SIZE_MAX,
    )
    return page, page_size


def build_pagination(
    request: Request,
    total_items: int,
    requested_page: int,
    page_size: int,
) -> dict[str, Any]:
    total_pages = max(1, (total_items + page_size - 1) // page_size)
    page = min(requested_page, total_pages)
    query = dict(request.query_params)
    query["page_size"] = str(page_size)

    def page_url(target_page: int) -> str:
        target_query = {**query, "page": str(target_page)}
        return f"{request.url.path}?{urlencode(target_query)}"

    first_item = (page - 1) * page_size + 1 if total_items else 0
    last_item = min(page * page_size, total_items)
    return {
        "page": page,
        "page_size": page_size,
        "total_items": total_items,
        "total_pages": total_pages,
        "offset": (page - 1) * page_size,
        "first_item": first_item,
        "last_item": last_item,
        "previous_url": page_url(page - 1) if page > 1 else None,
        "next_url": page_url(page + 1) if page < total_pages else None,
    }


def admin_user_filter(search_query: str) -> tuple[str, tuple[str, ...]]:
    if not search_query:
        return "", ()
    like_query = f"%{search_query}%"
    nickname_query = f"%{search_query.removeprefix('@')}%"
    return (
        """
        WHERE users.username LIKE ?
           OR users.nickname LIKE ?
           OR users.grade LIKE ?
           OR users.program LIKE ?
           OR CAST(users.id AS TEXT) LIKE ?
        """,
        (like_query, nickname_query, like_query, like_query, like_query),
    )


def count_admin_users(request: Request, search_query: str = "") -> int:
    where_sql, params = admin_user_filter(search_query)
    row = get_db(request).execute(
        f"SELECT COUNT(*) AS count FROM users {where_sql}", params
    ).fetchone()
    return int(row["count"])


def get_admin_users(
    request: Request,
    search_query: str = "",
    *,
    limit: int = ADMIN_PAGE_SIZE_DEFAULT,
    offset: int = 0,
) -> list[sqlite3.Row]:
    sql = """
    SELECT
        users.id,
        users.username,
        users.nickname,
        users.grade,
        users.program,
        users.is_admin,
        users.is_active,
        users.created_at,
        users.sub,
        (
            SELECT COUNT(*) FROM mood_entries
            WHERE mood_entries.user_id = users.id
        ) + (
            SELECT COUNT(*) FROM legacy_mood_entries
            WHERE legacy_mood_entries.user_id = users.id
        ) AS entry_count,
        (
            SELECT MAX(created_at)
            FROM (
                SELECT created_at FROM mood_entries
                WHERE mood_entries.user_id = users.id
                UNION ALL
                SELECT created_at FROM legacy_mood_entries
                WHERE legacy_mood_entries.user_id = users.id
            )
        ) AS latest_entry_at
    FROM users
    """
    where_sql, params = admin_user_filter(search_query)
    sql += where_sql

    sql += """
    ORDER BY users.created_at DESC, users.id DESC
    LIMIT ? OFFSET ?
    """
    return get_db(request).execute(sql, (*params, limit, offset)).fetchall()


def get_admin_user(request: Request, user_id: int) -> sqlite3.Row | None:
    db = get_db(request)
    return db.execute(
        """
        SELECT
            users.id,
            users.username,
            users.nickname,
            users.grade,
            users.program,
            users.is_admin,
            users.is_active,
            users.created_at,
            users.sub,
            (
                SELECT COUNT(*) FROM mood_entries
                WHERE mood_entries.user_id = users.id
            ) + (
                SELECT COUNT(*) FROM legacy_mood_entries
                WHERE legacy_mood_entries.user_id = users.id
            ) AS entry_count,
            (
                SELECT MAX(created_at)
                FROM (
                    SELECT created_at FROM mood_entries
                    WHERE mood_entries.user_id = users.id
                    UNION ALL
                    SELECT created_at FROM legacy_mood_entries
                    WHERE legacy_mood_entries.user_id = users.id
                )
            ) AS latest_entry_at
        FROM users
        WHERE users.id = ?
        """,
        (user_id,),
    ).fetchone()


def get_admin_user_records(
    request: Request,
    user_id: int,
    *,
    limit: int = ADMIN_PAGE_SIZE_DEFAULT,
    offset: int = 0,
) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    records = get_db(request).execute(
        """
        SELECT *
        FROM (
            SELECT
                0 AS record_group,
                id,
                user_id,
                panas_responses,
                positive_score,
                negative_score,
                mood_score,
                daily_note,
                entry_date,
                created_at,
                NULL AS source_entry_id,
                NULL AS mood_emoji,
                NULL AS reason,
                NULL AS archived_at
            FROM mood_entries
            WHERE user_id = ?
            UNION ALL
            SELECT
                1 AS record_group,
                id,
                user_id,
                NULL AS panas_responses,
                NULL AS positive_score,
                NULL AS negative_score,
                NULL AS mood_score,
                NULL AS daily_note,
                entry_date,
                created_at,
                source_entry_id,
                mood_emoji,
                reason,
                archived_at
            FROM legacy_mood_entries
            WHERE user_id = ?
        ) AS records
        ORDER BY record_group ASC, created_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        (user_id, user_id, limit, offset),
    ).fetchall()
    entries = [record for record in records if record["record_group"] == 0]
    legacy_entries = [record for record in records if record["record_group"] == 1]
    return entries, legacy_entries


def parse_month(month_value: str | None) -> date:
    today = date.today()
    if not month_value:
        return today.replace(day=1)
    try:
        return datetime.strptime(month_value, "%Y-%m").date().replace(day=1)
    except ValueError:
        return today.replace(day=1)


def adjacent_months(selected_month: date) -> tuple[str, str]:
    year = selected_month.year
    month = selected_month.month
    if month == 1:
        prev_date = date(year - 1, 12, 1)
    else:
        prev_date = date(year, month - 1, 1)

    if month == 12:
        next_date = date(year + 1, 1, 1)
    else:
        next_date = date(year, month + 1, 1)

    return prev_date.strftime("%Y-%m"), next_date.strftime("%Y-%m")


def build_calendar(request: Request, user_id: int, selected_month: date):
    first_day = selected_month
    _, days_in_month = calendar.monthrange(first_day.year, first_day.month)
    last_day = date(first_day.year, first_day.month, days_in_month)

    db = get_db(request)
    entries = db.execute(
        """
        SELECT
            id,
            panas_responses,
            positive_score,
            negative_score,
            mood_score,
            entry_date,
            created_at
        FROM mood_entries
        WHERE user_id = ? AND entry_date BETWEEN ? AND ?
        ORDER BY entry_date ASC, id ASC
        """,
        (user_id, first_day.isoformat(), last_day.isoformat()),
    ).fetchall()

    legacy_entries = db.execute(
        """
        SELECT
            id,
            source_entry_id,
            mood_emoji,
            reason,
            entry_date,
            created_at
        FROM legacy_mood_entries
        WHERE user_id = ? AND entry_date BETWEEN ? AND ?
        ORDER BY entry_date ASC, created_at ASC, id ASC
        """,
        (user_id, first_day.isoformat(), last_day.isoformat()),
    ).fetchall()

    latest_by_day: dict[str, dict[str, Any]] = {}
    for entry in legacy_entries:
        latest_by_day[entry["entry_date"]] = {
            **dict(entry),
            "record_type": "legacy",
        }
    for entry in entries:
        latest_by_day[entry["entry_date"]] = {
            **dict(entry),
            "record_type": "panas",
        }

    month_entries = list(latest_by_day.values())
    month_days = calendar.Calendar(firstweekday=0).monthdatescalendar(
        first_day.year,
        first_day.month,
    )
    today = date.today()

    rows = []
    for week in month_days:
        rows.append(
            [
                {
                    "date": day,
                    "in_month": day.month == first_day.month,
                    "is_today": day == today,
                    "entry": latest_by_day.get(day.isoformat()),
                }
                for day in week
            ]
        )

    return rows, month_entries


app = create_app()


if __name__ == "__main__":
    host = os.environ.get("MOOD_HOST", "127.0.0.1")
    port = int(os.environ.get("MOOD_PORT", "5000"))
    reload = os.environ.get("FASTAPI_RELOAD") == "1"
    if reload:
        uvicorn.run("main:app", host=host, port=port, reload=True)
    else:
        uvicorn.run(app, host=host, port=port)
