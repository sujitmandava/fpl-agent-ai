"""``/api/auth/*`` and ``/api/account/*``: sign-up, sign-in, and saved team settings.

The browser never talks to this API directly: the web app's ``/api`` route
forwards requests from its own origin, so cookies belong to the web origin.

Every request here:

* 404s when accounts are off (``FPL_ACCOUNT_STORE`` unset);
* must carry ``X-Proxy-Secret`` when ``FPL_PROXY_SECRET`` is set (always in
  production), so nothing reaches these routes except through the web app;
* if it changes state (POST/PUT/DELETE), must come from an allowed web origin
  (``Origin``, else ``Referer``) and echo the CSRF token in ``X-CSRF-Token``
  matching the HttpOnly CSRF cookie (double submit). The token comes from
  ``GET /api/auth/session`` and is rotated on sign-in and sign-out.

Sessions are opaque random tokens in an HttpOnly, SameSite=Lax cookie scoped
to ``/api`` (Secure in production). The store keeps only their SHA-256, with
an absolute expiry; sign-out deletes the record.

Sign-in and sign-up are rate limited per client IP, and repeated wrong
passwords lock that email for a while. Error messages never say whether an
account exists (sign-up can't fully hide it: see the README).
"""

from __future__ import annotations

import ipaddress
import logging
import threading
import time
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from fpl_agent.accounts import security
from fpl_agent.accounts.config import AccountsConfig, load_config
from fpl_agent.accounts.models import (
    MAX_TEAMS_PER_ACCOUNT,
    Credentials,
    PasswordChange,
    PasswordConfirm,
    SignUp,
    TeamSettings,
    TeamSettingsBody,
)
from fpl_agent.accounts.store import AccountStore, Session, User, make_store

logger = logging.getLogger(__name__)

PREFIXES = ("/api/auth", "/api/account")
MAX_BODY_BYTES = 16 * 1024
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
NO_STORE = {"Cache-Control": "no-store"}

# Rate limits (one API instance sees every request; see security.RateLimiter).
login_per_ip = security.RateLimiter(limit=20, window=10 * 60)
login_failures = security.RateLimiter(limit=5, window=15 * 60)     # per email: lockout
signup_per_ip = security.RateLimiter(limit=5, window=60 * 60)
sensitive_per_user = security.RateLimiter(limit=5, window=15 * 60)  # password change, delete
LIMITERS = (login_per_ip, login_failures, signup_per_ip, sensitive_per_user)

_state: dict = {"config": None, "store": None}
_state_lock = threading.Lock()


def config() -> AccountsConfig:
    with _state_lock:
        if _state["config"] is None:
            _state["config"] = load_config()
        return _state["config"]


def store() -> AccountStore:
    cfg = config()
    with _state_lock:
        if _state["store"] is None:
            _state["store"] = make_store(cfg)
        return _state["store"]


def configure(cfg: AccountsConfig | None = None, st: AccountStore | None = None) -> None:
    """Set (or with no arguments, forget) the config and store. For tests and startup."""
    with _state_lock:
        _state["config"], _state["store"] = cfg, st
    for limiter in LIMITERS:
        limiter.clear()


# -- Guards -------------------------------------------------------------------

def _origin_of(request: Request) -> str | None:
    origin = request.headers.get("origin")
    if origin and origin != "null":
        return origin.rstrip("/")
    referer = request.headers.get("referer")
    if referer:
        parts = urlsplit(referer)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}"
    return None


def guard(request: Request) -> AccountsConfig:
    """Accounts on, request came through the web app's proxy, and (for changes) not cross-site."""
    cfg = config()
    if not cfg.enabled:
        raise HTTPException(404, "Not found")
    if cfg.proxy_secret and not security.same(request.headers.get("x-proxy-secret"), cfg.proxy_secret):
        raise HTTPException(403, "Request blocked.")
    if request.method in UNSAFE:
        if _origin_of(request) not in cfg.web_origins:
            raise HTTPException(403, "Request blocked: it didn't come from this site.")
        if not security.same(request.cookies.get(cfg.csrf_cookie), request.headers.get("x-csrf-token")):
            raise HTTPException(403, "Your session expired. Reload the page and try again.")
    return cfg


def client_ip(request: Request) -> str:
    """The caller's IP for rate limits. Only the web app's proxy (which proves
    itself with the proxy secret) may name it; anything else uses the socket."""
    cfg = config()
    claimed = request.headers.get("x-client-ip", "").strip()
    if claimed and cfg.proxy_secret and security.same(request.headers.get("x-proxy-secret"), cfg.proxy_secret):
        try:
            return str(ipaddress.ip_address(claimed))
        except ValueError:
            pass
    return request.client.host if request.client else "unknown"


