# SPDX-License-Identifier: AGPL-3.0-or-later
"""Single shared bearer token for the web UI and the API (``PDF2AUDIO_API_TOKEN``).

Auth is decided once at startup by :func:`ensure_token`: a token from the environment, a generated token
file (``<data dir>/api_token``, mode 0600) when the bind address is not loopback, or none (loopback bind
or ``PDF2AUDIO_AUTH=off``). When a token is active, every route needs one of:

* ``Authorization: Bearer <token>`` (native app, scripts), or
* the signed session cookie ``p2a`` set by ``POST /login`` (browsers: an
  ``<audio>`` element cannot send headers).

Public even with a token: ``/api/v1/health``, ``/login``, ``/static/*``,
``/manifest.webmanifest`` and ``/sw.js``. The token is never accepted in a
query string (it would end up in access logs).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import time
from datetime import timedelta
from urllib.parse import quote

import config
from flask import Flask, jsonify, make_response, redirect, render_template, request, session
from flask.sessions import SecureCookieSessionInterface
from itsdangerous import URLSafeTimedSerializer

SESSION_DAYS = 180
LOGIN_FAILS_PER_MIN = 10
PUBLIC_PATHS = ("/api/v1/health", "/login", "/manifest.webmanifest", "/sw.js")
_failures: dict[str, list[float]] = {}
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
log = logging.getLogger("pdf2audio.auth")
#: where the active token came from: "env", "file" or "" (none); set by ensure_token, never the value itself
token_source = ""


def is_loopback(host: str) -> bool:
    host = str(host or "").strip().lower().strip("[]")
    return host in LOOPBACK_HOSTS or host.startswith("127.")


def ensure_token(host: str) -> str:
    """Decide the sign-in token for this process and return it ("" when auth is off).

    * ``PDF2AUDIO_API_TOKEN`` set: used as is, the token file is ignored.
    * ``PDF2AUDIO_AUTH=off``: no token, with a loud warning.
    * ``auto`` on a loopback host: no token (local use).
    * ``auto`` on any other host, or ``on`` anywhere: read ``<data dir>/api_token`` or create it with a
      random value (mode 0600). The value is never logged, only the file path.
    """
    global token_source
    mode = str(getattr(config, "PDF2AUDIO_AUTH", "auto") or "auto").strip().lower()
    token_source = ""
    if token():
        token_source = "env"
        return token()
    if mode == "off":
        log.warning("WARNING: authentication is OFF (PDF2AUDIO_AUTH=off): anyone who can reach this port can use it")
        return ""
    if mode != "on" and is_loopback(host):
        return ""
    path = config.TOKEN_FILE
    value = ""
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
    if not value:
        path.parent.mkdir(parents=True, exist_ok=True)
        value = secrets.token_urlsafe(32)
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:  # another process won the race, or an empty file: use what is there
            value = path.read_text(encoding="utf-8").strip() or value
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(value + "\n")
    config.PDF2AUDIO_API_TOKEN = value
    token_source = "file"
    log.info("auth: token required; read it with: cat %s  (in Docker: docker compose exec pdf2audio cat /data/api_token)", path)
    return value


def token() -> str:
    return str(getattr(config, "PDF2AUDIO_API_TOKEN", "") or "")


def enabled() -> bool:
    return bool(token())


def _fingerprint() -> str:
    return hashlib.sha256(b"p2a-fp:" + token().encode("utf-8")).hexdigest()[:24]


def session_key() -> str:
    """Secret for the session cookie: explicit key, else derived from (and so rotating with) the token."""
    explicit = str(getattr(config, "PDF2AUDIO_SECRET_KEY", "") or "")
    if explicit:
        return explicit
    if not enabled():
        return ""
    return hmac.new(token().encode("utf-8"), b"pdf2audio-session", hashlib.sha256).hexdigest()


def _token_matches(candidate: str) -> bool:
    return enabled() and hmac.compare_digest(candidate.encode("utf-8"), token().encode("utf-8"))


def bearer_header() -> str | None:
    header = request.headers.get("Authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return None


def has_valid_bearer() -> bool:
    """True for a request carrying the right bearer token (no ambient credentials, so no CSRF)."""
    supplied = bearer_header()
    return supplied is not None and _token_matches(supplied)


def _session_ok() -> bool:
    return enabled() and hmac.compare_digest(str(session.get("fp", "")), _fingerprint())


class _Sessions(SecureCookieSessionInterface):
    """Cookie sessions keyed from the *current* token, with ``Secure`` on HTTPS requests."""

    def get_signing_serializer(self, app):
        key = session_key()
        if not key:
            return None
        return URLSafeTimedSerializer(
            key,
            salt=self.salt,
            serializer=self.serializer,
            signer_kwargs={"key_derivation": self.key_derivation, "digest_method": self.digest_method},
        )

    def get_cookie_secure(self, app):
        return bool(request.is_secure)


def _unauthorized():
    response = jsonify({"error": {"code": "unauthorized", "message": "a valid bearer token is required"}})
    response.status_code = 401
    response.headers["WWW-Authenticate"] = "Bearer"
    return response


def _safe_next(target: str | None) -> str:
    """Same-origin paths only (no scheme, no host, no protocol-relative or backslash tricks)."""
    target = str(target or "")
    if target.startswith("/") and not target.startswith("//") and "\\" not in target and "\n" not in target:
        return target
    return "/"


def _rate_limited(ip: str) -> bool:
    now = time.monotonic()
    recent = [t for t in _failures.get(ip, []) if now - t < 60.0]
    _failures[ip] = recent
    return len(recent) >= LOGIN_FAILS_PER_MIN


def init_app(app: Flask) -> None:
    app.session_interface = _Sessions()
    app.config["SESSION_COOKIE_NAME"] = "p2a"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.permanent_session_lifetime = timedelta(days=SESSION_DAYS)

    @app.before_request
    def _require_auth():
        if not enabled():
            return None
        path = request.path
        if request.method == "OPTIONS" and path.startswith("/api/v1/"):
            return None  # CORS preflights carry no credentials and reveal nothing
        if path.startswith("/static/") or path in PUBLIC_PATHS:
            return None
        if bearer_header() is not None:
            return None if has_valid_bearer() else _unauthorized()
        if _session_ok():
            return None
        machine = path.startswith(("/api/", "/audio/", "/download/")) or request.method not in ("GET", "HEAD")
        if machine:
            return _unauthorized()
        return redirect("/login?next=" + quote(request.full_path.rstrip("?"), safe="/"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        nxt = _safe_next(request.values.get("next"))
        if not enabled():
            return redirect(nxt)
        if request.method == "GET":
            return render_template("login.html", next=nxt, error=""), 200
        ip = request.remote_addr or "?"
        if _rate_limited(ip):
            response = make_response(render_template("login.html", next=nxt, error="Too many attempts. Wait a minute."))
            response.status_code = 429
            return response
        if _token_matches(str(request.form.get("token") or "")):
            session.clear()
            session["fp"] = _fingerprint()
            session.permanent = True
            return redirect(nxt)
        _failures.setdefault(ip, []).append(time.monotonic())
        response = make_response(render_template("login.html", next=nxt, error="That token is not right."))
        response.status_code = 401
        return response
