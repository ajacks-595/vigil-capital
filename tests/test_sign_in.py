"""Signing in can't be skipped: no password yet, a password, or a sign-in proxy."""
import re

import pytest

from tests.conftest import PROXY_LOGIN, make_app

PASSWORD = "correct horse battery"
PUBLIC = {"auth.login", "auth.logout", "auth.setup", "static", "api.health"}


@pytest.fixture(autouse=True)
def fast_hash(monkeypatch):
    monkeypatch.setattr("app.security.PBKDF2_METHOD", "pbkdf2:sha256:1000")


@pytest.fixture
def new_app(tmp_path, monkeypatch):
    """An app exactly as a new user has it: nothing about signing in configured."""
    return make_app(tmp_path, monkeypatch, AUTH_PASSWORD_HASH="", AUTH_PROXY_HEADER="")


def create(client, password=PASSWORD, repeat=None):
    return client.post("/setup", data={"password": password,
                                       "repeat": password if repeat is None else repeat})


def every_private_request(app):
    for rule in app.url_map.iter_rules():
        if rule.endpoint not in PUBLIC:
            path = re.sub(r"<(\w+:)?\w+>", "1", rule.rule)
            for method in rule.methods - {"HEAD", "OPTIONS"}:
                yield method, path


def assert_all_refused(app, client):
    asked = list(every_private_request(app))
    assert len(asked) > 40
    for method, path in asked:
        r = client.open(path, method=method, json={} if method != "GET" else None)
        if path.startswith("/api/"):
            assert r.status_code == 401, (method, path, r.status_code)
        else:
            assert r.status_code in (302, 401), (method, path, r.status_code)
            assert b"holdings" not in r.data.lower()


def test_nothing_is_reachable_before_a_password_exists(new_app):
    c = new_app.test_client()
    assert_all_refused(new_app, c)
    assert c.get("/", follow_redirects=True).request.path == "/setup"
    assert c.get("/api/health").status_code == 200


def test_nothing_is_reachable_signed_out(new_app):
    assert create(new_app.test_client()).status_code == 302
    assert_all_refused(new_app, new_app.test_client())


def test_nothing_is_reachable_past_the_proxy(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, **PROXY_LOGIN)
    c = app.test_client()
    assert c.get("/api/portfolio").status_code == 200
    for value in (None, "", "   "):
        c.environ_base.pop("HTTP_REMOTE_USER", None)
        if value is not None:
            c.environ_base["HTTP_REMOTE_USER"] = value
        assert_all_refused(app, c)
    assert c.get("/login").headers["Location"] == "/"   # no password to fall back on
    assert create(c).headers["Location"] == "/login"
    assert not (tmp_path / ".password_hash").exists()


def test_the_proxy_header_only_counts_from_the_proxy(tmp_path, monkeypatch):
    c = make_app(tmp_path, monkeypatch, AUTH_PROXY_HEADER="Remote-User",
                 ALLOWED_CLIENTS=["192.168.1.10"]).test_client()
    ask = lambda ip: c.get("/api/portfolio", environ_base={"REMOTE_ADDR": ip}).status_code  # noqa: E731
    assert ask("192.168.1.10") == 200
    assert ask("192.168.1.20") == 403


@pytest.mark.parametrize("config", [
    {"ALLOWED_CLIENTS": []},
    {"ALLOWED_CLIENTS": ["0.0.0.0/0"]},
    {"ALLOWED_CLIENTS": ["192.168.1.10", "::/0"]},
    {"ALLOWED_CLIENTS": ["192.168.1.10"], "AUTH_PASSWORD_HASH": "pbkdf2:sha256:600000$a$b"},
])
def test_an_unsafe_proxy_setup_does_not_start(tmp_path, monkeypatch, config):
    with pytest.raises(RuntimeError):
        make_app(tmp_path, monkeypatch, AUTH_PROXY_HEADER="Remote-User", **config)


