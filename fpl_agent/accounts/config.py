"""Account settings, read from the environment.

Production is ``FPL_ENV=production``, or any Cloud Run service (which sets
``K_SERVICE``) unless ``FPL_ENV=development`` says otherwise. In production the
config fails closed: a missing web origin or proxy secret, or a store that
would lose data on restart (SQLite on Cloud Run's ephemeral disk), raises
``AccountsMisconfigured`` instead of starting with weaker protection.

Environment:

``FPL_ACCOUNT_STORE``  ``firestore`` (production), ``sqlite`` (dev and tests),
                       or unset/``off`` to turn accounts off.
``FPL_ACCOUNT_DB``     SQLite file for the ``sqlite`` store (default accounts.db).
``FPL_FIRESTORE_PROJECT`` / ``FPL_FIRESTORE_DATABASE`` / ``FPL_FIRESTORE_PREFIX``
                       Firestore project (default: the service's own), database
                       (default ``(default)``) and collection-name prefix
                       (default ``fpl_``). Credentials come from the runtime's
                       service account; there is no key to configure.
``FPL_WEB_ORIGIN``     Comma-separated origins allowed to make account
                       requests, e.g. ``https://fpl.example.com``. Required in
                       production.
``FPL_PROXY_SECRET``   Shared secret the web app's /api proxy sends as
                       ``X-Proxy-Secret``. Required in production: account
                       routes refuse requests without it, and only requests
                       carrying it may name the client IP for rate limits.
``FPL_SESSION_DAYS``   Session lifetime in days (default 30, 1–90).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DEV_ORIGINS = ("http://localhost:3000", "http://127.0.0.1:3000")


class AccountsMisconfigured(RuntimeError):
    """Accounts are switched on but a required setting is missing or unsafe."""


@dataclass(frozen=True)
class AccountsConfig:
    enabled: bool
    production: bool
    store: str = "off"
    sqlite_path: str = "accounts.db"
    firestore_project: str | None = None
    firestore_database: str = "(default)"
    firestore_prefix: str = "fpl_"
    web_origins: tuple[str, ...] = field(default_factory=tuple)
    proxy_secret: str = ""
    session_days: int = 30

    @property
    def secure_cookies(self) -> bool:
        return self.production

    @property
    def session_cookie(self) -> str:
        # __Secure- makes browsers refuse the cookie unless it's Secure.
        return "__Secure-fpl_session" if self.production else "fpl_session"

    @property
    def csrf_cookie(self) -> str:
        return "__Secure-fpl_csrf" if self.production else "fpl_csrf"


def is_production(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    mode = env.get("FPL_ENV", "").strip().lower()
    if mode in {"production", "prod"}:
        return True
    if mode in {"development", "dev", "test"}:
        return False
    return bool(env.get("K_SERVICE"))   # Cloud Run


def load_config(env: dict | None = None) -> AccountsConfig:
    """Read and check the account settings. Raises AccountsMisconfigured."""
    env = os.environ if env is None else env
    production = is_production(env)
    store = env.get("FPL_ACCOUNT_STORE", "").strip().lower() or "off"
    if store in {"off", "none", "0", "false"}:
        return AccountsConfig(enabled=False, production=production)
    if store not in {"sqlite", "firestore"}:
        raise AccountsMisconfigured(f"FPL_ACCOUNT_STORE must be 'firestore', 'sqlite' or 'off', not {store!r}.")

    origins = tuple(o.strip().rstrip("/") for o in env.get("FPL_WEB_ORIGIN", "").split(",") if o.strip())
    secret = env.get("FPL_PROXY_SECRET", "")
    try:
        days = int(env.get("FPL_SESSION_DAYS", "30"))
    except ValueError as exc:
        raise AccountsMisconfigured("FPL_SESSION_DAYS must be a whole number of days.") from exc
    if not 1 <= days <= 90:
        raise AccountsMisconfigured("FPL_SESSION_DAYS must be between 1 and 90.")

    if production:
        missing = [name for name, v in (("FPL_WEB_ORIGIN", origins), ("FPL_PROXY_SECRET", secret)) if not v]
        if missing:
            raise AccountsMisconfigured(f"Accounts are on in production but {', '.join(missing)} "
                                        "is not set.")
        if len(secret) < 32:
            raise AccountsMisconfigured("FPL_PROXY_SECRET must be at least 32 characters "
                                        "(e.g. `openssl rand -hex 32`).")
        if any("*" in o or not o.startswith("https://") for o in origins):
            raise AccountsMisconfigured("FPL_WEB_ORIGIN must list exact https:// origins in production.")
        if store == "sqlite":
            raise AccountsMisconfigured("The sqlite account store keeps data on local disk, which "
                                        "Cloud Run wipes on restart. Use FPL_ACCOUNT_STORE=firestore.")
    elif not origins:
        origins = DEV_ORIGINS

    return AccountsConfig(
        enabled=True, production=production, store=store,
        sqlite_path=env.get("FPL_ACCOUNT_DB", "accounts.db"),
        firestore_project=env.get("FPL_FIRESTORE_PROJECT") or None,
        firestore_database=env.get("FPL_FIRESTORE_DATABASE") or "(default)",
        firestore_prefix=env.get("FPL_FIRESTORE_PREFIX", "fpl_"),
        web_origins=origins, proxy_secret=secret, session_days=days,
    )
