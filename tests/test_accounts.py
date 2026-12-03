"""Accounts: config, storage, sessions, CSRF, rate limits and access control."""

from __future__ import annotations

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from fpl_agent import api
from fpl_agent.accounts import routes, security
from fpl_agent.accounts.config import AccountsMisconfigured, load_config
from fpl_agent.accounts.firestore_store import FirestoreAccountStore
from fpl_agent.accounts.models import TeamSettings, parse_pins
from fpl_agent.accounts.store import SQLiteAccountStore
from tests.fake_firestore import FakeFirestore

ORIGIN = "http://web.test"
SECRET = "p" * 40
PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def fast_hashing(monkeypatch):
    # Same algorithm (argon2id), tiny cost, so the suite stays quick.
    monkeypatch.setattr(security, "_hasher", PasswordHasher(time_cost=1, memory_cost=64, parallelism=1))
    monkeypatch.setattr(security, "_dummy_hash", None)


@pytest.fixture
def store():
    st = SQLiteAccountStore(":memory:")
    cfg = load_config({"FPL_ENV": "development", "FPL_ACCOUNT_STORE": "sqlite",
                       "FPL_WEB_ORIGIN": ORIGIN, "FPL_PROXY_SECRET": SECRET})
    routes.configure(cfg, st)
    yield st
    routes.configure()


def browser(**headers) -> TestClient:
    """A client that behaves like a browser behind the web app's proxy."""
    return TestClient(api.app, headers={"origin": ORIGIN, "x-proxy-secret": SECRET, **headers})


def csrf(c: TestClient) -> dict:
    return {"x-csrf-token": c.get("/api/auth/session").json()["csrf"]}


def signup(c: TestClient, email="a@example.com", password=PASSWORD):
    r = c.post("/api/auth/signup", json={"email": email, "password": password}, headers=csrf(c))
    return r


def signed_in(email="a@example.com") -> TestClient:
    c = browser()
    assert signup(c, email).status_code == 201
    return c


# -- Config -------------------------------------------------------------------

def test_accounts_off_by_default():
    routes.configure(load_config({}))
    try:
        assert TestClient(api.app).get("/api/auth/session").status_code == 404
    finally:
        routes.configure()


@pytest.mark.parametrize("env", [
    {"K_SERVICE": "fpl-api", "FPL_ACCOUNT_STORE": "firestore"},                       # nothing set
    {"FPL_ENV": "production", "FPL_ACCOUNT_STORE": "firestore", "FPL_WEB_ORIGIN": "https://a.b"},
    {"FPL_ENV": "production", "FPL_ACCOUNT_STORE": "firestore", "FPL_WEB_ORIGIN": "https://a.b",
     "FPL_PROXY_SECRET": "short"},
    {"FPL_ENV": "production", "FPL_ACCOUNT_STORE": "firestore", "FPL_WEB_ORIGIN": "*",
     "FPL_PROXY_SECRET": SECRET},
    {"FPL_ENV": "production", "FPL_ACCOUNT_STORE": "firestore", "FPL_WEB_ORIGIN": "http://a.b",
     "FPL_PROXY_SECRET": SECRET},
    {"FPL_ENV": "production", "FPL_ACCOUNT_STORE": "sqlite", "FPL_WEB_ORIGIN": "https://a.b",
     "FPL_PROXY_SECRET": SECRET},
    {"FPL_ACCOUNT_STORE": "postgres"},
])
def test_production_fails_closed(env):
    with pytest.raises(AccountsMisconfigured):
        load_config(env)


def test_production_config_uses_secure_cookies():
    cfg = load_config({"K_SERVICE": "fpl-api", "FPL_ACCOUNT_STORE": "firestore",
                       "FPL_WEB_ORIGIN": "https://fpl.example.com/", "FPL_PROXY_SECRET": SECRET})
    assert cfg.production and cfg.secure_cookies
    assert cfg.web_origins == ("https://fpl.example.com",)
    assert cfg.session_cookie.startswith("__Secure-") and cfg.csrf_cookie.startswith("__Secure-")
    assert not load_config({"K_SERVICE": "x", "FPL_ENV": "development"}).production


