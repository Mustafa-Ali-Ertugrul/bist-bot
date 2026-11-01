"""Flask JSON API entry point with authentication and rate limiting."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from functools import wraps
from typing import Any, cast

from flask import (
    Flask,
    Response,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
)
from flask_cors import CORS
from flask_jwt_extended import (
    JWTManager,
    create_access_token,
    get_jwt,
    get_jwt_identity,
    jwt_required,
    set_access_cookies,
    unset_jwt_cookies,
    verify_jwt_in_request,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.utils import safe_join

from bist_bot.app_logging import configure_logging, get_logger
from bist_bot.app_metrics import render_metrics
from bist_bot.auth.passwords import hash_password, verify_and_rehash_password
from bist_bot.config.settings import settings
from bist_bot.contracts import (
    DataFetcherProtocol,
    SignalRepositoryProtocol,
    SilentNotifier,
    StrategyEngineProtocol,
)
from bist_bot.dependencies import AppContainer, get_default_container
from bist_bot.indicators import (
    TechnicalIndicators,
    _indicator_settings_fingerprint,
    cached_add_all,
    clear_force_refresh_caches,
)
from bist_bot.locales import get_message
from bist_bot.risk.circuit_breaker import CircuitBreaker
from bist_bot.scanner import ScanService
from bist_bot.subscription import (
    PAID_PLANS,
    VALID_PLANS,
    is_subscription_active,
    normalize_plan,
    plan_price_try,
    subscription_status,
    utcnow,
)

TR = timezone(timedelta(hours=3))
logger = get_logger(__name__, component="dashboard")


def safe_join_static(directory: str, *untrusted: str) -> str | None:
    """Cross-platform traversal guard for the static gzip fast-path.

    Werkzeug's ``safe_join`` only treats ``\\`` as a separator on Windows
    (``_os_alt_seps`` is OS-dependent), so a ``..\\..\\`` payload sails
    through on Linux CI while being a live traversal on Windows dev
    machines. Normalizing backslashes to ``/`` first makes the guard
    identical on every platform: ``\\`` is never a legal static asset
    character, only an evasion attempt.
    """
    normalized = [str(part).replace("\\", "/") for part in untrusted]
    return safe_join(directory, *normalized)


def precompressed_is_fresh(gz_path: str | None, source_path: str | None) -> bool:
    """A pre-compressed asset is usable only when it is not older than its source.

    The .gz is a build artifact of the plain asset: if the asset was edited
    after the .gz was produced, the .gz serves stale bytes (old JS/CSS) to
    every gzip-accepting browser. The fast-path must then skip it and let the
    transparent compression below serve the current content instead.
    """
    if not gz_path or not source_path:
        return False
    try:
        if os.path.getmtime(gz_path) < os.path.getmtime(source_path):
            return False
        return os.path.isfile(gz_path)
    except OSError:
        return False


def _round_value(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


_DUMMY_PASSWORD = secrets.token_urlsafe(24)
_DUMMY_HASH = hash_password(_DUMMY_PASSWORD)

# --- /api/stats response cache -------------------------------------------
# Serves the (identical) dashboard counter payload for a short window instead
# of re-running the stats/scan/recent-signals queries on every poll. It sits
# INSIDE the view body, so both @jwt_required() and @require_active_subscription
# have already rejected unauthenticated / lapsed callers before a hit is
# possible — the cache never bypasses an auth gate.
_API_STATS_CACHE_TTL_S = 30.0
_api_stats_cache_lock = threading.Lock()
_api_stats_cache: dict[str, Any] = {}


def _clear_api_stats_cache() -> None:
    """Drop the /api/stats cache (tests and post-write freshness)."""
    with _api_stats_cache_lock:
        _api_stats_cache.clear()


# --- /api/analyze indicator cache ----------------------------------------
# Content-keyed FIFO so force_refresh / repeated analyze polls re-use the
# expensive add_all+get_snapshot when the fetched frame is unchanged.
_ANALYZE_INDICATORS_CACHE_MAX = 128
_analyze_indicators_cache_lock = threading.Lock()
_analyze_indicators_cache: OrderedDict[tuple, Any] = OrderedDict()


def _clear_analyze_indicators_cache() -> None:
    """Drop the /api/analyze indicator cache (tests and post-write freshness)."""
    with _analyze_indicators_cache_lock:
        _analyze_indicators_cache.clear()


def _cached_analyze_add_all(df: Any, ticker: str) -> Any:
    """``TechnicalIndicators().add_all`` with a content-keyed FIFO cache (D4 pattern)."""
    key = None
    try:
        if df is not None and not getattr(df, "empty", True):
            first_close = float(df["close"].iloc[0])
            last_close = float(df["close"].iloc[-1])
            if math.isfinite(first_close) and math.isfinite(last_close):
                key = (ticker, len(df), first_close, last_close, _indicator_settings_fingerprint())
    except Exception:
        key = None
    if key is not None:
        with _analyze_indicators_cache_lock:
            cached = _analyze_indicators_cache.get(key)
            if cached is not None:
                _analyze_indicators_cache.move_to_end(key)
                return cached
    # Shared content memo under the local D4 wrapper: cross-module hits
    # (whale/analyze/signal_card) reuse the same frame without recompute.
    result = cached_add_all(df, ticker)
    if key is not None and result is not None and not getattr(result, "empty", True):
        with _analyze_indicators_cache_lock:
            _analyze_indicators_cache[key] = result
            _analyze_indicators_cache.move_to_end(key)
            while len(_analyze_indicators_cache) > _ANALYZE_INDICATORS_CACHE_MAX:
                _analyze_indicators_cache.popitem(last=False)
    return result


# --- rbac_access_granted audit throttle -----------------------------------
# Granted-access audit rows are pure success telemetry and dominate the audit
# table (one INSERT per authenticated request). Persist at most one row per
# identity per window; the structured log line is still emitted every time, so
# no observability is lost — only the duplicate INSERTs.
_RBAC_GRANTED_AUDIT_INTERVAL_S = 60.0
_rbac_granted_audit_written_at: dict[str, float] = {}


def _clear_rbac_granted_audit_throttle() -> None:
    """Reset the granted-audit throttle (tests start from a clean slate)."""
    _rbac_granted_audit_written_at.clear()


def _should_write_rbac_granted_audit(identity: str) -> bool:
    now = time.monotonic()
    key = identity or ""
    last = _rbac_granted_audit_written_at.get(key)
    if last is not None and (now - last) < _RBAC_GRANTED_AUDIT_INTERVAL_S:
        return False
    _rbac_granted_audit_written_at[key] = now
    return True


def _mask_email(email: str) -> str:
    """Log-safe email representation: `ab***@domain.tld` (no PII in logs)."""
    if not email:
        return ""
    local, sep, domain = email.partition("@")
    if not sep:
        return email[:2] + "***" if len(email) > 2 else "***"
    visible = local[:2] + "***" if len(local) > 2 else local + "***"
    return f"{visible}@{domain}"


def _coerce_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return default if value is None else int(value)
    except (TypeError, ValueError):
        return default


def _empty_rejection_breakdown(scan_id: str = "") -> dict[str, Any]:
    return {
        "total_rejections": 0,
        "by_reason": [],
        "by_stage": [],
        "scan_id": scan_id,
    }


def _normalize_rejection_breakdown(payload: Any, *, scan_id: str = "") -> dict[str, Any]:
    if not isinstance(payload, dict):
        return _empty_rejection_breakdown(scan_id=scan_id)

    resolved_scan_id = str(payload.get("scan_id", scan_id) or scan_id or "")

    def _normalize_rows(rows: Any, key_name: str) -> list[dict[str, Any]]:
        if not isinstance(rows, list):
            return []
        normalized: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            key = str(row.get(key_name, "") or "")
            count = _coerce_int(row.get("count", 0))
            if not key or count <= 0:
                continue
            normalized.append({key_name: key, "count": count})
        return normalized

    by_reason = _normalize_rows(payload.get("by_reason", []), "reason_code")
    by_stage = _normalize_rows(payload.get("by_stage", []), "stage")
    total_rejections = _coerce_int(payload.get("total_rejections", 0))
    if total_rejections <= 0:
        total_rejections = sum(int(item["count"]) for item in by_reason)

    return {
        "total_rejections": total_rejections,
        "by_reason": by_reason,
        "by_stage": by_stage,
        "scan_id": resolved_scan_id,
    }


def _summary_entry(rows: list[dict[str, Any]], key_name: str) -> dict[str, Any]:
    if not rows:
        return {key_name: "", "count": 0}
    first = rows[0]
    return {
        key_name: str(first.get(key_name, "") or ""),
        "count": _coerce_int(first.get("count", 0)),
    }


def _build_scan_history_payload(scan_rows: list[dict[str, Any]], limit: int) -> dict[str, Any]:
    reason_totals: dict[str, int] = {}
    stage_totals: dict[str, int] = {}
    normalized_scans: list[dict[str, Any]] = []
    total_scanned = 0
    total_rejections = 0

    for row in scan_rows:
        if not isinstance(row, dict):
            continue
        scan_id = str(row.get("scan_id", "") or "")
        scanned = _coerce_int(row.get("total_scanned", 0))
        generated = _coerce_int(row.get("signals_generated", 0))
        actionable = _coerce_int(row.get("actionable", 0))
        breakdown = _normalize_rejection_breakdown(
            row.get("rejection_breakdown", {}), scan_id=scan_id
        )
        scan_rejections = _coerce_int(breakdown.get("total_rejections", 0))
        total_scanned += max(scanned, 0)
        total_rejections += max(scan_rejections, 0)

        by_reason = list(breakdown.get("by_reason", []))
        by_stage = list(breakdown.get("by_stage", []))
        for item in by_reason:
            reason_code = str(item.get("reason_code", "") or "")
            count = _coerce_int(item.get("count", 0))
            if reason_code and count > 0:
                reason_totals[reason_code] = reason_totals.get(reason_code, 0) + count
        for item in by_stage:
            stage = str(item.get("stage", "") or "")
            count = _coerce_int(item.get("count", 0))
            if stage and count > 0:
                stage_totals[stage] = stage_totals.get(stage, 0) + count

        normalized_scans.append(
            {
                "scan_id": scan_id,
                "timestamp": row.get("timestamp"),
                "total_scanned": scanned,
                "signals_generated": generated,
                "actionable": actionable,
                "total_rejections": scan_rejections,
                "rejection_rate": round((scan_rejections / scanned) * 100, 1)
                if scanned > 0
                else 0.0,
                "top_reason": _summary_entry(by_reason, "reason_code"),
                "top_stage": _summary_entry(by_stage, "stage"),
            }
        )

    by_reason = sorted(
        (
            {"reason_code": reason_code, "count": count}
            for reason_code, count in reason_totals.items()
        ),
        key=lambda item: (-int(item["count"]), str(item["reason_code"])),
    )
    by_stage = sorted(
        ({"stage": stage, "count": count} for stage, count in stage_totals.items()),
        key=lambda item: (-int(item["count"]), str(item["stage"])),
    )

    return {
        "window_size": limit,
        "returned_scans": len(normalized_scans),
        "average_rejection_rate": round((total_rejections / total_scanned) * 100, 1)
        if total_scanned > 0
        else 0.0,
        "by_reason": by_reason,
        "by_stage": by_stage,
        "scans": normalized_scans,
    }


def _cors_origins() -> list[str]:
    return [origin for origin in settings.CORS_ORIGINS if origin and origin != "*"]


def _safe_json_payload() -> dict[str, Any]:
    raw = request.get_json(silent=True)
    return raw if isinstance(raw, dict) else {}


_COMPACT_SNAPSHOT_KEYS = ("close", "low", "high", "rsi")


def _compact_analyze_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Trim analyze response to what the UI renders (opt-in via ?compact=1).

    Charts use price_data; header uses snapshot close/low/high/rsi; detail
    uses signal score/stop/target. Full reasons list and auxiliary snapshot
    indicators are never read client-side.
    """
    out = dict(payload)
    sig = out.get("signal")
    if isinstance(sig, dict):
        sig = dict(sig)
        reasons = sig.get("reasons")
        if isinstance(reasons, list):
            sig["reasons"] = reasons[:1]
        out["signal"] = sig
    snap = out.get("snapshot")
    if isinstance(snap, dict):
        out["snapshot"] = {k: snap[k] for k in _COMPACT_SNAPSHOT_KEYS if k in snap}
    return out


def _apply_bars_limit(payload: dict[str, Any]) -> dict[str, Any]:
    """Trim price_data to the last N bars (opt-in via ?bars=N, 5..120).

    Charts render at most the last 30 bars; callers that only draw charts
    can halve the payload. Applied after cache store/load so the shared
    analysis cache always keeps the full 60-bar series.
    """
    raw_bars = request.args.get("bars", type=int)
    if raw_bars is None:
        return payload
    n = max(5, min(raw_bars, 120))
    bars = payload.get("price_data")
    if isinstance(bars, list) and len(bars) > n:
        payload = dict(payload)
        payload["price_data"] = bars[-n:]
    return payload


def _derive_session_secret(jwt_secret: str) -> str:
    """Flask session key for deployments without an explicit ``SECRET_KEY``.

    Never reuse the JWT signing key as-is: a value signed for one purpose must
    not verify under the other. The derived key is a one-way hash with a
    distinct prefix, so it is stable across restarts yet independent from the
    JWT key.
    """
    return hashlib.sha256(
        b"bist_bot.flask_session.v1:" + jwt_secret.encode("utf-8")
    ).hexdigest()


def _auth_rate_limit_key() -> str:
    """Per-account + per-IP rate-limit bucket for login/register.

    AppSec (Round 17): the email component is the REAL login throttle.
    Verified against the installed gunicorn (26.x) source: REMOTE_ADDR is
    the TCP peer only — X-Forwarded-For never rewrites it (no ProxyFix in
    this app), so XFF spoofing cannot move a request to a fresh bucket.
    Conversely, behind Cloud Run all clients share the frontend peer IP,
    so the IP component collapses: per-email binding is what keeps one
    account capped at 5/min regardless. Never drop the email part.
    """
    payload = _safe_json_payload()
    email = str(payload.get("email", "")).strip().lower()
    remote_addr = get_remote_address()
    if email:
        return f"{remote_addr}:{email}"
    return str(remote_addr)


def _ip_rate_limit_key() -> str:
    """Per-IP-only bucket stacked onto login/register.

    AppSec: the per-email key above caps one account, but an attacker rotating
    email addresses would get a fresh bucket per address (credential stuffing).
    This second, coarser cap bounds the whole host instead. The limit is kept
    generous because behind a shared frontend proxy every client looks like one
    peer address.
    """
    return str(get_remote_address())


def _client_rate_limit_key() -> str:
    """Per-user rate-limit bucket via VERIFIED JWT identity, IP fallback.

    AppSec finding #21: on Cloud Run every client shares the frontend proxy
    peer IP, so IP-based keys collapse all users into one shared bucket (a
    busy trader could lock everyone out of /api/scan, order-intent resolve,
    etc.). Keying on the JWT identity fixes the bucket per authenticated
    user, independent of the deployment topology.

    Rules (do not weaken):
    - Identity MUST come from verify_jwt_in_request (HMAC signature +
      expiry + blocklist verified). Parsing the raw Authorization header
      would let attackers rotate fake identities to evade every bucket.
    - Runs in flask-limiter's before_request, i.e. BEFORE the route's
      @jwt_required(): hence the optional self-verification here
      (same pattern as api_auth_logout). optional=True returns None when
      no token is present — anonymous requests stay IP-keyed.
    - Broad except is intentional: expired/invalid tokens, revoked JTIs,
      and cookie-CSRF errors (unsafe methods with cookie location) all
      raise here. The key function must NEVER raise — fall back to the
      (possibly collapsed) IP bucket; the route itself still returns the
      proper 401/422 for those requests.
    """
    try:
        verify_jwt_in_request(optional=True)
        identity = get_jwt_identity()
    except Exception:  # never break limit evaluation
        identity = None
    if identity:
        return f"user:{identity}"
    return str(get_remote_address())