def _session(request: Request) -> tuple[User, Session] | None:
    cfg = config()
    token = request.cookies.get(cfg.session_cookie)
    if not token or len(token) > 128:
        return None
    st = store()
    key = security.token_hash(token)
    session = st.get_session(key)
    if session is None:
        return None
    if session.expires_at <= time.time():
        st.delete_session(key)
        return None
    user = st.get_user(session.user_id)
    return (user, session) if user else None


def current_user(request: Request) -> tuple[User, Session]:
    found = _session(request)
    if found is None:
        raise HTTPException(401, "Sign in to do that.", headers=NO_STORE)
    return found


def _too_many(retry: int) -> HTTPException:
    minutes = max(1, round(retry / 60))
    return HTTPException(429, f"Too many attempts. Try again in {minutes} minute{'s' if minutes != 1 else ''}.",
                         headers={"Retry-After": str(retry)})


# -- Cookies ------------------------------------------------------------------

def _cookie(response: Response, cfg: AccountsConfig, name: str, value: str, max_age: int | None) -> None:
    response.set_cookie(name, value, max_age=max_age, path="/api", httponly=True,
                        secure=cfg.secure_cookies, samesite="lax")


def _new_csrf(response: Response, cfg: AccountsConfig) -> str:
    token = security.new_token()
    _cookie(response, cfg, cfg.csrf_cookie, token, max_age=None)
    return token


def _start_session(response: Response, cfg: AccountsConfig, user: User) -> None:
    token = security.new_token()
    ttl = cfg.session_days * 86400
    store().create_session(security.token_hash(token), user.id, time.time() + ttl)
    _cookie(response, cfg, cfg.session_cookie, token, max_age=ttl)


def _end_session(response: Response, cfg: AccountsConfig) -> None:
    response.delete_cookie(cfg.session_cookie, path="/api", httponly=True,
                           secure=cfg.secure_cookies, samesite="lax")


def _user_out(user: User) -> dict:
    return {"email": user.email}


# -- Validation errors: messages only, never the submitted values -------------

FRIENDLY = {
    ("password", "string_too_short"): "Use at least 10 characters for your password.",
    ("new_password", "string_too_short"): "Use at least 10 characters for your new password.",
    ("password", "string_too_long"): "Use at most 128 characters for your password.",
    ("new_password", "string_too_long"): "Use at most 128 characters for your new password.",
}


def validation_error(request: Request, exc: RequestValidationError | ValidationError) -> JSONResponse:
    """422 for account routes with a readable message and no echo of the input
    (FastAPI's default would send the password back)."""
    errors = exc.errors()
    first = errors[0] if errors else {}
    field = str(first.get("loc", ("",))[-1])
    msg = FRIENDLY.get((field, first.get("type", ""))) or str(first.get("msg", "Check what you entered."))
    msg = msg.removeprefix("Value error, ")
    return JSONResponse({"detail": msg}, status_code=422, headers=NO_STORE)


# -- Routes -------------------------------------------------------------------

auth = APIRouter(prefix="/api/auth", dependencies=[Depends(guard)])
account = APIRouter(prefix="/api/account", dependencies=[Depends(guard)])


@auth.get("/session")
def get_session(request: Request, response: Response) -> dict:
    """Who's signed in, plus the CSRF token to send with changes."""
    cfg = config()
    response.headers.update(NO_STORE)
    csrf = request.cookies.get(cfg.csrf_cookie)
    if not csrf or not 32 <= len(csrf) <= 128:
        csrf = _new_csrf(response, cfg)
    found = _session(request)
    if found is None and request.cookies.get(cfg.session_cookie):
        _end_session(response, cfg)
    return {"enabled": True, "user": _user_out(found[0]) if found else None, "csrf": csrf}


@auth.post("/signup", status_code=201)
def signup(body: SignUp, request: Request, response: Response) -> dict:
    cfg = config()
    retry = signup_per_ip.hit(client_ip(request))
    if retry:
        raise _too_many(retry)
    # Hash first, so a taken email costs the same time as a new one.
    user = store().create_user(body.email, security.hash_password(body.password))
    if user is None:
        raise HTTPException(400, "Couldn't create an account with those details. "
                                 "If you already have one, sign in instead.", headers=NO_STORE)
    logger.info("Account created.")
    _start_session(response, cfg, user)
    response.headers.update(NO_STORE)
    return {"user": _user_out(user), "csrf": _new_csrf(response, cfg)}


@auth.post("/login")
def login(body: Credentials, request: Request, response: Response) -> dict:
    cfg = config()
    retry = login_per_ip.hit(client_ip(request))
    if retry:
        raise _too_many(retry)
    who = security.email_key(body.email)
    retry = login_failures.retry_after(who)
    if retry:
        raise _too_many(retry)
    st = store()
    user = st.get_user_by_email(body.email)
    if not security.verify_password(user.password_hash if user else None, body.password):
        login_failures.hit(who)
        raise HTTPException(401, "Wrong email or password.", headers=NO_STORE)
    login_failures.reset(who)
    if security.needs_rehash(user.password_hash):
        st.set_password_hash(user.id, security.hash_password(body.password))
    # A fresh token on every sign-in; drop any session this browser already had.
    old = request.cookies.get(cfg.session_cookie)
    if old:
        st.delete_session(security.token_hash(old))
    _start_session(response, cfg, user)
    response.headers.update(NO_STORE)
    return {"user": _user_out(user), "csrf": _new_csrf(response, cfg)}