# -- Store contract (SQLite and Firestore) ------------------------------------

@pytest.fixture(params=["sqlite", "firestore"])
def any_store(request):
    if request.param == "sqlite":
        return SQLiteAccountStore(":memory:")
    return FirestoreAccountStore(FakeFirestore())


def test_store_contract(any_store):
    st = any_store
    a = st.create_user("a@example.com", "hash-a")
    assert a and st.create_user("a@example.com", "other") is None        # email unique
    b = st.create_user("b@example.com", "hash-b")
    assert st.get_user_by_email("a@example.com") == a and st.get_user(b.id) == b
    assert st.get_user_by_email("nobody@example.com") is None

    st.set_password_hash(a.id, "hash-a2")
    assert st.get_user(a.id).password_hash == "hash-a2"

    for t in ("s1", "s2"):
        st.create_session(t, a.id, 9e9)
    st.create_session("s3", b.id, 9e9)
    assert st.get_session("s1").user_id == a.id
    st.delete_user_sessions(a.id, keep="s2")
    assert st.get_session("s1") is None and st.get_session("s2") and st.get_session("s3")
    st.delete_session("s2")
    assert st.get_session("s2") is None

    assert st.put_team(a.id, 7, {"horizon": 3}, max_teams=2)
    assert st.put_team(a.id, 7, {"horizon": 4}, max_teams=2)               # update, not a new link
    assert st.put_team(a.id, 8, {"horizon": 5}, max_teams=2)
    assert not st.put_team(a.id, 9, {}, max_teams=2)                        # cap
    assert st.put_team(b.id, 7, {"horizon": 8}, max_teams=2)                # same FPL team, own copy
    assert st.get_team(a.id, 7).settings == {"horizon": 4}
    assert st.get_team(b.id, 7).settings == {"horizon": 8}
    assert {t.team_id for t in st.list_teams(a.id)} == {7, 8}
    assert st.delete_team(a.id, 8) and not st.delete_team(a.id, 8)
    assert st.get_team(b.id, 8) is None

    st.delete_user(a.id)
    assert st.get_user(a.id) is None and st.get_user_by_email("a@example.com") is None
    assert st.get_team(a.id, 7) is None and st.get_team(b.id, 7) is not None
    assert st.create_user("a@example.com", "again")                         # email freed


# -- Sign up, sign in, sign out ------------------------------------------------

def test_signup_login_logout(store):
    c = browser()
    s = c.get("/api/auth/session").json()
    assert s == {"enabled": True, "user": None, "csrf": s["csrf"]}

    r = signup(c, " A@Example.com ")
    assert r.status_code == 201 and r.json()["user"] == {"email": "a@example.com"}
    assert PASSWORD not in r.text
    cookie = r.headers.get_list("set-cookie")
    session_cookie = next(h for h in cookie if h.startswith("fpl_session="))
    assert "HttpOnly" in session_cookie and "Path=/api" in session_cookie
    assert "samesite=lax" in session_cookie.lower()
    assert c.get("/api/auth/session").json()["user"] == {"email": "a@example.com"}

    # Only the hash of the token is stored.
    token = c.cookies.get("fpl_session")
    assert store.get_session(token) is None and store.get_session(security.token_hash(token))

    r = c.post("/api/auth/logout", headers=csrf(c))
    assert r.status_code == 200
    assert store.get_session(security.token_hash(token)) is None             # revoked server-side
    assert c.get("/api/auth/session").json()["user"] is None

    r = c.post("/api/auth/login", json={"email": "a@example.com", "password": PASSWORD}, headers=csrf(c))
    assert r.status_code == 200 and r.json()["user"]["email"] == "a@example.com"
    assert c.cookies.get("fpl_session") != token                            # fresh token