def create_dashboard_app(
    fetcher: DataFetcherProtocol,
    engine: StrategyEngineProtocol,
    db: SignalRepositoryProtocol,
    broker: Any | None = None,
    circuit_breaker: CircuitBreaker | None = None,
) -> Flask:
    """Create the authenticated Flask API application."""
    settings.require_security_config()

    from pathlib import Path

    base_dir = Path(__file__).resolve().parent
    app = Flask(
        __name__,
        template_folder=str(base_dir / "templates"),
        static_folder=str(base_dir / "static"),
    )
    app.config["fetcher"] = fetcher
    app.config["engine"] = engine
    app.config["db"] = db
    app.config["broker"] = broker
    app.config["circuit_breaker"] = circuit_breaker
    app.config["SECRET_KEY"] = settings.SECRET_KEY or _derive_session_secret(
        settings.JWT_SECRET_KEY
    )
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Strict"
    app.config["SESSION_COOKIE_SECURE"] = settings.JWT_COOKIE_SECURE
    app.config["JWT_SECRET_KEY"] = settings.JWT_SECRET_KEY
    app.config["JWT_ALGORITHM"] = "HS256"
    app.config["JWT_DECODE_ALGORITHMS"] = ["HS256"]
    access_token_minutes = max(1, min(int(settings.JWT_ACCESS_TOKEN_MINUTES), 15))
    app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(minutes=access_token_minutes)
    # HttpOnly UI cookie is the server-side authority for /ui/* page renders.
    # /api/* accepts either Authorization Bearer header OR HttpOnly cookie.
    # AppSec (Round 20): JWT_TOKEN_LOCATION includes both "headers" and "cookies".
    # When a cookie is used for unsafe methods (POST/PUT/PATCH/DELETE),
    # Flask-JWT-Extended automatically requires the double-submit X-CSRF-TOKEN
    # header matching the non-HttpOnly csrf_access_token cookie. Header-based
    # Bearer auth (the primary API client path) bypasses the cookie CSRF check
    # because headers cannot be forged cross-site without CORS permission.
    app.config["JWT_TOKEN_LOCATION"] = ["headers", "cookies"]
    app.config["JWT_COOKIE_CSRF_PROTECT"] = True
    app.config["JWT_COOKIE_HTTPONLY"] = True
    app.config["JWT_COOKIE_SAMESITE"] = "Strict"
    app.config["JWT_COOKIE_SECURE"] = settings.JWT_COOKIE_SECURE
    app.config["RATELIMIT_STORAGE_URI"] = settings.RATE_LIMIT_STORAGE_URI
    app.config["ALLOW_PUBLIC_REGISTRATION"] = settings.ALLOW_PUBLIC_REGISTRATION
    app.config["RBAC_MODE"] = settings.RBAC_MODE
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024  # 1MB payload cap to mitigate DoS

    jwt = JWTManager(app)
    # Revoked-JTI blocklist. AppSec (Round 17) bounds: in-memory, so a
    # restart clears it — acceptable because access tokens live at most
    # 15 min (JWT_ACCESS_TOKEN_EXPIRES cap) and the deployment is a single
    # worker / single instance (maxScale 1), so the store is consistent
    # within its lifetime. Do NOT rely on this for long-lived tokens.
    _REVOKED_JTIS: dict[str, float] = {}
    _REVOKED_LOCK = threading.Lock()

    def _revoke_jti(jti: str, exp: float) -> None:
        now = time.time()
        with _REVOKED_LOCK:
            # Purge expired entries to avoid memory leak
            expired = [k for k, v in _REVOKED_JTIS.items() if v <= now]
            for k in expired:
                _REVOKED_JTIS.pop(k, None)
            _REVOKED_JTIS[jti] = exp

    @jwt.token_in_blocklist_loader
    def check_if_token_revoked(_jwt_header: Any, jwt_payload: dict[str, Any]) -> bool:
        jti = jwt_payload.get("jti")
        if not jti:
            return False
        with _REVOKED_LOCK:
            return jti in _REVOKED_JTIS

    @jwt.revoked_token_loader
    def _custom_jwt_revoked(_jwt_header: Any, _jwt_payload: Any):
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Bu oturum kapatılmıştır. Lütfen tekrar giriş yapın.",
                }
            ),
            401,
        )

    @jwt.unauthorized_loader
    def _custom_jwt_unauthorized(_err_str: str):
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Oturum doğrulanmadı veya token eksik.",
                }
            ),
            401,
        )

    @jwt.expired_token_loader
    def _custom_jwt_expired(_jwt_header: Any, _jwt_payload: Any):
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Oturum süresi doldu. Lütfen tekrar giriş yapın.",
                }
            ),
            401,
        )

    @jwt.invalid_token_loader
    def _custom_jwt_invalid(_err_str: str):
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Geçersiz oturum anahtarı.",
                }
            ),
            422,
        )

    # AppSec finding #21: default key is the verified JWT identity (per-user
    # buckets behind Cloud Run's shared frontend IP); anonymous requests fall
    # back to remote_addr. See _client_rate_limit_key above.
    limiter = Limiter(_client_rate_limit_key, app=app, default_limits=["60 per minute"])
    CORS(app, resources={r"/api/*": {"origins": _cors_origins()}})

    def get_fetcher() -> DataFetcherProtocol:
        return cast(DataFetcherProtocol, app.config["fetcher"])

    def get_engine() -> StrategyEngineProtocol:
        return cast(StrategyEngineProtocol, app.config["engine"])

    def get_db() -> SignalRepositoryProtocol:
        return cast(SignalRepositoryProtocol, app.config["db"])

    def get_broker() -> Any | None:
        return app.config["broker"]

    def _request_id() -> str:
        existing = getattr(g, "request_id", None)
        if existing:
            return str(existing)
        supplied = request.headers.get("X-Request-ID", "").strip()
        if supplied and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", supplied):
            g.request_id = supplied
        else:
            g.request_id = secrets.token_hex(12)
        return str(g.request_id)

    def _write_security_audit(event_type: str, details: dict[str, Any]) -> None:
        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return
        try:
            with manager.engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO audit_trail "
                        "(timestamp, event_type, agent_state, details, trigger_source, created_at) "
                        "VALUES (:timestamp, :event_type, :agent_state, :details, "
                        ":trigger_source, :created_at)"
                    ),
                    {
                        "timestamp": datetime.now(UTC),
                        "event_type": event_type,
                        "agent_state": "security",
                        "details": json.dumps(details, ensure_ascii=False, default=str),
                        "trigger_source": "http",
                        "created_at": datetime.now(UTC),
                    },
                )
        except SQLAlchemyError:
            logger.exception("security_audit_write_failed", event_type=event_type)

    def _db_user_for_identity(identity: str) -> dict[str, Any] | None:
        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return None
        try:
            user_id = int(identity)
        except (TypeError, ValueError):
            return None
        try:
            with manager.engine.connect() as conn:
                row = (
                    conn.execute(
                        text("SELECT id, email, role FROM users WHERE id = :id LIMIT 1"),
                        {"id": user_id},
                    )
                    .mappings()
                    .first()
                )
        except SQLAlchemyError:
            logger.exception("rbac_user_lookup_failed", user_id=user_id)
            raise
        return dict(row) if row is not None else None

    def require_roles(*allowed_roles: str):
        """Require a current DB role, with a warn-only migration mode."""

        allowed = frozenset(allowed_roles)

        def decorator(view):
            @wraps(view)
            def wrapped(*args, **kwargs):
                claims = get_jwt()
                claim_role = str(claims.get("role", "") or "").lower()
                identity = str(get_jwt_identity() or "")
                request_id = _request_id()
                try:
                    db_user = _db_user_for_identity(identity)
                except SQLAlchemyError:
                    logger.error(
                        "auth_identity_lookup_unavailable",
                        user_id=identity or None,
                        route=request.path,
                        request_id=request_id,
                    )
                    return jsonify(
                        {"status": "error", "message": "Identity store unavailable"}
                    ), 503
                if db_user is None:
                    audit_details = {
                        "user_id": identity or None,
                        "claim_role": claim_role or None,
                        "db_role": None,
                        "route": request.path,
                        "request_id": request_id,
                        "allowed_roles": sorted(allowed),
                    }
                    logger.warning("auth_identity_unresolved", **audit_details)
                    _write_security_audit("auth_identity_unresolved", audit_details)
                    return jsonify({"status": "error", "message": "Authentication required"}), 401
                db_role = str((db_user or {}).get("role", "") or "").lower()
                authorized = bool(claim_role in allowed and db_role in allowed)
                g.rbac_authorized = authorized
                audit_details = {
                    "user_id": identity or None,
                    "claim_role": claim_role or None,
                    "db_role": db_role or None,
                    "route": request.path,
                    "request_id": request_id,
                    "allowed_roles": sorted(allowed),
                }
                if not authorized:
                    # Fail closed. "warn" is the single explicit migration
                    # opt-in; every other value (including an unset or unknown
                    # one) denies the request.
                    mode = str(app.config.get("RBAC_MODE", "enforce") or "enforce").lower()
                    warn_only = mode == "warn"
                    event_type = "rbac_would_deny" if warn_only else "rbac_access_denied"
                    logger.warning(
                        event_type,
                        **audit_details,
                    )
                    _write_security_audit(event_type, audit_details)
                    if not warn_only:
                        return jsonify({"status": "error", "message": "Forbidden"}), 403
                else:
                    logger.info(
                        "rbac_access_granted",
                        **audit_details,
                    )
                    # Success telemetry only: throttle the INSERT (one row per
                    # identity per window) while logging every occurrence.
                    if _should_write_rbac_granted_audit(identity):
                        _write_security_audit("rbac_access_granted", audit_details)
                return view(*args, **kwargs)

            return wrapped

        return decorator

    def _get_request_user() -> dict[str, Any] | None:
        """Load id/role/plan columns for the current JWT identity (or None)."""
        identity = str(get_jwt_identity() or "")
        manager = getattr(get_db(), "manager", None)
        if not identity or manager is None:
            return None
        try:
            user_id = int(identity)
        except (TypeError, ValueError):
            return None
        try:
            with manager.engine.connect() as conn:
                row = (
                    conn.execute(
                        text(
                            "SELECT id, email, role, plan, plan_expires_at "
                            "FROM users WHERE id = :id LIMIT 1"
                        ),
                        {"id": user_id},
                    )
                    .mappings()
                    .first()
                )
        except SQLAlchemyError:
            logger.exception("subscription_user_lookup_failed", user_id=user_id)
            return None
        return dict(row) if row is not None else None

    def require_active_subscription():
        """API gate factory: 401 when identity unknown, 402 + sub_expired when lapsed.

        Must sit *inside* @jwt_required() so unauthenticated callers still
        get 401 (login problem) instead of 402 (subscription problem).
        """

        def decorator(view):
            @wraps(view)
            def wrapped(*args, **kwargs):
                user = _get_request_user()
                if user is None:
                    return jsonify({"status": "error", "message": "Authentication required"}), 401
                if not is_subscription_active(user):
                    logger.info("subscription_gate_blocked_api", route=request.path)
                    return jsonify(
                        {
                            "status": "error",
                            "code": "sub_expired",
                            "message": "Aktif aboneliğiniz bulunmuyor.",
                        }
                    ), 402
                g.subscription_user = user
                return view(*args, **kwargs)

            return wrapped

        return decorator

    def _subscription_required_ui(view):
        """Page gate: expired subscriptions bounce to /ui/billing (302)."""

        @wraps(view)
        def wrapped(*args, **kwargs):
            user = _get_request_user()
            if user is None:
                resp = redirect("/login", code=302)
                resp.delete_cookie("access_token_cookie", path="/")
                return resp
            if not is_subscription_active(user):
                logger.info("subscription_gate_blocked_ui", route=request.path)
                return redirect("/ui/billing", code=302)
            return view(*args, **kwargs)

        return wrapped

    def _admin_required_ui(view):
        """Admin-only page gate: non-admins bounce to /ui/beta (302)."""

        @wraps(view)
        def wrapped(*args, **kwargs):
            user = _get_request_user()
            if user is None:
                resp = redirect("/login", code=302)
                resp.delete_cookie("access_token_cookie", path="/")
                return resp
            if str(user.get("role") or "").lower() != "admin":
                logger.warning("admin_ui_forbidden", route=request.path)
                return redirect("/ui/beta", code=302)
            return view(*args, **kwargs)

        return wrapped

    def _admin_only_api(view):
        """Hard admin-only API gate (independent of RBAC_MODE).

        Signal payloads contain buy/sell levels and must never reach a
        non-admin account, so this decorator denies with 403 regardless of
        RBAC_MODE (it is not affected by the "warn" migration mode).
        """

        @wraps(view)
        def wrapped(*args, **kwargs):
            user = _get_request_user()
            if user is None:
                return jsonify({"status": "error", "message": "Authentication required"}), 401
            if str(user.get("role") or "").lower() != "admin":
                logger.warning("admin_api_forbidden", route=request.path)
                return jsonify({"status": "error", "message": "Forbidden"}), 403
            return view(*args, **kwargs)

        return wrapped

    def get_scan_service() -> ScanService:
        factory = app.config.get("scan_service_factory")
        if callable(factory):
            return factory()
        scan_settings = settings.replace()
        if has_request_context() and getattr(g, "rbac_authorized", True) is False:
            scan_settings = scan_settings.replace(AUTO_EXECUTE_ENABLED=False, AUTO_EXECUTE=False)
        return ScanService(
            get_fetcher(),
            get_engine(),
            SilentNotifier(),
            get_db(),
            broker=get_broker(),
            settings=scan_settings,
            circuit_breaker=app.config.get("circuit_breaker"),
        )

    # Process-level state to track actively executing scan jobs with an auto-expiring lease
    _scan_lock = threading.Lock()
    _scan_started_at = [0.0]

    def _acquire_scan_lock() -> bool:
        now = time.time()
        with _scan_lock:
            max_scan_dur = float(getattr(settings, "SCAN_TIMEOUT_SECONDS", 180)) + 10.0
            if _scan_started_at[0] > 0 and (now - _scan_started_at[0]) < max_scan_dur:
                return False
            _scan_started_at[0] = now
            return True

    def _release_scan_lock() -> None:
        with _scan_lock:
            _scan_started_at[0] = 0.0

    _benchmark_cache: dict[str, Any] = {
        "timestamp": 0.0,
        "data": {
            "USDTRY": {"val": 48.47, "chg": 0.05},
            "XU100": {"val": 14531.31, "chg": 0.87},
            "XU030": {"val": 17344.75, "chg": 1.41},
            "BIST_VOL": "118.6B Adet",
        },
    }
    _benchmark_updating = threading.Event()

    def _refresh_benchmarks_background() -> None:
        if _benchmark_updating.is_set():
            return
        _benchmark_updating.set()

        def _worker():
            try:
                import yfinance as yf

                tickers = {"XU100": "XU100.IS", "XU030": "XU030.IS", "USDTRY": "USDTRY=X"}
                res: dict[str, Any] = {}
                for k, sym in tickers.items():
                    try:
                        h = yf.Ticker(sym).history(period="5d", interval="1d")
                        if h is not None and not h.empty and len(h) >= 2:
                            last = float(h["Close"].iloc[-1])
                            prev = float(h["Close"].iloc[-2])
                            pct = ((last - prev) / prev) * 100
                            res[k] = {"val": round(last, 2), "chg": round(pct, 2)}
                        elif h is not None and not h.empty:
                            last = float(h["Close"].iloc[-1])
                            res[k] = {"val": round(last, 2), "chg": 0.0}
                        if sym == "XU100.IS" and h is not None and not h.empty:
                            vols = [float(v) for v in h["Volume"] if float(v) > 0]
                            if vols and vols[-1] > 0:
                                # yfinance reports traded contracts/shares for the
                                # index, not TL turnover -- do not label it as TL.
                                res["BIST_VOL"] = f"{vols[-1] / 1e9:.1f}B Adet"
                    except Exception:
                        pass
                if res:
                    _benchmark_cache["timestamp"] = time.time()
                    _benchmark_cache["data"].update(res)
            except Exception:
                pass
            try:
                # Pre-warm history cache for the most-viewed tickers so the
                # first /api/analyze click never pays a cold-fetch (~600ms).
                # Respects fetcher TTLs: no-ops when cache entries are fresh.
                fetcher = get_fetcher()
                for sym, period, interval in (
                    ("THYAO.IS", "6mo", "1d"),
                    ("ASELS.IS", "6mo", "1d"),
                    ("KCHOL.IS", "6mo", "1d"),
                    ("THYAO.IS", "3mo", "60m"),
                ):
                    try:
                        fetcher.fetch_single(sym, period=period, interval=interval)
                    except Exception:
                        pass
            except Exception:
                pass
            finally:
                _benchmark_updating.clear()

        t = threading.Thread(target=_worker, daemon=True, name="benchmarks-bg-refresh")
        t.start()

    def _get_live_benchmarks() -> dict[str, Any]:
        now = time.time()
        if now - float(_benchmark_cache.get("timestamp", 0.0)) > 90.0:
            _refresh_benchmarks_background()
        return cast(dict[str, Any], _benchmark_cache["data"])

    def authenticate_user(email: str, password: str) -> dict[str, Any] | None:
        logger.info("verify_admin_start", email=_mask_email(email))
        manager = getattr(get_db(), "manager", None)
        if manager is None:
            logger.warning("login_db_unavailable", email=_mask_email(email))
            return None
        try:
            logger.info("verify_admin_db_transaction_start", email=_mask_email(email))
            with manager.engine.begin() as conn:
                logger.info("verify_admin_select_user_start", email=_mask_email(email))
                row = (
                    conn.execute(
                        text(
                            "SELECT id, email, password_hash, role "
                            "FROM users WHERE email = :email LIMIT 1"
                        ),
                        {"email": email},
                    )
                    .mappings()
                    .first()
                )
                logger.info("verify_admin_select_user_end", email=_mask_email(email))
        except SQLAlchemyError as exc:
            logger.error("verify_admin_db_error", email=_mask_email(email), error=str(exc))
            return None
        if row is None:
            logger.info("login_user_not_found", email=_mask_email(email))
            verify_and_rehash_password(_DUMMY_PASSWORD, _DUMMY_HASH)
            return None
        logger.info("verify_admin_password_check_start", email=_mask_email(email))
        verified, upgraded_hash = verify_and_rehash_password(password, str(row["password_hash"]))
        logger.info("verify_admin_password_check_end", email=_mask_email(email))
        if not verified:
            logger.info("login_password_invalid", email=_mask_email(email))
            return None
        if upgraded_hash is not None:
            try:
                logger.info("verify_admin_hash_upgrade_start", email=_mask_email(email))
                with manager.engine.begin() as conn:
                    conn.execute(
                        text(
                            "UPDATE users SET password_hash = :password_hash, updated_at = :updated_at WHERE id = :id"
                        ),
                        {
                            "id": int(row["id"]),
                            "password_hash": upgraded_hash,
                            "updated_at": datetime.now(TR),
                        },
                    )
                logger.info("verify_admin_hash_upgrade_end", email=_mask_email(email))
            except SQLAlchemyError as exc:
                logger.warning(
                    "verify_admin_hash_upgrade_failed", email=_mask_email(email), error=str(exc)
                )
        logger.info("login_success", email=_mask_email(email))
        return {
            "id": int(row["id"]),
            "email": str(row["email"]),
            "role": str(row["role"] or "user").lower(),
        }

    def create_user(email: str, password: str) -> tuple[bool, str, dict[str, Any] | None]:
        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return False, get_message("api.register_error"), None
        parts = email.rsplit("@", 1)
        if len(parts) != 2 or not parts[0] or "." not in parts[1] or " " in email:
            return False, get_message("api.invalid_email"), None
        if len(password) < 12:
            return False, get_message("api.password_too_short"), None

        timestamp = datetime.now(TR)
        trial_hours = max(1, int(getattr(settings, "TRIAL_HOURS", 24) or 24))
        trial_ends_at = datetime.now(UTC) + timedelta(hours=trial_hours)
        try:
            with manager.engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO users (email, password_hash, role, plan, plan_expires_at, trial_ends_at, created_at, updated_at)
                        VALUES (:email, :password_hash, 'user', 'trial', :plan_expires_at, :trial_ends_at, :created_at, :updated_at)
                        """
                    ),
                    {
                        "email": email,
                        "password_hash": hash_password(password),
                        "plan_expires_at": trial_ends_at,
                        "trial_ends_at": trial_ends_at,
                        "created_at": timestamp,
                        "updated_at": timestamp,
                    },
                )
                user_id = int(
                    conn.execute(
                        text("SELECT id FROM users WHERE email = :email LIMIT 1"),
                        {"email": email},
                    ).scalar_one()
                )
        except IntegrityError:
            # AppSec (Round 19): do not disclose "email already exists" —
            # the message is generic so the register endpoint cannot be
            # used to enumerate account ownership.
            return False, get_message("api.email_already_exists"), None

        return True, "", {"id": user_id, "email": email, "role": "user"}

    @app.before_request
    def reject_weak_static_if_range():
        if request.path.startswith("/static/") and request.headers.get("If-Range", "").lstrip().startswith("W/"):
            request.environ.pop("HTTP_RANGE", None)
            request.environ.pop("HTTP_IF_RANGE", None)

    @app.after_request
    def add_security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        response.headers["Server"] = "BistBot"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["X-Request-ID"] = _request_id()
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "img-src 'self' data: https://lh3.googleusercontent.com; "
            "font-src 'self' data: https://fonts.gstatic.com; "
            "form-action 'self'; frame-ancestors 'none'"
        )

        if request.path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=3600"
        elif request.path.startswith("/api/"):
            # Personal data (alerts, links, portfolios) must never be cached.
            response.headers["Cache-Control"] = "no-store"
        elif response.content_type and "text/html" in response.content_type:
            # Pages are per-user dynamic shells (plan badge, gated content):
            # never let browsers heuristically cache them, otherwise users
            # keep seeing stale UI after deploys ("hala yok" class of bugs).
            response.headers["Cache-Control"] = "no-cache"

        # Pre-compressed asset fast-path: if client accepts gzip and a .gz
        # file was shipped alongside the asset, serve it directly without
        # re-compressing in Python. AppSec (Round 13/21): rel_path is derived
        # from request.path, so it MUST be validated with safe_join_static
        # against the static folder — os.path.join alone would allow
        # traversal sequences to escape, and bare werkzeug safe_join misses
        # backslash traversal on non-Windows hosts (OS-dependent _os_alt_seps).
        accepts_gzip = request.accept_encodings["gzip"] > 0
        complete_response = (
            response.status_code == 200
            and "Content-Range" not in response.headers
            and "Range" not in request.headers
        )
        c_type = response.headers.get("Content-Type", "").lower()
        compressible = any(
            ct in c_type
            for ct in ("text/", "application/json", "application/javascript", "image/svg+xml")
        )
        if request.path.startswith("/static/") or compressible:
            response.vary.add("Accept-Encoding")
        if request.path.startswith("/static/"):
            etag, _ = response.get_etag()
            if etag:
                response.set_etag(etag, weak=True)
        if (
            accepts_gzip
            and complete_response
            and not response.headers.get("Content-Encoding")
            and request.path.startswith("/static/")
        ):
            static_folder = app.static_folder
            if static_folder:
                rel_path = request.path[len("/static/") :].lstrip("/")
                safe_path = safe_join_static(static_folder, rel_path + ".gz")
                source_path = safe_join_static(static_folder, rel_path)
                if precompressed_is_fresh(safe_path, source_path):
                    try:
                        with open(safe_path, "rb") as f:
                            gz_bytes = f.read()
                        orig_type = response.headers.get("Content-Type")
                        response.set_data(gz_bytes)
                        response.direct_passthrough = False
                        response.headers["Content-Encoding"] = "gzip"
                        response.headers["Content-Length"] = str(len(gz_bytes))
                        if orig_type:
                            response.headers["Content-Type"] = orig_type
                        response.vary.add("Accept-Encoding")
                        return response
                    except OSError:
                        pass

        # Transparent Gzip compression for dynamic API JSON and template responses >= 512B
        if (
            accepts_gzip
            and complete_response
            and not response.direct_passthrough
            and "Content-Encoding" not in response.headers
        ):
            if compressible:
                body_bytes = response.get_data()
                if len(body_bytes) >= 512:
                    import gzip

                    compressed = gzip.compress(body_bytes, compresslevel=6)
                    response.set_data(compressed)
                    response.headers["Content-Encoding"] = "gzip"
                    response.headers["Content-Length"] = str(len(compressed))

        return response

    @app.errorhandler(400)
    def _handle_bad_request(e: Any):
        if request.path.startswith("/api/"):
            return jsonify({"status": "error", "message": "Geçersiz istek parametreleri."}), 400
        return e

    @app.errorhandler(404)
    def _handle_not_found(_e: Any):
        if request.path.startswith("/api/"):
            return jsonify(
                {"status": "error", "message": "İstenen kaynak veya endpoint bulunamadı."}
            ), 404
        target = "/login"
        try:
            verify_jwt_in_request(optional=True, locations=["cookies", "headers"])
            if _get_request_user() is not None:
                target = "/ui/screener" if _stock_access_allowed() else "/ui/beta"
        except Exception:
            target = "/login"
        return redirect(target, code=302)

    @app.errorhandler(405)
    def _handle_method_not_allowed(e: Any):
        if request.path.startswith("/api/"):
            return jsonify(
                {"status": "error", "message": "Bu endpoint için HTTP metodu desteklenmiyor."}
            ), 405
        return e

    @app.errorhandler(429)
    def _handle_rate_limit(_e: Any):
        return jsonify(
            {"status": "error", "message": "Çok fazla istek gönderildi. Lütfen biraz bekleyin."}
        ), 429

    @app.errorhandler(500)
    def _handle_internal_error(e: Any):
        logger.exception("unhandled_internal_server_error", path=request.path)
        if request.path.startswith("/api/"):
            return jsonify(
                {"status": "error", "message": "Sunucu içi beklenmeyen bir hata oluştu."}
            ), 500
        return e

    @app.route("/health")
    def health_check():
        """Liveness/readiness probe for Docker/Cloud Run.

        Checks DB connectivity, broker configuration, circuit breaker, and
        last successful scan timestamp when available.
        """
        circuit = app.config.get("circuit_breaker")
        db = get_db()
        db_ok = False
        try:
            db_ok = bool(db.ping())
        except Exception:
            db_ok = False

        broker = get_broker()
        broker_mode = str(getattr(settings, "BROKER_MODE", "") or settings.BROKER_PROVIDER).lower()
        broker_provider = str(getattr(settings, "BROKER_PROVIDER", "paper") or "paper").lower()
        broker_status = "ok"
        broker_detail = "unavailable" if broker is not None else "none"
        if broker is None:
            broker_status = "unconfigured"
        else:
            try:
                # Prefer lightweight auth probe when available; do not fail hard on paper.
                auth = getattr(broker, "authenticate", None)
                if (
                    callable(auth)
                    and broker_mode != "paper"
                    and broker_provider
                    not in {
                        "paper",
                        "",
                    }
                ):
                    ok = bool(auth())
                    broker_status = "ok" if ok else "auth_failed"
            except NotImplementedError:
                broker_status = "stub"
            except Exception:
                broker_status = "error"
                broker_detail = "unavailable"

        last_scan_at: str | None = None
        last_scan_age_seconds: float | None = None
        try:
            if hasattr(db, "get_latest_scan_log"):
                latest = db.get_latest_scan_log()
                if latest and latest.get("timestamp"):
                    last_scan_at = str(latest["timestamp"])
                    try:
                        raw_ts = latest["timestamp"]
                        if isinstance(raw_ts, datetime):
                            ts = raw_ts
                        else:
                            ts = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=UTC)
                        last_scan_age_seconds = round(
                            (datetime.now(UTC) - ts.astimezone(UTC)).total_seconds(),
                            1,
                        )
                    except (TypeError, ValueError):
                        last_scan_age_seconds = None
        except Exception:
            last_scan_at = None

        circuit_state = str(circuit.state) if circuit else "UNKNOWN"
        health = {
            "status": "healthy",
            "database": "ok" if db_ok else "error",
            "broker": {
                "status": broker_status,
                "mode": broker_mode,
                "provider": broker_provider,
                "detail": broker_detail,
            },
            "last_scan": {
                "timestamp": last_scan_at,
                "age_seconds": last_scan_age_seconds,
            },
            "version": "1.0.0",
            "timestamp": datetime.now(TR).isoformat(),
            "circuit_state": circuit_state,
        }
        if not db_ok or broker_status in {"error", "auth_failed"}:
            health["status"] = "degraded"
        # Circuit OPEN halts trading but the process is still live — do not fail
        # Docker/Cloud Run healthchecks (would cause restart loops).
        status_code = 200 if health["status"] == "healthy" else 503
        return jsonify(health), status_code

    @app.route("/livez")
    def liveness_check():
        """Lightweight liveness probe for Kubernetes / orchestrators.

        Returns 200 OK as long as process responds.
        """
        return (
            jsonify(
                {
                    "status": "alive",
                    "timestamp": datetime.now(TR).isoformat(),
                    "version": "1.0.0",
                }
            ),
            200,
        )

    @app.route("/ready")
    def legacy_readiness_check():
        """Legacy lightweight readiness probe (non-blocking)."""
        return jsonify({"status": "ready", "timestamp": datetime.now(TR).isoformat()}), 200

    @app.route("/readyz")
    def readiness_check():
        """Readiness probe for traffic admission with deep dependency checks."""
        circuit = app.config.get("circuit_breaker")
        db = get_db()
        db_ok = False
        try:
            db_ok = bool(db.ping())
        except Exception:
            db_ok = False

        broker = get_broker()
        broker_mode = str(getattr(settings, "BROKER_MODE", "") or settings.BROKER_PROVIDER).lower()
        broker_provider = str(getattr(settings, "BROKER_PROVIDER", "paper") or "paper").lower()
        broker_status = "ok"
        broker_detail = "unavailable" if broker is not None else "none"
        if broker is None:
            broker_status = "unconfigured"
        else:
            try:
                auth = getattr(broker, "authenticate", None)
                if (
                    callable(auth)
                    and broker_mode != "paper"
                    and broker_provider not in {"paper", ""}
                ):
                    ok = bool(auth())
                    broker_status = "ok" if ok else "auth_failed"
            except NotImplementedError:
                broker_status = "stub"
            except Exception:
                broker_status = "error"
                broker_detail = "unavailable"

        last_scan_at: str | None = None
        last_scan_age_seconds: float | None = None
        try:
            if hasattr(db, "get_latest_scan_log"):
                latest = db.get_latest_scan_log()
                if latest and latest.get("timestamp"):
                    last_scan_at = str(latest["timestamp"])
                    try:
                        raw_ts = latest["timestamp"]
                        if isinstance(raw_ts, datetime):
                            ts = raw_ts
                        else:
                            ts = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=UTC)
                        last_scan_age_seconds = round(
                            (datetime.now(UTC) - ts.astimezone(UTC)).total_seconds(),
                            1,
                        )
                    except (TypeError, ValueError):
                        last_scan_age_seconds = None
        except Exception:
            last_scan_at = None

        circuit_state = str(circuit.state) if circuit else "UNKNOWN"
        ready_payload = {
            "status": "ready",
            "database": "ok" if db_ok else "error",
            "broker": {
                "status": broker_status,
                "mode": broker_mode,
                "provider": broker_provider,
                "detail": broker_detail,
            },
            "last_scan": {
                "timestamp": last_scan_at,
                "age_seconds": last_scan_age_seconds,
            },
            "version": "1.0.0",
            "timestamp": datetime.now(TR).isoformat(),
            "circuit_state": circuit_state,
        }
        if not db_ok or broker_status in {"error", "auth_failed"}:
            ready_payload["status"] = "not_ready"

        status_code = 200 if ready_payload["status"] == "ready" else 503
        return jsonify(ready_payload), status_code

    def _metrics_view():
        return app.response_class(render_metrics(), mimetype="text/plain; version=0.0.4")

    if getattr(settings, "METRICS_PUBLIC", False):
        app.add_url_rule("/metrics", "metrics", _metrics_view, methods=["GET"])
    else:
        app.add_url_rule(
            "/metrics",
            "metrics",
            jwt_required()(_metrics_view),
            methods=["GET"],
        )

    @app.route("/api/auth/login", methods=["POST"])
    @limiter.limit("30 per minute", key_func=_ip_rate_limit_key)
    @limiter.limit("5 per minute", key_func=_auth_rate_limit_key)
    def api_auth_login():
        payload = _safe_json_payload()
        email = str(payload.get("email", "")).strip().lower()
        password = str(payload.get("password", ""))
        if not email or not password or len(email) > 128 or len(password) > 256 or "@" not in email:
            logger.warning(
                "api_login_failed",
                reason="invalid_format_or_length",
                email=_mask_email(email) or "",
            )
            return jsonify(
                {"status": "error", "message": get_message("api.invalid_credentials")}
            ), 401

        logger.info("api_login_attempt", email=_mask_email(email))
        user = authenticate_user(email, password)
        if user is None:
            logger.warning(
                "api_login_failed", reason="invalid_credentials", email=_mask_email(email)
            )
            return jsonify(
                {"status": "error", "message": get_message("api.invalid_credentials")}
            ), 401

        logger.info("api_login_succeeded", email=_mask_email(email))
        token = create_access_token(
            identity=str(user["id"]),
            additional_claims={"role": user["role"], "email": user["email"]},
        )
        response = jsonify(
            {
                "status": "ok",
                "access_token": token,
                "expires_in_hours": access_token_minutes / 60,
                "expires_in_seconds": access_token_minutes * 60,
            }
        )
        # HttpOnly cookie is the server-side authority for /ui/* page renders.
        # /api/* keeps using the Authorization header (see _ui_auth_required).
        set_access_cookies(response, token)
        return response

    @app.route("/api/auth/register", methods=["POST"])
    @limiter.limit("10 per minute", key_func=_ip_rate_limit_key)
    @limiter.limit("5 per minute", key_func=_auth_rate_limit_key)
    def api_auth_register():
        if not bool(app.config.get("ALLOW_PUBLIC_REGISTRATION", False)):
            return jsonify(
                {"status": "error", "message": get_message("api.registration_disabled")}
            ), 403

        payload = _safe_json_payload()
        email = str(payload.get("email", "")).strip().lower()
        password = str(payload.get("password", ""))
        accepted = bool(payload.get("accept_terms"))
        if bool(getattr(settings, "LEGAL_CONSENT_REQUIRED", False)) and not accepted:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Kullanım koşullarını ve KVKK aydınlatma metnini kabul etmelisiniz.",
                    }
                ),
                400,
            )
        success, message, user = create_user(email, password)
        if not success:
            return jsonify({"status": "error", "message": message}), 400

        assert user is not None
        if accepted:
            from bist_bot.legal import DOCUMENTS
            from bist_bot.services.account_service import record_acceptances

            manager = getattr(get_db(), "manager", None)
            if manager is not None:
                record_acceptances(manager, int(user["id"]), list(DOCUMENTS))
        token = create_access_token(
            identity=str(user["id"]),
            additional_claims={"role": user["role"], "email": user["email"]},
        )
        response = jsonify(
            {
                "status": "ok",
                "access_token": token,
                "expires_in_hours": access_token_minutes / 60,
                "expires_in_seconds": access_token_minutes * 60,
            }
        )
        set_access_cookies(response, token)
        return response, 201

    @app.route("/api/auth/verify", methods=["GET"])
    @jwt_required()
    def api_auth_verify():
        """Validate a Bearer token without side effects (used by the login UI).

        The token itself is never echoed back in logs or the response body.
        """
        claims = get_jwt()
        return jsonify(
            {
                "status": "ok",
                "valid": True,
                "user_id": str(get_jwt_identity() or ""),
                "email": str(claims.get("email") or ""),
                "role": str(claims.get("role") or ""),
            }
        ), 200

    @app.route("/api/auth/session", methods=["POST"])
    @jwt_required()
    @limiter.limit("10 per minute")
    def api_auth_session():
        """Mint the HttpOnly UI cookie from a valid Bearer token.

        Used by the login page AFTER verify succeeds, so the browser never
        navigates to a gated /ui/* page without a cookie the server accepts.
        This ordering (verify -> session -> navigate) makes a login<->dashboard
        redirect loop structurally impossible.
        """
        claims = get_jwt()
        identity = str(get_jwt_identity() or "")
        if not identity:
            return jsonify({"status": "error", "message": "Authentication required"}), 401
        # Re-read the role from the database: a demoted user must not keep a
        # stale "admin" claim by re-minting cookies from an old token.
        db_user = _get_request_user()
        if db_user is None:
            return jsonify({"status": "error", "message": "Authentication required"}), 401
        role = str(db_user.get("role") or "").lower()
        email = str(db_user.get("email") or claims.get("email") or "")
        cookie_token = create_access_token(
            identity=identity,
            additional_claims={
                "role": role,
                "email": email,
            },
        )
        response = jsonify(
            {
                "status": "ok",
                "redirect_to": "/ui/screener" if _stock_access_allowed() else "/ui/beta",
            }
        )
        set_access_cookies(response, cookie_token)
        return response, 200

    @app.route("/api/auth/logout", methods=["POST"])
    def api_auth_logout():
        """Revoke the current JWT (jti) and clear client session cookies."""
        try:
            verify_jwt_in_request(optional=True)
            claims = get_jwt()
            if claims and claims.get("jti"):
                exp = float(claims.get("exp", time.time() + 900))
                _revoke_jti(str(claims["jti"]), exp)
        except Exception:
            pass

        response = jsonify({"status": "ok", "message": "Oturum başarıyla kapatıldı."})
        unset_jwt_cookies(response)
        response.delete_cookie("access_token_cookie", path="/")
        return response, 200

    @app.route("/api/me/subscription", methods=["GET"])
    @jwt_required()
    def api_me_subscription():
        """Public-to-member snapshot of the caller's plan (never gated).

        Billing page and header badge rely on this even for expired users.
        """
        user = _get_request_user()
        if user is None:
            return jsonify({"status": "error", "message": "Authentication required"}), 401
        payload = subscription_status(user)
        payload["role"] = str(user.get("role") or "").lower()
        return jsonify(payload), 200

    @app.route("/api/billing/info", methods=["GET"])
    @jwt_required()
    def api_billing_info():
        """Public pricing/IBAN config for the billing page (no amounts trusted)."""
        return jsonify(
            {
                "status": "ok",
                "enrollment_enabled": bool(getattr(settings, "BILLING_ENROLLMENT_ENABLED", False)),
                "pro_price_try": int(getattr(settings, "PRO_PRICE_TRY", 500) or 500),
                "pro_plus_price_try": int(getattr(settings, "PRO_PLUS_PRICE_TRY", 700) or 700),
                "days": int(getattr(settings, "SUBSCRIPTION_DAYS", 30) or 30),
                "iban": str(getattr(settings, "BILLING_IBAN", "") or ""),
                "trial_hours": max(1, int(getattr(settings, "TRIAL_HOURS", 24) or 24)),
            }
        ), 200

    @app.route("/api/billing/mine", methods=["GET"])
    @jwt_required()
    def api_billing_mine():
        """Latest payment requests of the caller (for the billing page)."""
        user = _get_request_user()
        if user is None:
            return jsonify({"status": "error", "message": "Authentication required"}), 401
        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return jsonify({"status": "error", "message": "Identity store unavailable"}), 503
        try:
            with manager.engine.connect() as conn:
                rows = (
                    conn.execute(
                        text(
                            "SELECT id, plan, amount_try, reference, status, created_at, decided_at "
                            "FROM payment_requests WHERE user_id = :uid "
                            "ORDER BY id DESC LIMIT 5"
                        ),
                        {"uid": int(user["id"])},
                    )
                    .mappings()
                    .all()
                )
        except SQLAlchemyError:
            logger.exception("billing_mine_lookup_failed")
            return jsonify({"status": "error", "message": "Identity store unavailable"}), 503
        return jsonify({"status": "ok", "requests": [dict(r) for r in rows]}), 200

    @app.route("/api/billing/claim", methods=["POST"])
    @jwt_required()
    @limiter.limit("10 per minute")
    def api_billing_claim():
        """Register a manual EFT/havale notification (creates a pending request).

        Price is always backend-authoritative; the client only names the plan.
        """
        user = _get_request_user()
        if user is None:
            return jsonify({"status": "error", "message": "Authentication required"}), 401
        # FAIL-CLOSED satış anahtarı: ücretli talep kaydı duraklatıldı.
        if not bool(getattr(settings, "BILLING_ENROLLMENT_ENABLED", False)):
            logger.warning("billing_claim_paused", user_id=int(user["id"]))
            return jsonify(
                {
                    "status": "error",
                    "message": (
                        "Ücretli abonelik satışı kapalı. Yeni analiz uygulaması "
                        "lisanslı veriyle açıldığında duyurulacak; mevcut "
                        "üyelikler etkilenmez."
                    ),
                }
            ), 403
        payload = _safe_json_payload()
        plan = normalize_plan(payload.get("plan"))
        if plan not in PAID_PLANS:
            return jsonify({"status": "error", "message": "Geçersiz plan."}), 400
        amount = plan_price_try(
            plan,
            int(getattr(settings, "PRO_PRICE_TRY", 500) or 500),
            int(getattr(settings, "PRO_PLUS_PRICE_TRY", 700) or 700),
        )
        assert amount is not None
        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return jsonify({"status": "error", "message": "Identity store unavailable"}), 503
        try:
            with manager.engine.begin() as conn:
                existing = (
                    conn.execute(
                        text(
                            "SELECT id, plan, amount_try, reference, status, created_at "
                            "FROM payment_requests "
                            "WHERE user_id = :uid AND plan = :plan AND status = 'pending' "
                            "ORDER BY id DESC LIMIT 1"
                        ),
                        {"uid": int(user["id"]), "plan": plan},
                    )
                    .mappings()
                    .first()
                )
                if existing is not None:
                    return jsonify(
                        {"status": "ok", "request": dict(existing), "duplicate": True}
                    ), 200
                # AppSec (Round 18): token_hex(3) = 24 bit. Referans gizli bir
                # kimlik bilgisi değil ama brute-force ile tahmin edilebilirlik
                # gereksiz ucuz olmasın diye 48 bit (12 hex).
                reference = f"BIST-{int(user['id'])}-{secrets.token_hex(6).upper()}"
                timestamp = datetime.now(UTC)
                conn.execute(
                    text(
                        "INSERT INTO payment_requests "
                        "(user_id, plan, amount_try, reference, status, created_at) "
                        "VALUES (:uid, :plan, :amount, :ref, 'pending', :now)"
                    ),
                    {
                        "uid": int(user["id"]),
                        "plan": plan,
                        "amount": amount,
                        "ref": reference,
                        "now": timestamp,
                    },
                )
                created = (
                    conn.execute(
                        text(
                            "SELECT id, plan, amount_try, reference, status, created_at "
                            "FROM payment_requests WHERE reference = :ref LIMIT 1"
                        ),
                        {"ref": reference},
                    )
                    .mappings()
                    .first()
                )
        except SQLAlchemyError:
            logger.exception("billing_claim_failed")
            return jsonify({"status": "error", "message": "Ödeme bildirimi alınamadı."}), 503
        logger.info("billing_claim_created", plan=plan, amount_try=amount)
        return jsonify({"status": "ok", "request": dict(created), "duplicate": False}), 201

    @app.route("/api/admin/users", methods=["GET"])
    @jwt_required()
    @require_roles("admin")
    def api_admin_users():
        query = str(request.args.get("q", "") or "").strip().lower()[:128]
        limit = max(1, min(request.args.get("limit", 50, type=int) or 50, 200))
        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return jsonify({"status": "error", "message": "Identity store unavailable"}), 503
        try:
            with manager.engine.connect() as conn:
                sql = (
                    "SELECT id, email, role, plan, plan_expires_at, trial_ends_at, created_at "
                    "FROM users "
                )
                params: dict[str, Any] = {}
                if query:
                    sql += "WHERE LOWER(email) LIKE :q "
                    params["q"] = f"%{query}%"
                sql += "ORDER BY id DESC LIMIT :limit"
                params["limit"] = limit
                rows = conn.execute(text(sql), params).mappings().all()
        except SQLAlchemyError:
            logger.exception("admin_users_lookup_failed")
            return jsonify({"status": "error", "message": "Identity store unavailable"}), 503
        users = []
        for row in rows:
            item = dict(row)
            item["active"] = is_subscription_active(item)
            users.append(item)
        return jsonify({"status": "ok", "users": users}), 200

    @app.route("/api/admin/users/<int:user_id>/plan", methods=["POST"])
    @jwt_required()
    @require_roles("admin")
    def api_admin_set_plan(user_id: int):
        from bist_bot.subscription import _as_utc

        payload = _safe_json_payload()
        plan = normalize_plan(payload.get("plan"))
        if plan not in VALID_PLANS:
            return jsonify({"status": "error", "message": "Geçersiz plan."}), 400
        days = payload.get("days", None)
        try:
            days = (
                int(days)
                if days is not None
                else int(getattr(settings, "SUBSCRIPTION_DAYS", 30) or 30)
            )
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "Geçersiz süre."}), 400
        days = max(1, min(days, 365))
        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return jsonify({"status": "error", "message": "Identity store unavailable"}), 503
        now = utcnow()
        try:
            with manager.engine.begin() as conn:
                row = (
                    conn.execute(
                        text("SELECT id, plan, plan_expires_at FROM users WHERE id = :id LIMIT 1"),
                        {"id": user_id},
                    )
                    .mappings()
                    .first()
                )
                if row is None:
                    return jsonify({"status": "error", "message": "Kullanıcı bulunamadı."}), 404
                current_exp = _as_utc(row.get("plan_expires_at"))
                base = current_exp if current_exp is not None and current_exp > now else now
                new_exp = base + timedelta(days=days)
                conn.execute(
                    text(
                        "UPDATE users SET plan = :plan, plan_expires_at = :exp, updated_at = :now "
                        "WHERE id = :id"
                    ),
                    {"plan": plan, "exp": new_exp, "now": now, "id": user_id},
                )
        except SQLAlchemyError:
            logger.exception("admin_set_plan_failed")
            return jsonify({"status": "error", "message": "Plan güncellenemedi."}), 503
        logger.warning("admin_set_plan", target_user_id=user_id, plan=plan, days=days)
        return jsonify({"status": "ok", "plan": plan, "plan_expires_at": new_exp.isoformat()}), 200

    @app.route("/api/admin/requests", methods=["GET"])
    @jwt_required()
    @require_roles("admin")
    def api_admin_requests():
        status_filter = str(request.args.get("status", "pending") or "pending").strip().lower()
        if status_filter not in {"pending", "approved", "rejected", "all"}:
            status_filter = "pending"
        limit = max(1, min(request.args.get("limit", 50, type=int) or 50, 200))
        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return jsonify({"status": "error", "message": "Identity store unavailable"}), 503
        try:
            with manager.engine.connect() as conn:
                sql = (
                    "SELECT r.id, r.user_id, u.email, r.plan, r.amount_try, r.reference, "
                    "r.status, r.created_at, r.decided_at, r.decided_by "
                    "FROM payment_requests r JOIN users u ON u.id = r.user_id "
                )
                params: dict[str, Any] = {"limit": limit}
                if status_filter != "all":
                    sql += "WHERE r.status = :status "
                    params["status"] = status_filter
                sql += "ORDER BY r.id DESC LIMIT :limit"
                rows = conn.execute(text(sql), params).mappings().all()
        except SQLAlchemyError:
            logger.exception("admin_requests_lookup_failed")
            return jsonify({"status": "error", "message": "Identity store unavailable"}), 503
        return jsonify({"status": "ok", "requests": [dict(r) for r in rows]}), 200

    def _decide_request(
        request_id: int, approve: bool, admin_id: int
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Atomically transition pending -> approved/rejected (single success wins)."""
        from bist_bot.subscription import _as_utc

        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return None, "unavailable"
        now = utcnow()
        new_status = "approved" if approve else "rejected"
        try:
            with manager.engine.begin() as conn:
                updated = conn.execute(
                    text(
                        "UPDATE payment_requests SET status = :new, decided_at = :now, decided_by = :admin "
                        "WHERE id = :id AND status = 'pending'"
                    ),
                    {"new": new_status, "now": now, "admin": admin_id, "id": request_id},
                )
                if updated.rowcount != 1:
                    return None, "already_decided"
                req = (
                    conn.execute(
                        text(
                            "SELECT id, user_id, plan FROM payment_requests WHERE id = :id LIMIT 1"
                        ),
                        {"id": request_id},
                    )
                    .mappings()
                    .first()
                )
                if req is None:
                    return None, "not_found"
                result: dict[str, Any] = {"request": dict(req), "decision": new_status}
                if approve:
                    days = int(getattr(settings, "SUBSCRIPTION_DAYS", 30) or 30)
                    user_row = (
                        conn.execute(
                            text("SELECT plan_expires_at FROM users WHERE id = :id LIMIT 1"),
                            {"id": int(req["user_id"])},
                        )
                        .mappings()
                        .first()
                    )
                    current_exp = _as_utc((user_row or {}).get("plan_expires_at"))
                    base = current_exp if current_exp is not None and current_exp > now else now
                    new_exp = base + timedelta(days=max(1, min(days, 365)))
                    conn.execute(
                        text(
                            "UPDATE users SET plan = :plan, plan_expires_at = :exp, updated_at = :now "
                            "WHERE id = :id"
                        ),
                        {
                            "plan": str(req["plan"]),
                            "exp": new_exp,
                            "now": now,
                            "id": int(req["user_id"]),
                        },
                    )
                    result["plan"] = str(req["plan"])
                    result["plan_expires_at"] = new_exp.isoformat()
        except SQLAlchemyError:
            logger.exception("admin_decide_request_failed")
            return None, "unavailable"
        return result, None

    @app.route("/api/admin/requests/<int:request_id>/approve", methods=["POST"])
    @jwt_required()
    @require_roles("admin")
    def api_admin_approve(request_id: int):
        admin_identity = str(get_jwt_identity() or "")
        try:
            admin_id = int(admin_identity)
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "Authentication required"}), 401
        # FAIL-CLOSED satış anahtarı: bekleyen eski talepler bile onaylanamaz.
        if not bool(getattr(settings, "BILLING_ENROLLMENT_ENABLED", False)):
            logger.warning("billing_approve_paused", request_id=request_id, admin_id=admin_id)
            return jsonify(
                {
                    "status": "error",
                    "message": ("Ücretli abonelik satışı kapalı; bekleyen talepler onaylanmıyor."),
                }
            ), 403
        result, error = _decide_request(request_id, True, admin_id)
        if error == "already_decided":
            return jsonify({"status": "error", "message": "Bu talep zaten karara bağlanmış."}), 409
        if error is not None or result is None:
            return jsonify({"status": "error", "message": "Onay tamamlanamadı."}), 503
        invite_link: str | None = None
        if result.get("plan") == "pro_plus":
            try:
                from bist_bot.telegram_invite import create_pro_invite_link

                invite_link = create_pro_invite_link()
                if invite_link:
                    manager = getattr(get_db(), "manager", None)
                    if manager is not None:
                        with manager.engine.begin() as conn:
                            conn.execute(
                                text("UPDATE payment_requests SET detail = :detail WHERE id = :id"),
                                {"detail": f"invite:{invite_link}", "id": request_id},
                            )
            except Exception as exc:
                logger.warning("pro_invite_failed", error=str(exc)[:160])
        logger.warning("admin_request_approved", request_id=request_id, plan=result.get("plan"))
        response: dict[str, Any] = {"status": "ok", **result}
        if invite_link:
            response["invite_link"] = invite_link
        return jsonify(response), 200

    @app.route("/api/admin/requests/<int:request_id>/reject", methods=["POST"])
    @jwt_required()
    @require_roles("admin")
    def api_admin_reject(request_id: int):
        admin_identity = str(get_jwt_identity() or "")
        try:
            admin_id = int(admin_identity)
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "Authentication required"}), 401
        result, error = _decide_request(request_id, False, admin_id)
        if error == "already_decided":
            return jsonify({"status": "error", "message": "Bu talep zaten karara bağlanmış."}), 409
        if error is not None or result is None:
            return jsonify({"status": "error", "message": "Ret tamamlanamadı."}), 503
        logger.warning("admin_request_rejected", request_id=request_id)
        return jsonify({"status": "ok", **result}), 200

    @app.route("/api/scan", methods=["POST"])
    @jwt_required()
    @require_roles("admin", "trader")
    @limiter.limit("10 per minute")
    def api_scan():
        start_time = time.time()
        try:
            payload = _safe_json_payload()
            force_refresh = _coerce_bool(
                payload.get("force_refresh", request.args.get("force_refresh"))
            )
            scan_service = get_scan_service()
            logger.info("api_scan_started", force_refresh=force_refresh)

            # Check if a scan is already running (lease-protected against permanent deadlock)
            if not _acquire_scan_lock():
                logger.warning("api_scan_already_in_progress")
                return jsonify(
                    {
                        "status": "error",
                        "message": "A scan is already in progress. Please retry shortly.",
                    }
                ), 429

            abort_event = threading.Event()
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)

            def _run_scan() -> list[Any]:
                return scan_service.scan_once(force_refresh=force_refresh, abort_event=abort_event)

            scan_future = executor.submit(_run_scan)
            try:
                signals = scan_future.result(timeout=settings.SCAN_TIMEOUT_SECONDS)
            except concurrent.futures.TimeoutError:
                logger.error(
                    "api_scan_timed_out",
                    timeout_seconds=settings.SCAN_TIMEOUT_SECONDS,
                    force_refresh=force_refresh,
                )
                abort_event.set()
                scan_future.cancel()
                executor.shutdown(wait=False, cancel_futures=True)
                _release_scan_lock()
                return jsonify(
                    {
                        "status": "error",
                        "message": "Scan timed out",
                        "timeout_seconds": settings.SCAN_TIMEOUT_SECONDS,
                    }
                ), 504
            else:
                executor.shutdown(wait=True)
                _release_scan_lock()
            scan_stats = scan_service.last_scan_stats

            results = [
                {
                    "ticker": signal.ticker,
                    "name": settings.TICKER_NAMES.get(signal.ticker, signal.ticker),
                    "signal": signal.signal_type.value,
                    "score": signal.score,
                    "price": signal.price,
                    "stop_loss": signal.stop_loss,
                    "target": signal.target_price,
                    "confidence": signal.confidence,
                    "reasons": signal.reasons,
                    "timestamp": signal.timestamp.isoformat(),
                }
                for signal in signals
            ]

            response_payload: dict[str, Any] = {
                "status": "ok",
                "scanned": scan_stats["scanned"],
                "scanned_count": scan_stats["scanned"],
                "generated_signals_count": scan_stats.get("signals", len(results)),
                "actionable_count": scan_stats.get("actionable", 0),
                "rejection_breakdown": scan_service.last_rejection_breakdown,
                "signals": results,
                "force_refresh": force_refresh,
                "timestamp": datetime.now(TR).isoformat(),
                "duration_ms": round((time.time() - start_time) * 1000, 2),
            }
            logger.info(
                "api_scan_completed",
                duration_ms=response_payload["duration_ms"],
                scanned_count=scan_stats["scanned"],
                actionable_count=scan_stats["actionable"],
                signals_count=len(results),
            )
            return jsonify(response_payload)
        except Exception as exc:
            _release_scan_lock()
            logger.exception(
                "api_scan_failed",
                error=exc,
                duration_ms=round((time.time() - start_time) * 1000, 2),
                component="dashboard",
            )
            return jsonify({"status": "error", "message": "scan provider unavailable"}), 500

    @app.route("/api/orders/intents/<client_id>/resolve", methods=["POST"])
    @jwt_required()
    @require_roles("admin")
    @limiter.limit("10 per minute")
    def resolve_order_intent(client_id: str):
        if not client_id or len(client_id) > 128:
            return jsonify({"status": "error", "message": "Invalid client_id"}), 400
        data = _safe_json_payload()
        resolution = str(data.get("resolution", data.get("status", ""))).lower()
        if resolution not in {"ack", "ack_unaccounted", "rejected"}:
            return jsonify(
                {
                    "status": "error",
                    "message": "resolution must be ack, ack_unaccounted, or rejected",
                }
            ), 400
        reason = str(data.get("reason", data.get("detail", ""))).strip()
        if len(reason) < 10:
            return jsonify(
                {"status": "error", "message": "reason must be at least 10 characters"}
            ), 400
        if data.get("confirmed_in_broker_ui") is not True:
            return (
                jsonify({"status": "error", "message": "confirmed_in_broker_ui must be true"}),
                400,
            )
        broker_order_id = str(data.get("broker_order_id", "")).strip() or None
        if resolution in {"ack", "ack_unaccounted"} and not broker_order_id:
            return jsonify(
                {"status": "error", "message": "broker_order_id is required for ack resolutions"}
            ), 400

        repository = getattr(get_db(), "order_intents", None)
        if repository is None:
            return jsonify({"status": "error", "message": "Order intent store unavailable"}), 503

        existing_intent = repository.get(client_id)
        if existing_intent is None:
            return jsonify({"status": "error", "message": "Order intent not found"}), 404

        # Cross-check or parse filled quantity and average fill price for ack.
        # A full ack is only possible with broker-history verification; body
        # values alone can only ever yield ack_unaccounted.
        filled_qty = data.get("filled_qty")
        avg_fill_price = data.get("avg_fill_price")
        history_verified = False
        history_error = False
        history_state: str | None = None
        history_filled: float | None = None

        # Try pulling from broker history if broker is wired
        broker = get_broker()
        if (
            broker
            and hasattr(broker, "get_daily_orders")
            and hasattr(existing_intent.get("created_at"), "date")
        ):
            try:
                intent_date = existing_intent["created_at"].date()
                daily_orders = broker.get_daily_orders(intent_date)
                match = next(
                    (
                        o
                        for o in daily_orders
                        if o.broker_order_id == broker_order_id or o.order_id == broker_order_id
                    ),
                    None,
                )
                if match:
                    history_verified = True
                    history_filled = float(getattr(match, "filled_quantity", 0.0) or 0.0)
                    history_avg = getattr(match, "average_fill_price", None)
                    history_state = str(getattr(match.state, "value", match.state))
                    if filled_qty is not None and abs(float(filled_qty) - history_filled) > 1e-6:
                        return jsonify(
                            {
                                "status": "error",
                                "message": f"Conflict: body filled_qty ({filled_qty}) does not match broker history ({history_filled})",
                            }
                        ), 409
                    if (
                        avg_fill_price is not None
                        and history_avg is not None
                        and abs(float(avg_fill_price) - float(history_avg)) > 1e-4
                    ):
                        return jsonify(
                            {
                                "status": "error",
                                "message": f"Conflict: body avg_fill_price ({avg_fill_price}) does not match broker history ({history_avg})",
                            }
                        ), 409
                    if filled_qty is None:
                        filled_qty = history_filled
                    if avg_fill_price is None:
                        avg_fill_price = history_avg
                else:
                    logger.warning(
                        "resolve_broker_order_not_in_history",
                        order_id=broker_order_id,
                    )
            except Exception as exc:
                history_error = True
                logger.warning("resolve_broker_history_check_failed", error=str(exc))
        else:
            history_error = True

        # A filled order must never be hidden behind a rejected resolution.
        if resolution == "rejected":
            never_submitted = (
                str(existing_intent.get("status", "")).lower() == "pending"
                and not existing_intent.get("broker_order_id")
                and not broker_order_id
            )
            if not never_submitted:
                if history_error or not history_verified:
                    return jsonify(
                        {
                            "status": "error",
                            "message": "Broker history unavailable; terminal state cannot be "
                            "verified. Use ack_unaccounted instead.",
                        }
                    ), 503
            if (history_filled or 0.0) > 0:
                return jsonify(
                    {
                        "status": "error",
                        "message": "Broker history shows fills; a filled order cannot be "
                        "resolved as rejected. Use ack or ack_unaccounted.",
                    }
                ), 409
            if history_state not in {"CANCELLED", "REJECTED"}:
                return jsonify(
                    {
                        "status": "error",
                        "message": f"Broker history state is {history_state}; only terminal "
                        "CANCELLED/REJECTED with zero fills may resolve as rejected.",
                    }
                ), 409

        # If resolution is ack, require accounting if possible.
        # Without broker-history verification a full ack is never granted.
        if resolution == "ack" and not history_verified:
            resolution = "ack_unaccounted"
            reason = f"{reason} (unaccounted: broker history unavailable for verification)"
        if resolution == "ack":
            if filled_qty is None or avg_fill_price is None:
                resolution = "ack_unaccounted"
                reason = f"{reason} (unaccounted: missing fill qty or price)"
            else:
                try:
                    from bist_bot.agent.position_manager import PositionManager
                    from bist_bot.execution.reconcile_accounting import ReconcileAccountingService

                    pm = PositionManager(get_db(), settings)
                    accounting = ReconcileAccountingService(db=get_db(), position_manager=pm)
                    outcome = accounting.record_fill(
                        intent=existing_intent,
                        broker_order_id=broker_order_id,
                        filled_qty=float(filled_qty),
                        avg_fill_price=float(avg_fill_price),
                        broker_state="FILLED",
                    )
                    if not outcome.success:
                        resolution = outcome.status
                        reason = f"{reason} (accounting detail: {outcome.detail})"
                except Exception:
                    logger.exception("resolve_manual_accounting_failed", client_id=client_id)
                    resolution = "ack_unaccounted"
                    reason = f"{reason} (accounting failed)"

        row = repository.update(
            client_id,
            status=resolution,
            broker_order_id=broker_order_id,
            detail=reason,
            release_lock=True,
        )
        if row is None:
            return jsonify({"status": "error", "message": "Order intent not found"}), 404
        claims = get_jwt()
        audit_details = {
            "user_id": str(get_jwt_identity() or ""),
            "role": claims.get("role"),
            "route": request.path,
            "request_id": _request_id(),
            "client_id": client_id,
            "resolution": resolution,
            "broker_order_id": broker_order_id,
            "reason": reason,
            "confirmed_in_broker_ui": True,
        }
        if resolution == "rejected":
            logger.error(
                "order_intent_manually_resolved",
                order_id=client_id,
                severity="critical",
                **{k: v for k, v in audit_details.items() if k != "reason"},
                reason=reason,
            )
        else:
            logger.warning(
                "order_intent_manually_resolved",
                order_id=client_id,
                **{k: v for k, v in audit_details.items() if k != "reason"},
                reason=reason,
            )
        _write_security_audit(
            "order_intent_manually_resolved",
            audit_details,
        )
        return jsonify(
            {
                "status": "ok",
                "client_id": client_id,
                "resolution": resolution,
                "lock_released": True,
            }
        )

    _TICKER_BASE_RE = re.compile(r"^[A-Z0-9]{1,10}$")

    @app.route("/api/analyze/<ticker>")
    @jwt_required()
    @_admin_only_api
    @limiter.limit("30 per minute")
    def api_analyze(ticker: str):
        start_time = time.time()
        try:
            raw = (ticker or "").strip().upper()
            if raw.endswith(".IS"):
                raw = raw[:-3]
            if not _TICKER_BASE_RE.fullmatch(raw):
                return jsonify({"status": "error", "message": "Invalid ticker symbol format"}), 400
            normalized_ticker = f"{raw}.IS"

            # Check universe membership if fetcher has watchlist
            runtime_fetcher = get_fetcher()
            watchlist = getattr(runtime_fetcher, "watchlist", None)
            if watchlist and normalized_ticker not in watchlist and raw not in watchlist:
                # Still allow analysis if universe is not strictly enforced, but log
                logger.debug("api_analyze_external_ticker", ticker=normalized_ticker)
            runtime_engine = get_engine()
            force_refresh = _coerce_bool(request.args.get("force_refresh"))
            mtf_enabled = bool(getattr(settings, "MTF_ENABLED", True))
            fetch_mtf = cast(
                Callable[..., dict[str, dict[str, Any]]] | None,
                getattr(runtime_fetcher, "fetch_multi_timeframe", None),
            )
            use_mtf_analysis = (
                mtf_enabled and _coerce_bool(request.args.get("mtf")) and callable(fetch_mtf)
            )
            # Parse requested timeframe / interval / period
            req_interval = request.args.get("interval", "").strip().lower()
            req_period = request.args.get("period", "").strip().lower()
            tf_map = {
                "15m": ("5d", "15m"),
                "15d": ("5d", "15m"),
                "1h": ("1mo", "60m"),
                "1s": ("1mo", "60m"),
                "60m": ("1mo", "60m"),
                "4h": ("3mo", "60m"),
                "4s": ("3mo", "60m"),
                "1d": ("6mo", "1d"),
                "1g": ("6mo", "1d"),
                "günlük": ("6mo", "1d"),
                "gunluk": ("6mo", "1d"),
                "1w": ("1y", "1wk"),
                "1wk": ("1y", "1wk"),
                "haftalık": ("1y", "1wk"),
                "haftalik": ("1y", "1wk"),
            }
            _ALLOWED_PERIODS = {"1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "max"}
            _ALLOWED_INTERVALS = {
                "1m",
                "2m",
                "5m",
                "15m",
                "30m",
                "60m",
                "90m",
                "1h",
                "1d",
                "5d",
                "1wk",
                "1mo",
            }
            if req_interval in tf_map:
                target_period, target_interval = tf_map[req_interval]
            elif req_period in _ALLOWED_PERIODS and req_interval in _ALLOWED_INTERVALS:
                target_period, target_interval = req_period, req_interval
            else:
                target_period, target_interval = "6mo", settings.DATA_INTERVAL

            if use_mtf_analysis and fetch_mtf is not None:
                cache_key = (
                    f"{normalized_ticker}|analyze|mtf|"
                    f"{settings.MTF_TREND_PERIOD}:{settings.MTF_TREND_INTERVAL}|"
                    f"{settings.MTF_TRIGGER_PERIOD}:{settings.MTF_TRIGGER_INTERVAL}"
                )
            else:
                cache_key = f"{normalized_ticker}|analyze|single|{target_period}:{target_interval}"

            cached_response = runtime_fetcher.get_cached_analysis(cache_key, force=force_refresh)
            if cached_response is not None:
                payload = dict(cached_response)
                payload["duration_ms"] = round((time.time() - start_time) * 1000, 2)
                payload["force_refresh"] = force_refresh
                payload["timeframe"] = {"period": target_period, "interval": target_interval}
                payload = _apply_bars_limit(payload)
                if _coerce_bool(request.args.get("compact")):
                    payload = _compact_analyze_payload(payload)
                logger.info(
                    "api_analyze_completed",
                    ticker=normalized_ticker,
                    fetch_source="cache",
                    duration_ms=payload["duration_ms"],
                )
                return jsonify(payload)

            if force_refresh:
                runtime_fetcher.clear_cache(scope="analysis", ticker=normalized_ticker)
                _clear_analyze_indicators_cache()
                clear_force_refresh_caches()

            fetch_meta_getter = getattr(runtime_fetcher, "get_last_history_fetch_meta", None)
            if use_mtf_analysis and fetch_mtf is not None:
                mtf_data = fetch_mtf(
                    tickers=[normalized_ticker],
                    trend_period=settings.MTF_TREND_PERIOD,
                    trend_interval=settings.MTF_TREND_INTERVAL,
                    trigger_period=settings.MTF_TRIGGER_PERIOD,
                    trigger_interval=settings.MTF_TRIGGER_INTERVAL,
                    force_refresh=force_refresh,
                )
                analysis_input = mtf_data.get(normalized_ticker)
                chart_df = analysis_input.get("trigger") if analysis_input else None
                fetch_meta_raw = (
                    fetch_meta_getter(
                        normalized_ticker,
                        settings.MTF_TRIGGER_PERIOD,
                        settings.MTF_TRIGGER_INTERVAL,
                    )
                    if callable(fetch_meta_getter)
                    else None
                )
            else:
                chart_df = runtime_fetcher.fetch_single(
                    normalized_ticker,
                    period=target_period,
                    interval=target_interval,
                    force=force_refresh,
                )
                analysis_input = chart_df
                fetch_meta_raw = (
                    fetch_meta_getter(normalized_ticker, target_period, target_interval)
                    if callable(fetch_meta_getter)
                    else None
                )
            fetch_meta = fetch_meta_raw if isinstance(fetch_meta_raw, dict) else {}
            if chart_df is None or analysis_input is None:
                logger.warning(
                    "api_analyze_data_unavailable",
                    ticker=normalized_ticker,
                    fetch_source=fetch_meta.get("source", "unknown"),
                    fetch_status=fetch_meta.get("status", "unknown"),
                    fetch_reason=fetch_meta.get("reason"),
                )
                return jsonify(
                    {"status": "error", "message": get_message("api.data_not_found")}
                ), 404

            indicator_engine = TechnicalIndicators()
            enriched = _cached_analyze_add_all(chart_df, normalized_ticker)
            snapshot = indicator_engine.get_snapshot(enriched)
            signal = runtime_engine.analyze(normalized_ticker, analysis_input)

            tail = enriched.tail(60)
            fast_key = f"sma_{settings.SMA_FAST}"
            slow_key = f"sma_{settings.SMA_SLOW}"
            price_data = [
                {
                    "date": str(d_val)[:19],
                    "open": _round_value(o_val),
                    "high": _round_value(h_val),
                    "low": _round_value(l_val),
                    "close": _round_value(c_val),
                    "volume": int(float(v_val or 0)),
                    "rsi": _round_value(r_val),
                    "sma_fast": _round_value(sf_val),
                    "sma_slow": _round_value(ss_val),
                }
                for d_val, o_val, h_val, l_val, c_val, v_val, r_val, sf_val, ss_val in zip(
                    tail.index,
                    tail.get("open", ()),
                    tail.get("high", ()),
                    tail.get("low", ()),
                    tail.get("close", ()),
                    tail.get("volume", ()),
                    tail.get("rsi", ()),
                    tail.get(fast_key, ()),
                    tail.get(slow_key, ()),
                    strict=False,
                )
            ]

            response_payload: dict[str, Any] = {
                "status": "ok",
                "ticker": normalized_ticker,
                "name": settings.TICKER_NAMES.get(normalized_ticker, normalized_ticker),
                "snapshot": snapshot,
                "signal": {
                    "type": signal.signal_type.value if signal else "N/A",
                    "score": signal.score if signal else 0,
                    "reasons": signal.reasons if signal else [],
                    "stop_loss": signal.stop_loss if signal else 0,
                    "target": signal.target_price if signal else 0,
                    "position_size": signal.position_size if signal else None,
                },
                "price_data": price_data,
                "timeframe": {"period": target_period, "interval": target_interval},
            }
            runtime_fetcher.store_analysis(cache_key, response_payload)
            response_payload["force_refresh"] = force_refresh
            response_payload["duration_ms"] = round((time.time() - start_time) * 1000, 2)
            response_payload = _apply_bars_limit(response_payload)
            if _coerce_bool(request.args.get("compact")):
                response_payload = _compact_analyze_payload(response_payload)
            logger.info(
                "api_analyze_completed",
                ticker=normalized_ticker,
                fetch_source=fetch_meta.get("source", "unknown"),
                fetch_status=fetch_meta.get("status", "unknown"),
                signal_type=signal.signal_type.value if signal else None,
                duration_ms=response_payload["duration_ms"],
            )
            return jsonify(response_payload)
        except Exception as exc:
            logger.exception(
                "api_analyze_failed",
                error=exc,
                ticker=ticker,
                duration_ms=round((time.time() - start_time) * 1000, 2),
            )
            return jsonify({"status": "error", "message": "indicator calculation failed"}), 500

    @app.route("/api/signals/history")
    @jwt_required()
    @_admin_only_api
    @limiter.limit("60 per minute")
    def api_signal_history():
        raw_limit = request.args.get("limit", 50, type=int)
        limit = max(1, min(raw_limit if raw_limit is not None else 50, 200))
        ticker = request.args.get("ticker")
        compact = _coerce_bool(request.args.get("compact"))
        signals = get_db().get_recent_signals(limit=limit, ticker=ticker)
        signals = sorted(signals, key=lambda s: float(s.get("score") or 0), reverse=True)
        if compact:
            # UI renders only reasons[0]; conditions are never read client-side.
            # Strip them to cut ~70% of payload (opt-in, default unchanged).
            trimmed = []
            for sig in signals:
                s = dict(sig)
                s.pop("conditions", None)
                s.pop("score_breakdown", None)
                reasons = s.get("reasons")
                if isinstance(reasons, list):
                    s["reasons"] = reasons[:1]
                trimmed.append(s)
            signals = trimmed
        return jsonify({"status": "ok", "signals": signals})

    def _finish_api_stats(
        stats: dict[str, Any],
        latest_scan: dict[str, Any],
        recent_signals: list[dict[str, Any]],
        breadth: dict[str, Any],
    ):
        """Assemble the /api/stats payload (shared by cache hit and miss)."""
        response: dict[str, Any] = {
            "status": "ok",
            "stats": stats,
            "latest_scan": latest_scan,
            "rejection_breakdown": latest_scan["rejection_breakdown"],
            "breadth": breadth,
            "benchmarks": _get_live_benchmarks(),
        }
        if _coerce_bool(request.args.get("include_signals")):
            # Dashboard boot piggy-backs the top-10 signals on this response
            # (reuses the recent_signals query above: zero extra DB hit) so
            # the UI can skip its second /api/signals/history round trip.
            sorted_signals = sorted(
                recent_signals, key=lambda s: float(s.get("score") or 0), reverse=True
            )
            embedded = []
            for sig in sorted_signals[:10]:
                s = dict(sig)
                s.pop("conditions", None)
                s.pop("score_breakdown", None)
                reasons = s.get("reasons")
                if isinstance(reasons, list):
                    s["reasons"] = reasons[:1]
                embedded.append(s)
            response["top_signals"] = embedded
        return jsonify(response)

    @app.route("/api/stats")
    @jwt_required()
    @_admin_only_api
    def api_stats():
        # The two decorators above have already enforced authentication and an
        # active subscription, so this body (cache hit included) is only ever
        # reached by an authorized caller.
        now = time.monotonic()
        hit_payload: tuple[Any, Any, list[dict[str, Any]], dict[str, Any]] | None = None
        with _api_stats_cache_lock:
            entry = _api_stats_cache
            if entry and (now - float(entry.get("at", 0.0))) < _API_STATS_CACHE_TTL_S:
                hit_payload = (
                    entry["stats"],
                    entry["latest_scan"],
                    entry["recent_signals"],
                    entry["breadth"],
                )
        if hit_payload is not None:
            return _finish_api_stats(*hit_payload)

        db = get_db()
        bundle_fn = getattr(db, "get_dashboard_stats_bundle", None)
        if callable(bundle_fn):
            stats, latest_scan_record, recent_signals = bundle_fn(recent_limit=40)
        else:
            stats = db.get_performance_stats()
            latest_scan_record = db.get_latest_scan_log()
            recent_signals = db.get_recent_signals(limit=40)

        if latest_scan_record is None:
            latest_scan = {
                "total_scanned": 0,
                "signals_generated": 0,
                "buy_signals": 0,
                "sell_signals": 0,
                "actionable": 0,
                "timestamp": None,
                "rejection_breakdown": _normalize_rejection_breakdown({}),
            }
        else:
            buy = int(latest_scan_record.get("buy_signals", 0) or 0)
            sell = int(latest_scan_record.get("sell_signals", 0) or 0)
            latest_scan = {
                "total_scanned": int(latest_scan_record.get("total_scanned", 0) or 0),
                "signals_generated": int(latest_scan_record.get("signals_generated", 0) or 0),
                "buy_signals": buy,
                "sell_signals": sell,
                "actionable": latest_scan_record.get("actionable", buy + sell),
                "timestamp": latest_scan_record.get("timestamp"),
                "rejection_breakdown": _normalize_rejection_breakdown(
                    latest_scan_record.get("rejection_breakdown", {}),
                    scan_id=str(latest_scan_record.get("scan_id", "") or ""),
                ),
            }
        stats["latest_scan"] = latest_scan
        stats["rejection_breakdown"] = latest_scan["rejection_breakdown"]

        # Market breadth calculation from recent signals
        rsi_vals: list[float] = []
        actionable_symbols: list[str] = []
        vol_up_count = 0

        for sig in recent_signals:
            st = str(sig.get("signal_type", "")).upper()
            ticker = str(sig.get("ticker", "")).replace(".IS", "")
            if (
                "AL" in st or "SAT" in st or "BUY" in st or "SELL" in st
            ) and ticker not in actionable_symbols:
                actionable_symbols.append(ticker)
            for cond in sig.get("conditions", []):
                cond_str = str(cond)
                if "Hacim artıyor" in cond_str or "Fiyat-Hacim" in cond_str:
                    vol_up_count += 1
                m = re.search(r"RSI.*?\((\d+\.?\d*)\)", cond_str)
                if m:
                    try:
                        rsi_vals.append(float(m.group(1)))
                    except ValueError:
                        pass

        avg_rsi = round(sum(rsi_vals) / len(rsi_vals), 1) if rsi_vals else None
        if avg_rsi is None:
            rsi_status = "Veri yok"
        elif avg_rsi >= 65:
            rsi_status = "Aşırı Alım Bölgesi"
        elif avg_rsi >= 55:
            rsi_status = "Dinamik Nötr-Alış"
        elif avg_rsi >= 45:
            rsi_status = "Dengeli Nötr"
        elif avg_rsi >= 35:
            rsi_status = "Dinamik Nötr-Satış"
        else:
            rsi_status = "Aşırı Satım Bölgesi"

        oversold = sum(1 for v in rsi_vals if v < 30)
        overbought = sum(1 for v in rsi_vals if v > 70)
        neutral = len(rsi_vals) - oversold - overbought

        vol_ratio = round(1.0 + (vol_up_count / max(1, len(recent_signals))), 2)
        actionable_summary = (
            ", ".join(actionable_symbols[:3])
            + (f" +{len(actionable_symbols) - 3}" if len(actionable_symbols) > 3 else "")
            if actionable_symbols
            else "Beklemede"
        )

        breadth = {
            "avg_rsi": avg_rsi,
            "rsi_status": rsi_status,
            "vol_ratio": f"{vol_ratio:.2f}x",
            "actionable_tickers": actionable_symbols[:5],
            "actionable_summary": actionable_summary,
            "rsi_oversold_count": oversold,
            "rsi_neutral_count": neutral,
            "rsi_overbought_count": overbought,
            "rsi_sample_size": len(rsi_vals),
        }

        with _api_stats_cache_lock:
            _api_stats_cache.clear()
            _api_stats_cache.update(
                {
                    "at": now,
                    "stats": stats,
                    "latest_scan": latest_scan,
                    "recent_signals": recent_signals,
                    "breadth": breadth,
                }
            )
        return _finish_api_stats(stats, latest_scan, recent_signals, breadth)

    @app.route("/api/scans/history")
    @jwt_required()
    @_admin_only_api
    def api_scan_history():
        limit = max(1, min(request.args.get("limit", 20, type=int) or 20, 100))
        scan_rows = get_db().get_recent_scan_logs(limit=limit)
        history = _build_scan_history_payload(scan_rows, limit)
        return jsonify({"status": "ok", "history": history})

    # -----------------------------------------------------------------------
    # Faz 3: stock detail (page + JSON API). Admin-only by default; opening it
    # to members requires STOCK_PAGES_PUBLIC and an active subscription.
    # -----------------------------------------------------------------------
    _STOCK_CODE_RE = re.compile(r"[A-Z0-9]{2,6}")

    def _normalize_stock_code(raw: str) -> str | None:
        code = (raw or "").strip().upper().removesuffix(".IS")
        return code if _STOCK_CODE_RE.fullmatch(code) else None

    def _stock_service():
        from bist_bot.services.stock_profile_service import StockProfileService

        return StockProfileService(get_db().market_data, settings)

    def _kap_service():
        from bist_bot.services.kap_service import KapService

        return KapService(get_db().market_data, settings)

    def _corporate_actions_service():
        from bist_bot.services.corporate_actions_service import CorporateActionsService

        return CorporateActionsService(get_db().market_data, settings)

    def _stock_access_allowed() -> bool:
        user = _get_request_user()
        if user is None:
            return False
        if str(user.get("role") or "").lower() == "admin":
            return True
        if not bool(getattr(settings, "STOCK_PAGES_PUBLIC", False)):
            return False
        if not bool(getattr(settings, "DATA_PUBLIC_SERVING_ENABLED", True)):
            return False
        return is_subscription_active(user)

    def _stock_page_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not _stock_access_allowed():
                logger.info("stock_page_forbidden", route=request.path)
                return redirect("/ui/beta", code=302)
            return view(*args, **kwargs)

        return wrapped

    def _stock_api_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = _get_request_user()
            if user is None:
                return jsonify({"status": "error", "message": "Authentication required"}), 401
            if not _stock_access_allowed():
                return jsonify({"status": "error", "message": "Forbidden"}), 403
            return view(*args, **kwargs)

        return wrapped

    @app.route("/api/stocks/search")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_stock_search():
        query = request.args.get("q", "")
        limit = max(1, min(request.args.get("limit", 20, type=int) or 20, 50))
        return jsonify({"status": "ok", "results": _stock_service().search(query, limit=limit)})

    @app.route("/api/stocks/<code>")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_stock_profile(code: str):
        normalized = _normalize_stock_code(code)
        if normalized is None:
            return jsonify({"status": "error", "message": "Geçersiz hisse kodu."}), 400
        div_info = _corporate_actions_service().trailing_dividend(normalized)
        div_per_share = (
            float(div_info["cash_per_share_tl"])
            if isinstance(div_info, dict) and div_info.get("cash_per_share_tl") is not None
            else (float(div_info) if isinstance(div_info, int | float) else None)
        )
        profile = _stock_service().profile(normalized, dividend_per_share=div_per_share)
        if profile is None:
            return jsonify({"status": "error", "message": "Hisse bulunamadı."}), 404
        return jsonify({"status": "ok", "profile": profile})

    @app.route("/api/stocks/<code>/peers")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_stock_peers(code: str):
        normalized = _normalize_stock_code(code)
        if normalized is None:
            return jsonify({"status": "error", "message": "Geçersiz hisse kodu."}), 400
        payload = _stock_service().peers(normalized)
        if payload is None:
            return jsonify({"status": "error", "message": "Hisse bulunamadı."}), 404
        return jsonify({"status": "ok", **payload})

    @app.route("/api/stocks/<code>/valuation")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_stock_valuation(code: str):
        normalized = _normalize_stock_code(code)
        if normalized is None:
            return jsonify({"status": "error", "message": "Geçersiz hisse kodu."}), 400
        range_key = request.args.get("range", "3y")
        if range_key not in {"1y", "3y", "5y", "all"}:
            return jsonify({"status": "error", "message": "Geçersiz aralık."}), 400
        payload = _stock_service().valuation_history(normalized, range_key)
        if payload is None:
            return jsonify({"status": "error", "message": "Hisse bulunamadı."}), 404
        return jsonify({"status": "ok", **payload})

    @app.route("/api/stocks/compare")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_stocks_compare():
        raw = request.args.get("codes", "")
        codes = [part for part in re.split(r"[,\s]+", raw) if part]
        if not codes:
            return jsonify({"status": "error", "message": "En az bir hisse kodu girin."}), 400
        if len(codes) > 4:
            return jsonify({"status": "error", "message": "En fazla 4 hisse karşılaştırılır."}), 400
        range_key = request.args.get("range", "1y")
        if range_key not in {"1m", "3m", "1y", "5y", "all"}:
            return jsonify({"status": "error", "message": "Geçersiz aralık."}), 400
        normalized = []
        for code in codes:
            value = _normalize_stock_code(code)
            if value is None:
                return jsonify({"status": "error", "message": f"Geçersiz hisse kodu: {code}"}), 400
            normalized.append(value)
        payload = _stock_service().compare(normalized, range_key=range_key)
        return jsonify({"status": "ok", **payload})

    @app.route("/api/stocks/<code>/bars")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_stock_bars(code: str):
        normalized = _normalize_stock_code(code)
        if normalized is None:
            return jsonify({"status": "error", "message": "Geçersiz hisse kodu."}), 400
        range_key = request.args.get("range", "1y")
        if range_key not in {"1m", "3m", "1y", "5y", "all"}:
            return jsonify({"status": "error", "message": "Geçersiz aralık."}), 400
        bars = _stock_service().bars(normalized, range_key)
        if bars is None:
            return jsonify({"status": "error", "message": "Hisse bulunamadı."}), 404
        return jsonify({"status": "ok", "range": range_key, "bars": bars})

    @app.route("/api/stocks/<code>/fundamentals")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_stock_fundamentals(code: str):
        normalized = _normalize_stock_code(code)
        if normalized is None:
            return jsonify({"status": "error", "message": "Geçersiz hisse kodu."}), 400
        payload = _stock_service().fundamentals(normalized)
        if payload is None:
            return jsonify({"status": "error", "message": "Hisse bulunamadı."}), 404
        return jsonify({"status": "ok", "fundamentals": payload})

    @app.route("/api/stocks/<code>/scans")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_stock_scans(code: str):
        normalized = _normalize_stock_code(code)
        if normalized is None:
            return jsonify({"status": "error", "message": "Geçersiz hisse kodu."}), 400
        days = max(1, min(request.args.get("days", 30, type=int) or 30, 120))
        hits = _stock_service().scans(normalized, days=days)
        if hits is None:
            return jsonify({"status": "error", "message": "Hisse bulunamadı."}), 404
        return jsonify({"status": "ok", "scans": hits})

    @app.route("/api/stocks/<code>/kap")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_stock_kap(code: str):
        normalized = _normalize_stock_code(code)
        if normalized is None:
            return jsonify({"status": "error", "message": "Geçersiz hisse kodu."}), 400
        limit = max(1, min(request.args.get("limit", 20, type=int) or 20, 100))
        rows = _kap_service().disclosures(normalized, limit=limit)
        if rows is None:
            return jsonify({"status": "error", "message": "Hisse bulunamadı."}), 404
        return jsonify({"status": "ok", "disclosures": rows})

    @app.route("/api/stocks/<code>/corporate-actions")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_stock_corporate_actions(code: str):
        normalized = _normalize_stock_code(code)
        if normalized is None:
            return jsonify({"status": "error", "message": "Geçersiz hisse kodu."}), 400
        service = _corporate_actions_service()
        rows = service.actions(normalized)
        if rows is None:
            return jsonify({"status": "error", "message": "Hisse bulunamadı."}), 404
        return jsonify(
            {
                "status": "ok",
                "actions": rows,
                "trailing_dividend": service.trailing_dividend(normalized),
            }
        )

    # -----------------------------------------------------------------------
    # Faz 4: screener (ready-made screens + custom filter). Same access gate
    # as the stock page; non-paying members only see the first N rows.
    # -----------------------------------------------------------------------
    def _screener_service():
        from bist_bot.services.screener_service import ScreenerService

        return ScreenerService(get_db().market_data, settings)

    def _screen_row_limit(user: dict[str, Any] | None) -> int:
        from bist_bot.services.entitlements import entitlements_for

        return entitlements_for(user, settings).screener_rows

    def _entitlements():
        from bist_bot.services.entitlements import entitlements_for

        return entitlements_for(_get_request_user(), settings)

    def _parse_as_of(raw: str | None) -> date | None:
        if not raw:
            return None
        try:
            return date.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError("Geçersiz tarih.") from exc

    def _screener_response(
        payload: dict[str, Any], user, requested: int, offset: int = 0
    ) -> Any:
        allowed = _screen_row_limit(user)
        total = int(payload.get("total", 0))
        visible_total = min(total, allowed)
        plan_truncated = total > allowed
        rows = payload.get("rows", [])
        remaining = max(0, allowed - offset)
        if len(rows) > remaining:
            rows = rows[:remaining]
        return jsonify(
            {
                "status": "ok",
                "as_of": payload.get("as_of"),
                "total": total,
                "visible_total": visible_total,
                "returned": len(rows),
                "offset": offset,
                "truncated": plan_truncated,
                "plan_truncated": plan_truncated,
                "limit": allowed if plan_truncated else requested,
                "allowed_limit": allowed,
                "rows": rows,
            }
        )

    @app.route("/api/screens")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_screens_catalog():
        return jsonify({"status": "ok", **_screener_service().catalog()})

    @app.route("/api/screens/fields")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_screens_fields():
        from bist_bot.services.screener_service import MAX_CONDITIONS, OPERATORS

        service = _screener_service()
        return jsonify(
            {
                "status": "ok",
                "fields": service.field_list(),
                "sectors": service.sectors(),
                "operators": list(OPERATORS),
                "max_conditions": MAX_CONDITIONS,
            }
        )

    @app.route("/api/screens/<scan_id>.csv")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("20 per minute")
    def api_screen_rows_csv(scan_id: str):
        from bist_bot.services.screener_service import ScreenerError, rows_to_csv

        user = _get_request_user()
        allowed = _screen_row_limit(user)
        try:
            payload = _screener_service().screen_rows(
                scan_id,
                as_of=_parse_as_of(request.args.get("as_of")),
                sort=request.args.get("sort", "market_cap_tl"),
                order=request.args.get("order", "desc"),
                limit=allowed,
                offset=0,
            )
        except (ScreenerError, ValueError) as exc:
            return jsonify({"status": "error", "message": str(exc)}), 400
        rows = (payload.get("rows") or [])[:allowed]
        csv_text = rows_to_csv(rows, include_scan=True)
        safe_scan = re.sub(r"[^a-zA-Z0-9_-]", "", scan_id) or "tarama"
        as_of_str = str(payload.get("as_of") or "guncel")
        return Response(
            csv_text,
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="bist-tarama-{safe_scan}-{as_of_str}.csv"'
            },
        )

    @app.route("/api/screens/<scan_id>")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_screen_rows(scan_id: str):
        from bist_bot.services.screener_service import ScreenerError

        user = _get_request_user()
        requested = max(1, min(request.args.get("limit", 50, type=int) or 50, 200))
        offset = max(0, request.args.get("offset", 0, type=int) or 0)
        try:
            payload = _screener_service().screen_rows(
                scan_id,
                as_of=_parse_as_of(request.args.get("as_of")),
                sort=request.args.get("sort", "market_cap_tl"),
                order=request.args.get("order", "desc"),
                limit=requested,
                offset=offset,
            )
        except (ScreenerError, ValueError) as exc:
            return jsonify({"status": "error", "message": str(exc)}), 400
        return _screener_response(payload, user, requested, offset)

    @app.route("/api/screener/query.csv", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("20 per minute")
    def api_screener_query_csv():
        from bist_bot.services.screener_service import (
            ScreenerError,
            parse_conditions,
            rows_to_csv,
        )

        user = _get_request_user()
        allowed = _screen_row_limit(user)
        payload = _safe_json_payload()
        try:
            conditions = parse_conditions(payload.get("conditions"))
            result = _screener_service().query(
                conditions=conditions,
                sector=(str(payload.get("sector")).strip() if payload.get("sector") else None),
                scan_id=(str(payload.get("scan_id")) if payload.get("scan_id") else None),
                as_of=_parse_as_of(payload.get("as_of")),
                sort=str(payload.get("sort") or "market_cap_tl"),
                order=str(payload.get("order") or "desc"),
                limit=allowed,
                offset=0,
            )
        except (ScreenerError, ValueError) as exc:
            return jsonify({"status": "error", "message": str(exc)}), 400
        rows = (result.get("rows") or [])[:allowed]
        csv_text = rows_to_csv(rows, include_scan=False)
        as_of_str = str(result.get("as_of") or "guncel")
        return Response(
            csv_text,
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="bist-filtre-{as_of_str}.csv"'
            },
        )

    @app.route("/api/screener/query", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_screener_query():
        from bist_bot.services.screener_service import ScreenerError, parse_conditions

        user = _get_request_user()
        payload = _safe_json_payload()
        requested = max(1, min(int(payload.get("limit") or 50), 200))
        offset = max(0, int(payload.get("offset") or 0))
        try:
            conditions = parse_conditions(payload.get("conditions"))
            result = _screener_service().query(
                conditions=conditions,
                sector=(str(payload.get("sector")).strip() if payload.get("sector") else None),
                scan_id=(str(payload.get("scan_id")) if payload.get("scan_id") else None),
                as_of=_parse_as_of(payload.get("as_of")),
                sort=str(payload.get("sort") or "market_cap_tl"),
                order=str(payload.get("order") or "desc"),
                limit=requested,
                offset=offset,
            )
        except (ScreenerError, ValueError) as exc:
            return jsonify({"status": "error", "message": str(exc)}), 400
        return _screener_response(result, user, requested, offset)

    # -----------------------------------------------------------------------
    # Faz 5: personal watchlists and manual portfolios. Ownership misses always
    # look like 404 so another user's record ids never leak.
    # -----------------------------------------------------------------------
    def _user_portfolio_service():
        from bist_bot.services.user_portfolio_service import UserPortfolioService

        db = get_db()
        return UserPortfolioService(db.user_data, db.market_data, settings)

    def _user_id() -> int:
        user = _get_request_user()
        return int(user["id"]) if user else 0

    def _user_error(exc: Exception) -> Any:
        from bist_bot.db.repositories.user_portfolio_repository import OwnershipError

        if isinstance(exc, OwnershipError):
            return jsonify({"status": "error", "message": "Kayıt bulunamadı."}), 404
        return jsonify({"status": "error", "message": str(exc)}), 400

    @app.route("/api/watchlists")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_watchlists():
        return jsonify(
            {"status": "ok", "watchlists": _user_portfolio_service().watchlists(_user_id())}
        )

    @app.route("/api/watchlists", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_watchlist_create():
        payload = _safe_json_payload()
        try:
            watchlist_id = get_db().user_data.create_watchlist(
                _user_id(),
                str(payload.get("name") or ""),
                limit=_entitlements().watchlists,
            )
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok", "id": watchlist_id}), 201

    @app.route("/api/watchlists/<int:watchlist_id>", methods=["DELETE"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_watchlist_delete(watchlist_id: int):
        try:
            get_db().user_data.delete_watchlist(_user_id(), watchlist_id)
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok"})

    @app.route("/api/watchlists/<int:watchlist_id>/items", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_watchlist_addItem(watchlist_id: int):
        payload = _safe_json_payload()
        code = str(payload.get("ticker") or "").strip().upper().removesuffix(".IS")
        instrument = get_db().market_data.get_instrument(code)
        if instrument is None:
            return jsonify({"status": "error", "message": "Hisse bulunamadı."}), 404
        try:
            get_db().user_data.add_watchlist_item(
                _user_id(),
                watchlist_id,
                instrument.ticker,
                limit=_entitlements().watchlist_items,
            )
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok", "ticker": instrument.ticker})

    @app.route("/api/watchlists/<int:watchlist_id>/items/bulk", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_watchlist_addItems_bulk(watchlist_id: int):
        payload = _safe_json_payload()
        raw_tickers = payload.get("tickers")
        if not isinstance(raw_tickers, list) or not raw_tickers:
            return jsonify({"status": "error", "message": "En az bir hisse seçin."}), 400
        market = get_db().market_data
        valid_tickers: list[str] = []
        not_found: list[str] = []
        for item in raw_tickers[:200]:
            code = str(item or "").strip().upper().removesuffix(".IS")
            if not code:
                continue
            inst = market.get_instrument(code)
            if inst is None:
                not_found.append(code)
            else:
                valid_tickers.append(inst.ticker)
        try:
            result = get_db().user_data.add_watchlist_items_bulk(
                _user_id(),
                watchlist_id,
                valid_tickers,
                limit=_entitlements().watchlist_items,
            )
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok", **result, "not_found": not_found})

    @app.route("/api/watchlists/<int:watchlist_id>/items/<ticker>", methods=["DELETE"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_watchlist_removeItem(watchlist_id: int, ticker: str):
        normalized = f"{ticker.upper().removesuffix('.IS')}.IS"
        try:
            get_db().user_data.remove_watchlist_item(_user_id(), watchlist_id, normalized)
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok"})

    @app.route("/api/portfolios")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_portfolios():
        return jsonify(
            {"status": "ok", "portfolios": get_db().user_data.list_portfolios(_user_id())}
        )

    @app.route("/api/portfolios", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_portfolio_create():
        payload = _safe_json_payload()
        try:
            portfolio_id = get_db().user_data.create_portfolio(
                _user_id(),
                str(payload.get("name") or ""),
                limit=_entitlements().portfolios,
            )
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok", "id": portfolio_id}), 201

    @app.route("/api/portfolios/<int:portfolio_id>", methods=["DELETE"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_portfolio_delete(portfolio_id: int):
        try:
            get_db().user_data.delete_portfolio(_user_id(), portfolio_id)
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok"})

    @app.route("/api/portfolios/<int:portfolio_id>")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_portfolio_summary(portfolio_id: int):
        try:
            summary = _user_portfolio_service().summary(_user_id(), portfolio_id)
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok", **summary})

    @app.route("/api/portfolios/<int:portfolio_id>/transactions", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_portfolio_add_transaction(portfolio_id: int):
        payload = _safe_json_payload()
        try:
            transaction_id = _user_portfolio_service().add_transaction(
                _user_id(),
                portfolio_id,
                payload,
                limit=_entitlements().transactions,
            )
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok", "id": transaction_id}), 201

    @app.route(
        "/api/portfolios/<int:portfolio_id>/transactions/<int:transaction_id>",
        methods=["PUT"],
    )
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_portfolio_update_transaction(portfolio_id: int, transaction_id: int):
        payload = _safe_json_payload()
        try:
            _user_portfolio_service().update_transaction(
                _user_id(), portfolio_id, transaction_id, payload
            )
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok", "id": transaction_id})

    @app.route(
        "/api/portfolios/<int:portfolio_id>/transactions/<int:transaction_id>",
        methods=["DELETE"],
    )
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_portfolio_delete_transaction(portfolio_id: int, transaction_id: int):
        try:
            _user_portfolio_service().delete_transaction(_user_id(), portfolio_id, transaction_id)
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok"})

    @app.route("/api/portfolios/<int:portfolio_id>/transactions/import", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("20 per minute")
    def api_portfolio_import_transactions(portfolio_id: int):
        payload = _safe_json_payload()
        csv_text = str(payload.get("csv") or "")
        dry_run = bool(payload.get("dry_run", False))
        try:
            result = _user_portfolio_service().import_transactions_csv(
                _user_id(),
                portfolio_id,
                csv_text,
                dry_run=dry_run,
                limit=_entitlements().transactions,
            )
        except Exception as exc:
            return _user_error(exc)
        if not result.get("valid") and not dry_run:
            first_msg = (
                result["errors"][0]["message"]
                if result.get("errors")
                else "CSV doğrulama hatası."
            )
            return jsonify({"status": "error", "message": first_msg, **result}), 400
        return jsonify({"status": "ok", **result})

    @app.route("/api/data-status")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_data_status():
        from datetime import datetime as _dt

        from bist_bot.market_calendar import (
            TR,
            latest_completed_session_date,
            trading_sessions_between,
        )

        repo = get_db().market_data
        bars_date = repo.latest_market_date()
        snaps = repo.list_snapshot_dates(limit=1)
        snap_date = date.fromisoformat(str(snaps[0]["as_of"])) if snaps else None
        expected = latest_completed_session_date(_dt.now(TR))
        effective_date = snap_date or bars_date
        lag_sessions = (
            trading_sessions_between(effective_date, expected)
            if effective_date is not None
            else None
        )
        stale = bool(effective_date is None or (lag_sessions is not None and lag_sessions >= 1))
        fundamentals_period, fundamentals_stale = _fundamentals_freshness(repo, effective_date)
        return jsonify(
            {
                "status": "ok",
                "as_of": effective_date.isoformat() if effective_date else None,
                "bars_as_of": bars_date.isoformat() if bars_date else None,
                "snapshots_as_of": snap_date.isoformat() if snap_date else None,
                "expected_session": expected.isoformat(),
                "lag_sessions": lag_sessions,
                "stale": stale,
                "fundamentals_period": fundamentals_period,
                "fundamentals_stale": fundamentals_stale,
            }
        )

    def _fundamentals_freshness(repo, effective_date: date | None) -> tuple[str | None, bool]:
        """Latest reported period in the snapshots and whether it looks stale."""
        if effective_date is None:
            return None, True
        try:
            rows = repo.get_snapshots(effective_date)
        except Exception:  # pragma: no cover - never break the status call
            return None, False
        periods = sorted(
            {
                str(row.get("fundamentals_period"))
                for row in rows
                if row.get("fundamentals_period")
            }
        )
        if not periods:
            return None, True
        latest = periods[-1]
        from bist_bot.services.stock_profile_service import fundamentals_stale

        # Freshness is relative to today, not to a lagging snapshot date.
        return latest, fundamentals_stale(latest)

    def _market_overview_service():
        from bist_bot.services.market_overview_service import MarketOverviewService

        return MarketOverviewService(get_db().market_data, settings)

    @app.route("/api/market/overview")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_market_overview():
        try:
            as_of = _parse_as_of(request.args.get("as_of"))
        except ValueError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 400
        limit = request.args.get("limit", 10, type=int) or 10
        payload = _market_overview_service().overview(as_of=as_of, limit=limit)
        return jsonify({"status": "ok", **payload})

    @app.route("/api/admin/data-coverage")
    @jwt_required()
    @_admin_only_api
    @limiter.limit("30 per minute")
    def api_admin_data_coverage():
        summary = get_db().market_data.data_coverage_summary()
        return jsonify({"status": "ok", **summary})

    # -----------------------------------------------------------------------
    # Faz 6: Telegram linking, alerts, saved screens and digest preview.
    # -----------------------------------------------------------------------
    def _link_service():
        from bist_bot.services.telegram_link_service import TelegramLinkService

        return TelegramLinkService(get_db().alerts, None, settings)

    def _digest_service():
        from bist_bot.services.alert_digest_service import AlertDigestService

        db = get_db()
        return AlertDigestService(db.alerts, db.market_data, db.user_data, None, settings)

    @app.route("/api/alerts/telegram")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_telegram_status():
        return jsonify({"status": "ok", **_link_service().status(_user_id())})

    @app.route("/api/alerts/telegram/link", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("10 per minute")
    def api_telegram_link():
        payload = _link_service().create_token(_user_id())
        if payload is None:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "Telegram bot kullanıcı adı tanımlı değil (TELEGRAM_USER_BOT_USERNAME).",
                    }
                ),
                503,
            )
        return jsonify({"status": "ok", **payload})

    @app.route("/api/alerts/telegram", methods=["DELETE"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_telegram_unlink():
        _link_service().unlink(_user_id())
        return jsonify({"status": "ok"})

    @app.route("/api/alerts")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_alerts():
        return jsonify({"status": "ok", "alerts": get_db().alerts.list_alerts(_user_id())})

    @app.route("/api/alerts", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_alert_create():
        from bist_bot.strategy.scans import SCANS_BY_CODE

        payload = _safe_json_payload()
        kind = str(payload.get("kind") or "")
        raw_target = str(payload.get("target") or "").strip()
        if kind not in {"screen", "price", "change"}:
            return jsonify({"status": "error", "message": "Geçersiz alarm türü."}), 400
        # Scan ids are lowercase slugs (SCANS_BY_CODE keys); tickers are upper.
        target = raw_target.lower() if kind == "screen" else raw_target.upper()
        if kind == "screen":
            if target not in SCANS_BY_CODE:
                return jsonify({"status": "error", "message": "Bilinmeyen tarama."}), 400
            data = {"kind": kind, "target": target, "only_watchlist": payload.get("only_watchlist")}
        else:
            code = target.removesuffix(".IS")
            instrument = get_db().market_data.get_instrument(code)
            if instrument is None:
                return jsonify({"status": "error", "message": "Hisse bulunamadı."}), 404
            if kind == "price":
                op = str(payload.get("op") or "")
                if op not in {"above", "below"}:
                    return jsonify(
                        {"status": "error", "message": "Eşik yönü above/below olmalı."}
                    ), 400
                try:
                    threshold = float(payload.get("threshold"))
                except (TypeError, ValueError):
                    return jsonify({"status": "error", "message": "Eşik sayı olmalı."}), 400
                if threshold <= 0:
                    return jsonify(
                        {"status": "error", "message": "Eşik sıfırdan büyük olmalı."}
                    ), 400
                data = {"kind": kind, "target": instrument.ticker, "op": op, "threshold": threshold}
            else:
                try:
                    threshold = abs(float(payload.get("threshold")))
                except (TypeError, ValueError):
                    return jsonify(
                        {"status": "error", "message": "Değişim yüzdesi sayı olmalı."}
                    ), 400
                if threshold <= 0:
                    return jsonify(
                        {"status": "error", "message": "Değişim yüzdesi sıfırdan büyük olmalı."}
                    ), 400
                data = {"kind": kind, "target": instrument.ticker, "threshold": threshold}
        try:
            alert_id = get_db().alerts.add_alert(_user_id(), data, limit=_entitlements().alerts)
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok", "id": alert_id}), 201

    @app.route("/api/alerts/<int:alert_id>", methods=["DELETE"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_alert_delete(alert_id: int):
        try:
            get_db().alerts.delete_alert(_user_id(), alert_id)
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok"})

    @app.route("/api/alerts/<int:alert_id>", methods=["PATCH"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_alert_update(alert_id: int):
        payload = _safe_json_payload()
        changes: dict[str, Any] = {}
        if "enabled" in payload:
            if not isinstance(payload["enabled"], bool):
                return (
                    jsonify(
                        {"status": "error", "message": "enabled alanı true/false olmalı."}
                    ),
                    400,
                )
            changes["enabled"] = payload["enabled"]
        if payload.get("threshold") is not None:
            try:
                threshold = float(payload["threshold"])
            except (TypeError, ValueError):
                return jsonify({"status": "error", "message": "Eşik sayı olmalı."}), 400
            if not math.isfinite(threshold):
                return jsonify({"status": "error", "message": "Eşik sonlu bir sayı olmalı."}), 400
            if threshold < 0:
                return jsonify({"status": "error", "message": "Eşik negatif olamaz."}), 400
            changes["threshold"] = threshold
        if payload.get("op") is not None:
            if str(payload["op"]) not in {"above", "below"}:
                return jsonify({"status": "error", "message": "Geçersiz yön."}), 400
            changes["op"] = str(payload["op"])
        if not changes:
            return jsonify({"status": "error", "message": "Güncellenecek alan yok."}), 400
        try:
            alert = get_db().alerts.update_alert(_user_id(), alert_id, changes)
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok", "alert": alert})

    @app.route("/api/alerts/events")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_alert_events():
        limit = max(1, min(request.args.get("limit", 50, type=int) or 50, 200))
        unread_only = request.args.get("unread") in {"1", "true", "yes"}
        repo = get_db().alerts
        return jsonify(
            {
                "status": "ok",
                "events": repo.list_events(_user_id(), limit=limit, unread_only=unread_only),
                "unread": repo.count_unread_events(_user_id()),
            }
        )

    @app.route("/api/alerts/events/unread-count")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("90 per minute")
    def api_alert_events_unread():
        return jsonify({"status": "ok", "unread": get_db().alerts.count_unread_events(_user_id())})

    @app.route("/api/alerts/events/refresh", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("10 per minute")
    def api_alert_events_refresh():
        from datetime import datetime as _dt

        from bist_bot.notifier import TR

        raw = request.args.get("as_of")
        try:
            if raw:
                target = date.fromisoformat(raw)
            else:
                latest = get_db().market_data.list_snapshot_dates(limit=1)
                target = date.fromisoformat(latest[0]["as_of"]) if latest else _dt.now(TR).date()
        except ValueError:
            return jsonify({"status": "error", "message": "Geçersiz tarih."}), 400
        repo = get_db().alerts
        user_id = _user_id()
        try:
            rows = _digest_service().build_events(user_id, target)
        except Exception as exc:
            return _user_error(exc)
        written = repo.record_events(user_id, target, rows)
        return jsonify(
            {
                "status": "ok",
                "as_of": target.isoformat(),
                "written": written,
                "unread": repo.count_unread_events(user_id),
            }
        )

    @app.route("/api/alerts/events/read", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_alert_events_read():
        payload = _safe_json_payload()
        event_id = payload.get("id")
        if event_id is not None:
            try:
                event_id = int(event_id)
            except (TypeError, ValueError):
                return jsonify({"status": "error", "message": "Geçersiz kayıt."}), 400
        marked = get_db().alerts.mark_events_read(_user_id(), event_id=event_id)
        return jsonify(
            {
                "status": "ok",
                "marked": marked,
                "unread": get_db().alerts.count_unread_events(_user_id()),
            }
        )

    @app.route("/api/saved-screens")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("60 per minute")
    def api_saved_screens():
        return jsonify({"status": "ok", "screens": get_db().alerts.list_saved_screens(_user_id())})

    @app.route("/api/saved-screens", methods=["POST"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_saved_screen_create():
        from bist_bot.services.screener_service import ScreenerError, parse_conditions
        from bist_bot.strategy.scans import SCANS_BY_CODE

        payload = _safe_json_payload()
        body = payload.get("payload") or {}
        if not isinstance(body, dict):
            return jsonify({"status": "error", "message": "Filtre ayarları geçersiz."}), 400
        try:
            conditions = parse_conditions(body.get("conditions"))
        except ScreenerError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 400
        sector = body.get("sector")
        if sector is not None and not isinstance(sector, str):
            return jsonify({"status": "error", "message": "Sektör metin olmalı."}), 400
        sector = sector.strip() if isinstance(sector, str) else None
        scan_id = body.get("scan_id")
        if scan_id is not None and not isinstance(scan_id, str):
            return jsonify({"status": "error", "message": "Tarama kodu geçersiz."}), 400
        scan_id = scan_id.strip() if isinstance(scan_id, str) else None
        if scan_id and scan_id not in SCANS_BY_CODE:
            return jsonify({"status": "error", "message": "Bilinmeyen tarama."}), 400
        if not conditions and not sector and not scan_id:
            return jsonify(
                {"status": "error", "message": "En az bir koşul, sektör veya tarama seçin."}
            ), 400
        try:
            screen_id = get_db().alerts.add_saved_screen(
                _user_id(),
                str(payload.get("name") or ""),
                {
                    "conditions": conditions,
                    "sector": sector or None,
                    "scan_id": scan_id or None,
                },
                limit=_entitlements().saved_screens,
            )
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok", "id": screen_id}), 201

    @app.route("/api/saved-screens/<int:screen_id>", methods=["DELETE"])
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_saved_screen_delete(screen_id: int):
        try:
            get_db().alerts.delete_saved_screen(_user_id(), screen_id)
        except Exception as exc:
            return _user_error(exc)
        return jsonify({"status": "ok"})

    @app.route("/api/alerts/preview")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("20 per minute")
    def api_alerts_preview():
        import html as _html
        from datetime import datetime as _dt

        from bist_bot.notifier import TR

        raw = request.args.get("as_of")
        try:
            if raw:
                target = date.fromisoformat(raw)
            else:
                latest = get_db().market_data.list_snapshot_dates(limit=1)
                target = date.fromisoformat(latest[0]["as_of"]) if latest else _dt.now(TR).date()
        except ValueError:
            return jsonify({"status": "error", "message": "Geçersiz tarih."}), 400
        result = _digest_service().build(_user_id(), target, consume=False)
        plain = _html.unescape(re.sub(r"<[^>]+>", "", result.message)) if result.message else None
        return jsonify(
            {
                "status": "ok",
                "as_of": target.isoformat(),
                "message": result.message,
                "text": plain,
                "sections": result.sections,
            }
        )

    # -----------------------------------------------------------------------
    # Faz 7: legal documents, consent and the user's KVKK rights.
    # -----------------------------------------------------------------------
    @app.route("/legal/<slug>")
    def legal_page(slug: str):
        from bist_bot.legal import DRAFT_NOTICE, get_document

        document = get_document(slug)
        if document is None:
            return render_template("stitch/legal.html", document=None, draft_notice=""), 404
        return render_template(
            "stitch/legal.html",
            document=document,
            draft_notice=DRAFT_NOTICE if getattr(settings, "LEGAL_TEXTS_DRAFT", True) else "",
        )

    @app.route("/api/legal/documents")
    def api_legal_documents():
        from bist_bot.legal import document_list

        return jsonify({"status": "ok", "documents": document_list()})

    @app.route("/api/me/legal/accept", methods=["POST"])
    @jwt_required()
    def api_me_legal_accept():
        from bist_bot.legal import DOCUMENTS
        from bist_bot.services.account_service import record_acceptances

        payload = _safe_json_payload()
        requested = payload.get("documents")
        documents = (
            [str(item) for item in requested]
            if isinstance(requested, list) and requested
            else list(DOCUMENTS)
        )
        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return jsonify({"status": "error", "message": "Veri deposu kullanılamıyor."}), 503
        written = record_acceptances(manager, _user_id(), documents)
        return jsonify({"status": "ok", "accepted": written})

    @app.route("/api/me/export")
    @jwt_required()
    def api_me_export():
        from bist_bot.services.account_service import export_user

        manager = getattr(get_db(), "manager", None)
        if manager is None:
            return jsonify({"status": "error", "message": "Veri deposu kullanılamıyor."}), 503
        payload = export_user(manager, _user_id())
        if payload is None:
            return jsonify({"status": "error", "message": "Hesap bulunamadı."}), 404
        return jsonify({"status": "ok", **payload})

    @app.route("/api/me/delete", methods=["POST"])
    @jwt_required()
    def api_me_delete():
        from bist_bot.services.account_service import delete_user

        payload = _safe_json_payload()
        password = str(payload.get("password") or "")
        if not password:
            return jsonify({"status": "error", "message": "Şifre gerekli."}), 400
        user = _get_request_user()
        manager = getattr(get_db(), "manager", None)
        if user is None or manager is None:
            return jsonify({"status": "error", "message": "Hesap bulunamadı."}), 404
        with manager.engine.connect() as conn:
            row = conn.execute(
                text("SELECT password_hash FROM users WHERE id = :id"),
                {"id": int(user["id"])},
            ).first()
        if row is None:
            return jsonify({"status": "error", "message": "Hesap bulunamadı."}), 404
        verified, _upgraded = verify_and_rehash_password(password, str(row[0]))
        if not verified:
            return jsonify({"status": "error", "message": "Şifre doğrulanamadı."}), 401
        if not delete_user(manager, int(user["id"])):
            return jsonify({"status": "error", "message": "Hesap silinemedi."}), 503
        response = jsonify({"status": "ok"})
        unset_jwt_cookies(response)
        response.delete_cookie("access_token_cookie", path="/")
        return response

    # -----------------------------------------------------------------------
    # Faz 8a: scan scorecard (does the screen beat the market?)
    # -----------------------------------------------------------------------
    def _scorecard_service():
        from bist_bot.services.scan_scorecard_service import ScanScorecardService

        return ScanScorecardService(get_db().market_data, settings)

    def _score_horizons(raw: str | None) -> tuple[int, ...]:
        if not raw:
            return (5, 20, 60)
        values: list[int] = []
        for part in raw.split(","):
            try:
                horizon = int(part.strip())
            except ValueError:
                continue
            if 1 <= horizon <= 250:
                values.append(horizon)
        return tuple(sorted(set(values))[:4]) or (5, 20, 60)

    @app.route("/api/scores")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("20 per minute")
    def api_scores_all():
        since_raw = request.args.get("since")
        since = None
        if since_raw:
            try:
                since = date.fromisoformat(since_raw)
            except ValueError:
                return jsonify({"status": "error", "message": "Geçersiz tarih."}), 400
        refresh = request.args.get("refresh") in {"1", "true", "yes"}
        horizons = _score_horizons(request.args.get("horizons"))
        service = _scorecard_service()
        payload = service.all_scorecards(
            since=since,
            horizons=horizons,
            use_cache=not refresh,
        )
        meta = service.cache_metadata(since=since, horizons=horizons)
        return jsonify(
            {
                "status": "ok",
                "scores": payload,
                "cached": bool(service.cache_hit),
                "refresh": bool(refresh),
                "computed_at": meta["computed_at"],
                "ttl_hours": meta["ttl_hours"],
            }
        )

    @app.route("/api/scores/<scan_id>")
    @jwt_required()
    @_stock_api_required
    @limiter.limit("30 per minute")
    def api_score_one(scan_id: str):
        since_raw = request.args.get("since")
        since = None
        if since_raw:
            try:
                since = date.fromisoformat(since_raw)
            except ValueError:
                return jsonify({"status": "error", "message": "Geçersiz tarih."}), 400
        payload = _scorecard_service().scorecard(
            scan_id, since=since, horizons=_score_horizons(request.args.get("horizons"))
        )
        if payload is None:
            return jsonify({"status": "error", "message": "Bilinmeyen tarama."}), 404
        return jsonify({"status": "ok", "score": payload})

    # -----------------------------------------------------------------------
    # Stitch 1:1 Pixel-Exact UI Routes (Modern Web Sitesi Yenileme)
    # -----------------------------------------------------------------------
    def _ui_auth_required(view):
        """Server-side gate for /ui/* HTML pages (the login page stays public).

        The HttpOnly JWT cookie is the authority here; /api/* keeps using the
        Authorization header. Cookie auth only ever guards GET page renders,
        so no CSRF token is needed on this path. INVARIANT (Round 11): keep it
        that way — a cookie-authenticated unsafe method MUST require
        X-CSRF-TOKEN (see the JWT config comment in create_dashboard_app).
        Missing/invalid cookie -> 302 to /login.
        """

        @wraps(view)
        def wrapped(*args, **kwargs):
            try:
                verify_jwt_in_request(locations=["cookies"])
            except Exception:
                # Fail closed: missing, malformed (raw PyJWT errors escape
                # Flask-JWT-Extended's own hierarchy on the cookie path),
                # expired, or wrong-type tokens all bounce to /login.
                logger.info("ui_auth_redirect_login", route=request.path)
                resp = redirect("/login", code=302)
                resp.delete_cookie("access_token_cookie", path="/")
                return resp
            return view(*args, **kwargs)

        return wrapped

    @app.route("/login")
    @app.route("/ui/login")
    def ui_login():
        return render_template("stitch/login.html")

    @app.route("/")
    @app.route("/ui")
    @app.route("/ui/dashboard")
    @_ui_auth_required
    @_admin_required_ui
    def ui_dashboard():
        return render_template("stitch/dashboard.html")

    @app.route("/ui/signals")
    @_ui_auth_required
    @_admin_required_ui
    def ui_signals():
        return render_template("stitch/signals.html")

    @app.route("/ui/analysis")
    @_ui_auth_required
    @_admin_required_ui
    def ui_analysis():
        return render_template("stitch/analysis.html")

    @app.route("/ui/settings")
    @_ui_auth_required
    @_admin_required_ui
    def ui_settings():
        return render_template("stitch/settings.html")

    @app.route("/ui/beta")
    @_ui_auth_required
    def ui_beta():
        return render_template("stitch/beta.html")

    @app.route("/ui/stock/<code>")
    @_ui_auth_required
    @_stock_page_required
    def ui_stock(code: str):
        normalized = _normalize_stock_code(code)
        if normalized is None:
            return redirect("/ui/beta", code=302)
        return render_template(
            "stitch/stock.html",
            stock_code=normalized,
            attribution=getattr(settings, "DATA_ATTRIBUTION", ""),
        )

    @app.route("/ui/market")
    @_ui_auth_required
    @_stock_page_required
    def ui_market():
        return render_template(
            "stitch/market.html",
            attribution=getattr(settings, "DATA_ATTRIBUTION", ""),
        )

    @app.route("/ui/screener")
    @_ui_auth_required
    @_stock_page_required
    def ui_screener():
        return render_template(
            "stitch/screener.html",
            attribution=getattr(settings, "DATA_ATTRIBUTION", ""),
        )

    @app.route("/ui/compare")
    @_ui_auth_required
    @_stock_page_required
    def ui_compare():
        return render_template(
            "stitch/compare.html",
            attribution=getattr(settings, "DATA_ATTRIBUTION", ""),
        )

    @app.route("/ui/watchlist")
    @_ui_auth_required
    @_stock_page_required
    def ui_watchlist():
        return render_template("stitch/watchlist.html")

    @app.route("/ui/portfolio")
    @_ui_auth_required
    @_stock_page_required
    def ui_portfolio():
        return render_template("stitch/portfolio.html")

    @app.route("/ui/alerts")
    @_ui_auth_required
    @_stock_page_required
    def ui_alerts():
        return render_template("stitch/alerts.html")

    @app.route("/ui/scorecard")
    @_ui_auth_required
    @_stock_page_required
    def ui_scorecard():
        return render_template("stitch/scorecard.html")

    @app.route("/ui/billing")
    @_ui_auth_required
    def ui_billing():
        return render_template("stitch/billing.html")

    @app.route("/ui/admin")
    @_ui_auth_required
    @_admin_required_ui
    def ui_admin():
        return render_template("stitch/admin.html")

    return app


def create_default_dashboard_app(container: AppContainer | None = None) -> Flask:
    """Build the Flask API app from the shared application container."""
    logger.info("api_startup_begin")
    runtime_container = container or get_default_container()
    app = create_dashboard_app(
        fetcher=runtime_container.fetcher,
        engine=runtime_container.engine,
        db=runtime_container.db,
        broker=runtime_container.broker,
        circuit_breaker=runtime_container.circuit_breaker,
    )
    logger.info("api_startup_complete")
    return app


def main() -> None:
    """Run the standalone Flask API process."""
    configure_logging()
    app = create_default_dashboard_app()
    # Container entrypoint must listen on all interfaces; external exposure
    # is controlled by compose ports / Cloud Run ingress.
    bind_host = "0.0.0.0"  # nosec B104
    logger.info(
        "api_listening",
        host=bind_host,
        port=settings.FLASK_PORT,
    )
    app.run(
        host=bind_host,
        port=settings.FLASK_PORT,
        debug=False,
        use_reloader=False,
    )


if __name__ == "__main__":
    main()