def test_first_visit_creates_the_password_and_signs_in(new_app, tmp_path):
    c = new_app.test_client()
    page = c.get("/setup")
    assert page.status_code == 200 and b"Create a password" in page.data
    assert create(c).headers["Location"] == "/"
    assert c.get("/api/portfolio").status_code == 200
    saved = tmp_path / ".password_hash"
    assert saved.stat().st_mode & 0o077 == 0
    assert PASSWORD not in saved.read_text()
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("password,repeat", [
    ("short", "short"), ("", ""), (PASSWORD, "something else"), (PASSWORD, "")])
def test_a_poor_password_is_refused(new_app, tmp_path, password, repeat):
    c = new_app.test_client()
    r = create(c, password, repeat)
    assert r.status_code == 400 and b'role="alert"' in r.data
    assert not (tmp_path / ".password_hash").exists()
    assert c.get("/api/portfolio").status_code == 401


def test_the_password_can_only_be_created_once(new_app):
    create(new_app.test_client())
    other = new_app.test_client()
    assert other.get("/setup").headers["Location"] == "/login"
    assert create(other, "another long password").headers["Location"] == "/login"
    assert other.post("/login", data={"password": "another long password"}).status_code == 401
    assert other.post("/login", data={"password": PASSWORD}).status_code == 302
    assert other.get("/api/portfolio").status_code == 200


def test_two_people_creating_it_at_once_cannot_both_win(new_app, tmp_path, monkeypatch):
    from app import security
    slow = security.hash_password

    def beaten(password):   # someone else finishes while this one is being hashed
        security._create_private(str(tmp_path / ".password_hash"), slow(PASSWORD))
        return slow(password)
    monkeypatch.setattr(security, "hash_password", beaten)
    c = new_app.test_client()
    assert create(c, "the slower password").headers["Location"] == "/login"
    assert c.get("/api/portfolio").status_code == 401
    assert c.post("/login", data={"password": PASSWORD}).status_code == 302


def test_another_worker_and_a_restart_know_the_password(new_app, tmp_path, monkeypatch):
    worker = make_app(tmp_path, monkeypatch, AUTH_PASSWORD_HASH="", AUTH_PROXY_HEADER="")
    create(new_app.test_client())
    for app in (worker, make_app(tmp_path, monkeypatch, AUTH_PASSWORD_HASH="",
                                 AUTH_PROXY_HEADER="")):
        c = app.test_client()
        assert c.get("/setup").headers["Location"] == "/login"
        assert c.post("/login", data={"password": PASSWORD}).status_code == 302
        assert c.get("/api/portfolio").status_code == 200


def test_reset_signs_everyone_out(new_app, tmp_path, monkeypatch, capsys):
    from app import security
    from config import Config
    c = new_app.test_client()
    create(c)
    monkeypatch.setattr(Config, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(Config, "AUTH_PASSWORD_HASH", "")
    assert security._cli(["reset-password"]) == 0
    assert "whoever opens it first" in capsys.readouterr().out
    assert c.get("/api/portfolio").status_code == 401
    create(new_app.test_client(), "a different password")
    assert c.get("/api/portfolio").status_code == 401   # the old session stays dead
    assert security._cli(["reset-password"]) == 0 and security._cli(["reset-password"]) == 0


@pytest.mark.parametrize("damage", ["", "not a hash", "pbkdf2:sha256:1000$only-two"])
def test_a_damaged_password_file_locks_the_door(new_app, tmp_path, damage):
    (tmp_path / ".password_hash").write_text(damage)
    new_app.config["PROPAGATE_EXCEPTIONS"] = False
    c = new_app.test_client()
    assert c.get("/api/portfolio").status_code == 500
    assert create(c).status_code == 500
    assert (tmp_path / ".password_hash").read_text() == damage


def test_another_website_cannot_create_the_password(new_app, tmp_path):
    data = {"password": PASSWORD, "repeat": PASSWORD}
    c = new_app.test_client()
    assert c.post("/setup", data=data, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/setup", data=data, headers={"Host": "evil.example"}).status_code == 400
    assert not (tmp_path / ".password_hash").exists()


def test_sign_out_is_offered_only_for_our_own_login(new_app, tmp_path, monkeypatch):
    c = new_app.test_client()
    create(c)
    assert b'action="/logout"' in c.get("/").data
    proxied = make_app(tmp_path, monkeypatch, **PROXY_LOGIN).test_client()
    assert b'action="/logout"' not in proxied.get("/").data