def test_password_is_hashed_with_argon2id(store):
    signed_in()
    stored = store.get_user_by_email("a@example.com").password_hash
    assert stored.startswith("$argon2id$") and PASSWORD not in stored


def test_wrong_password_and_unknown_email_look_the_same(store):
    signed_in()
    c = browser()
    wrong = c.post("/api/auth/login", json={"email": "a@example.com", "password": "nope nope nope"},
                   headers=csrf(c))
    unknown = c.post("/api/auth/login", json={"email": "z@example.com", "password": "nope nope nope"},
                     headers=csrf(c))
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"detail": "Wrong email or password."}


def test_duplicate_signup_is_generic(store):
    signed_in()
    r = signup(browser(), "a@example.com", "another long password")
    assert r.status_code == 400 and "a@example.com" not in r.text


def test_signup_validation_never_echoes_the_password(store):
    c = browser()
    r = signup(c, "a@example.com", "short")
    assert r.status_code == 422 and "short" not in r.text
    assert r.json() == {"detail": "Use at least 10 characters for your password."}
    assert signup(c, "not-an-email", PASSWORD).json()["detail"] == "Enter an email address."
    r = c.post("/api/auth/signup", json={"email": "a@example.com", "password": PASSWORD, "admin": True},
               headers=csrf(c))
    assert r.status_code == 422


def test_expired_session_is_rejected(store):
    c = signed_in()
    token = c.cookies.get("fpl_session")
    store._conn.execute("UPDATE sessions SET expires_at = 0")
    assert c.get("/api/account/teams").status_code == 401
    assert c.get("/api/auth/session").json()["user"] is None
    assert store.get_session(security.token_hash(token)) is None             # cleaned up


def test_revoked_and_forged_sessions_are_rejected(store):
    c = signed_in()
    other = browser()
    other.cookies.set("fpl_session", c.cookies.get("fpl_session"), path="/api")
    assert other.get("/api/account/teams").status_code == 200               # stolen cookie works…
    assert c.post("/api/auth/logout-all", headers=csrf(c)).status_code == 200
    assert other.get("/api/account/teams").status_code == 401               # …until revoked
    forged = browser()
    forged.cookies.set("fpl_session", security.new_token(), path="/api")
    assert forged.get("/api/account/teams").status_code == 401


def test_password_change_signs_out_other_sessions(store):
    c = signed_in()
    other = browser()
    other.post("/api/auth/login", json={"email": "a@example.com", "password": PASSWORD}, headers=csrf(other))
    assert other.get("/api/account/teams").status_code == 200
    body = {"current_password": "wrong password!", "new_password": "a new long password"}
    assert c.post("/api/auth/password", json=body, headers=csrf(c)).status_code == 401
    body["current_password"] = PASSWORD
    assert c.post("/api/auth/password", json=body, headers=csrf(c)).status_code == 200
    assert c.get("/api/account/teams").status_code == 200
    assert other.get("/api/account/teams").status_code == 401
    fresh = browser()
    r = fresh.post("/api/auth/login", json={"email": "a@example.com", "password": "a new long password"},
                   headers=csrf(fresh))
    assert r.status_code == 200


def test_delete_account(store):
    c = signed_in()
    h = csrf(c)
    c.put("/api/account/teams/5", json={"settings": {}}, headers=h)
    assert c.request("DELETE", "/api/account", json={"password": "wrong password"}, headers=h).status_code == 401
    assert c.request("DELETE", "/api/account", json={"password": PASSWORD}, headers=h).status_code == 200
    assert store.get_user_by_email("a@example.com") is None
    assert c.get("/api/account/teams").status_code == 401


# -- CSRF, origin and proxy ----------------------------------------------------