@auth.post("/logout")
def logout(request: Request, response: Response) -> dict:
    cfg = config()
    token = request.cookies.get(cfg.session_cookie)
    if token:
        store().delete_session(security.token_hash(token))
    _end_session(response, cfg)
    response.headers.update(NO_STORE)
    return {"user": None, "csrf": _new_csrf(response, cfg)}


@auth.post("/logout-all")
def logout_all(response: Response, who: tuple[User, Session] = Depends(current_user)) -> dict:
    cfg = config()
    user, _ = who
    store().delete_user_sessions(user.id)
    _end_session(response, cfg)
    response.headers.update(NO_STORE)
    return {"user": None, "csrf": _new_csrf(response, cfg)}


@auth.post("/password")
def change_password(body: PasswordChange, response: Response,
                    who: tuple[User, Session] = Depends(current_user)) -> dict:
    """Change the password; every other session is signed out."""
    user, session = who
    retry = sensitive_per_user.hit(user.id)
    if retry:
        raise _too_many(retry)
    if not security.verify_password(user.password_hash, body.current_password):
        raise HTTPException(401, "Your current password is wrong.", headers=NO_STORE)
    st = store()
    st.set_password_hash(user.id, security.hash_password(body.new_password))
    st.delete_user_sessions(user.id, keep=session.token_hash)
    response.headers.update(NO_STORE)
    return {"user": _user_out(user)}


@account.delete("")
def delete_account(body: PasswordConfirm, response: Response,
                   who: tuple[User, Session] = Depends(current_user)) -> dict:
    user, _ = who
    retry = sensitive_per_user.hit(user.id)
    if retry:
        raise _too_many(retry)
    if not security.verify_password(user.password_hash, body.password):
        raise HTTPException(401, "Wrong password.", headers=NO_STORE)
    store().delete_user(user.id)
    cfg = config()
    _end_session(response, cfg)
    response.headers.update(NO_STORE)
    return {"user": None, "csrf": _new_csrf(response, cfg)}


TeamId = Annotated[int, Path(ge=1, le=1_000_000_000)]


def _settings_out(stored: dict) -> dict:
    """Stored settings, re-checked on the way out (old shapes fall back to defaults)."""
    try:
        return TeamSettings.model_validate(stored).model_dump()
    except ValidationError:
        return TeamSettings().model_dump()


@account.get("/teams")
def list_teams(response: Response, who: tuple[User, Session] = Depends(current_user)) -> dict:
    response.headers.update(NO_STORE)
    return {"teams": [{"team_id": t.team_id, "settings": _settings_out(t.settings), "updated_at": t.updated_at}
                      for t in store().list_teams(who[0].id)],
            "max_teams": MAX_TEAMS_PER_ACCOUNT}


@account.get("/teams/{team_id}")
def get_team(response: Response, team_id: TeamId,
             who: tuple[User, Session] = Depends(current_user)) -> dict:
    link = store().get_team(who[0].id, team_id)
    if link is None:
        raise HTTPException(404, "This team isn't linked to your account.", headers=NO_STORE)
    response.headers.update(NO_STORE)
    return {"team_id": team_id, "settings": _settings_out(link.settings), "updated_at": link.updated_at}


@account.put("/teams/{team_id}")
def put_team(body: TeamSettingsBody, response: Response, team_id: TeamId,
             who: tuple[User, Session] = Depends(current_user)) -> dict:
    settings = body.settings.model_dump()
    if not store().put_team(who[0].id, team_id, settings, MAX_TEAMS_PER_ACCOUNT):
        raise HTTPException(409, f"You can link up to {MAX_TEAMS_PER_ACCOUNT} teams. "
                                 "Unlink one first.", headers=NO_STORE)
    response.headers.update(NO_STORE)
    return {"team_id": team_id, "settings": settings}


@account.delete("/teams/{team_id}")
def delete_team(response: Response, team_id: TeamId,
                who: tuple[User, Session] = Depends(current_user)) -> dict:
    if not store().delete_team(who[0].id, team_id):
        raise HTTPException(404, "This team isn't linked to your account.", headers=NO_STORE)
    response.headers.update(NO_STORE)
    return {"team_id": team_id, "linked": False}


async def limit_body(request: Request, call_next):
    """Middleware: account requests carry small JSON bodies; refuse big ones unread."""
    if request.url.path.startswith(PREFIXES):
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > MAX_BODY_BYTES):
            return JSONResponse({"detail": "Request too large."}, status_code=413)
    return await call_next(request)