def test_csrf_token_required_for_changes(store):
    c = browser()
    body = {"email": "a@example.com", "password": PASSWORD}
    assert c.post("/api/auth/signup", json=body).status_code == 403                       # no token
    c.get("/api/auth/session")
    assert c.post("/api/auth/signup", json=body, headers={"x-csrf-token": "x" * 43}).status_code == 403
    assert signup(c).status_code == 201
    # A signed-in user's changes need the token too.
    assert c.put("/api/account/teams/5", json={"settings": {}}).status_code == 403
    assert c.post("/api/auth/logout").status_code == 403
    assert c.get("/api/auth/session").json()["user"] is not None


def test_cross_site_origin_rejected(store):
    c = signed_in()
    h = csrf(c)
    evil = {**h, "origin": "https://evil.example"}
    assert c.put("/api/account/teams/5", json={"settings": {}}, headers=evil).status_code == 403
    # No Origin: the Referer must be ours.
    c.headers.pop("origin")
    assert c.put("/api/account/teams/5", json={"settings": {}}, headers=h).status_code == 403
    ok = {**h, "referer": f"{ORIGIN}/team/5"}
    assert c.put("/api/account/teams/5", json={"settings": {}}, headers=ok).status_code == 200
    bad = {**h, "referer": "https://evil.example/x"}
    assert c.put("/api/account/teams/5", json={"settings": {}}, headers=bad).status_code == 403


def test_requests_must_come_through_the_proxy(store):
    direct = TestClient(api.app, headers={"origin": ORIGIN})
    assert direct.get("/api/auth/session").status_code == 403
    wrong = TestClient(api.app, headers={"origin": ORIGIN, "x-proxy-secret": "q" * 40})
    assert wrong.get("/api/auth/session").status_code == 403


def test_only_the_proxy_can_name_the_client_ip(store):
    from starlette.requests import Request

    def req(headers):
        return Request({"type": "http", "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
                        "client": ("10.0.0.1", 1234), "method": "GET", "path": "/"})
    assert routes.client_ip(req({"x-client-ip": "1.2.3.4", "x-proxy-secret": SECRET})) == "1.2.3.4"
    assert routes.client_ip(req({"x-client-ip": "1.2.3.4"})) == "10.0.0.1"
    assert routes.client_ip(req({"x-client-ip": "not-an-ip", "x-proxy-secret": SECRET})) == "10.0.0.1"


def test_oversized_body_refused(store):
    c = browser()
    r = c.post("/api/auth/login", content=b"{" + b" " * 20_000 + b"}",
               headers={**csrf(c), "content-type": "application/json"})
    assert r.status_code == 413


# -- Rate limits ----------------------------------------------------------------

def test_repeated_wrong_passwords_lock_the_email(store):
    signed_in()
    c = browser()
    h = csrf(c)
    for _ in range(5):
        r = c.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong password"}, headers=h)
        assert r.status_code == 401
    r = c.post("/api/auth/login", json={"email": "a@example.com", "password": PASSWORD}, headers=h)
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert "Wrong" not in r.text


def test_login_rate_limited_per_ip(store):
    c = browser(**{"x-client-ip": "203.0.113.9"})
    h = csrf(c)
    codes = [c.post("/api/auth/login", json={"email": f"u{i}@example.com", "password": "wrong password"},
                    headers=h).status_code for i in range(21)]
    assert codes[:20] == [401] * 20 and codes[20] == 429
    # Another IP is unaffected.
    d = browser(**{"x-client-ip": "203.0.113.10"})
    assert d.post("/api/auth/login", json={"email": "x@example.com", "password": "wrong password"},
                  headers=csrf(d)).status_code == 401


def test_signup_rate_limited_per_ip(store):
    c = browser(**{"x-client-ip": "198.51.100.7"})
    codes = [signup(c, f"u{i}@example.com").status_code for i in range(6)]
    assert codes == [201] * 5 + [429]


def test_rate_limiter_window():
    now = [0.0]
    lim = security.RateLimiter(limit=2, window=60, clock=lambda: now[0])
    assert lim.hit("k") == 0 and lim.hit("k") == 0
    assert lim.hit("k") == 60 and lim.retry_after("k") == 60
    now[0] = 59.5
    assert lim.retry_after("k") == 1
    now[0] = 60
    assert lim.hit("k") == 0


# -- Team settings and access control --------------------------------------------

def test_team_settings_round_trip(store):
    c = signed_in()
    h = csrf(c)
    assert c.get("/api/account/teams/123").status_code == 404
    settings = {**TeamSettings().model_dump(), "horizon": 3, "locked": [10, 10, 11],
                "chipPins": {"bboost": 24, "3xc": 30}}
    r = c.put("/api/account/teams/123", json={"settings": settings}, headers=h)
    assert r.status_code == 200 and r.json()["settings"]["locked"] == [10, 11]
    got = c.get("/api/account/teams/123").json()["settings"]
    assert got["horizon"] == 3 and got["chipPins"] == {"bboost": 24, "3xc": 30}
    assert [t["team_id"] for t in c.get("/api/account/teams").json()["teams"]] == [123]
    assert c.delete("/api/account/teams/123", headers=h).status_code == 200
    assert c.get("/api/account/teams/123").status_code == 404


def test_users_only_see_their_own_settings(store):
    alice, bob = signed_in("alice@example.com"), signed_in("bob@example.com")
    alice.put("/api/account/teams/123", json={"settings": {"horizon": 3}}, headers=csrf(alice))
    # Bob can't read Alice's copy…
    assert bob.get("/api/account/teams/123").status_code == 404
    assert bob.get("/api/account/teams").json()["teams"] == []
    # …and linking the same FPL team gives him his own, leaving hers alone.
    assert bob.put("/api/account/teams/123", json={"settings": {"horizon": 8}},
                   headers=csrf(bob)).status_code == 200
    assert bob.delete("/api/account/teams/999", headers=csrf(bob)).status_code == 404
    assert alice.get("/api/account/teams/123").json()["settings"]["horizon"] == 3
    assert bob.delete("/api/account/teams/123", headers=csrf(bob)).status_code == 200
    assert alice.get("/api/account/teams/123").json()["settings"]["horizon"] == 3


def test_signed_out_cant_touch_settings(store):
    c = browser()
    assert c.get("/api/account/teams").status_code == 401
    assert c.put("/api/account/teams/1", json={"settings": {}}, headers=csrf(c)).status_code == 401


@pytest.mark.parametrize("settings", [
    {"horizon": 9},
    {"chip": "bboost"},
    {"bank": float("inf")},
    {"locked": list(range(1, 17))},
    {"locked": [1], "banned": [1]},
    {"chipPins": {"bboost": 24, "3xc": 24}},          # one chip per week
    {"chipPins": {"bboost": 39}},
    {"chipPins": {"benchboost": 20}},
    {"league": 0},
    {"isAdmin": True},
])
def test_settings_are_validated(store, settings):
    c = signed_in()
    body = {"settings": settings}
    r = c.put("/api/account/teams/5", content=__import__("json").dumps(body, allow_nan=True),
              headers={**csrf(c), "content-type": "application/json"})
    assert r.status_code == 422


def test_team_id_and_link_count_bounded(store):
    c = signed_in()
    h = csrf(c)
    assert c.put("/api/account/teams/0", json={"settings": {}}, headers=h).status_code == 422
    for t in range(1, 11):
        assert c.put(f"/api/account/teams/{t}", json={"settings": {}}, headers=h).status_code == 200
    assert c.put("/api/account/teams/11", json={"settings": {}}, headers=h).status_code == 409


def test_parse_pins():
    assert parse_pins(None) == {} and parse_pins("") == {}
    assert parse_pins("bboost:24, 3xc:30") == {"bboost": 24, "3xc": 30}
    for bad in ("bboost", "bboost:x", "bboost:0", "bboost:39", "tc:20", "bboost:20,bboost:21",
                "bboost:20,3xc:20"):
        with pytest.raises(ValueError):
            parse_pins(bad)
