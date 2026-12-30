"""The Connections panel: keys go in, are tried first, and never come back out."""
import json
import re

import pytest

from app.services import t212
from tests.conftest import add_holding

KEY, SECRET = "k-3f9a1c77", "s-81be02d4"
KEYS = {"key": KEY, "secret": SECRET}


@pytest.fixture
def broker(monkeypatch):
    """Trading 212 with two real accounts and a practice one, by key."""
    class Broker:
        def __init__(self):
            self.accounts = {
                "isa": {"env": "live", "id": 111, "tickers": ["ARCC_US_EQ", "MAIN_US_EQ", "OBDC_US_EQ"]},
                "invest": {"env": "live", "id": 222, "tickers": ["UKWl_EQ"]},
                "practice": {"env": "demo", "id": 333, "tickers": ["NVDA_US_EQ"]},
            }
            self.use, self.asked, self.fail, self.currency = "isa", [], None, "GBP"

        def request(self, client, url, params=None):
            self.asked.append(url)
            if self.fail:
                raise self.fail
            account = self.accounts[self.use]
            if client.env != account["env"]:
                raise t212.T212AuthError("rejected")
            if url.endswith("/account/summary"):
                return {"id": account["id"], "currency": self.currency, "totalValue": 1234.5,
                        "cash": {"availableToTrade": 10}}, {}
            if url.endswith("/positions"):
                return [{"instrument": {"ticker": t}, "quantity": 1} for t in account["tickers"]], {}
            return {"items": []}, {}
    b = Broker()
    monkeypatch.setattr(t212.T212Client, "_request_json",
                        lambda client, url, params=None: b.request(client, url, params))
    return b


def put(client, sid, **body):
    return client.put(f"/api/connections/{sid}", json=body or KEYS)


def rows(client):
    return {r["id"]: r for r in client.get("/api/connections").get_json()["data"]}


def test_connect_sync_and_remove(client, broker, tmp_path):
    assert {r["state"] for r in rows(client).values()} == {"off"}
    assert b'id="sync-t212-btn" hidden' in client.get("/").data
    r = put(client, "t212-isa").get_json()["data"]
    assert r == {"saved": True, "checked": True, "holdings": 3, "total_value": 1234.5, "practice": False}
    assert rows(client)["t212-isa"]["state"] == "saved"
    assert b'id="sync-t212-btn">' in client.get("/").data
    synced = client.post("/api/sync/t212").get_json()["data"]
    assert [a["account_type"] for a in synced["accounts"]] == ["ISA"]
    assert (tmp_path / ".connections.json").stat().st_mode & 0o077 == 0
    assert client.delete("/api/connections/t212-isa").status_code == 200
    assert KEY not in (tmp_path / ".connections.json").read_text()
    assert client.post("/api/sync/t212").status_code == 400
    assert client.delete("/api/connections/t212-isa").status_code == 404


def test_a_saved_key_is_never_sent_back(client, broker, tmp_path, caplog):
    replies = [put(client, "t212-isa").get_data(as_text=True)]
    for rule in client.application.url_map.iter_rules():
        if "GET" in rule.methods and "<" not in rule.rule:
            replies.append(client.get(rule.rule).get_data(as_text=True))
    broker.fail = t212.T212AuthError("no")
    replies += [put(client, "t212-gia").get_data(as_text=True), client.post("/api/sync/t212").get_data(as_text=True)]
    for text in (*replies, caplog.text):
        assert KEY not in text and SECRET not in text
    for db in tmp_path.glob("*.db*"):
        assert KEY.encode() not in db.read_bytes()


def test_a_restore_leaves_the_connections_alone(client, broker):
    backup = client.get("/api/backup").get_json()
    put(client, "t212-isa")
    assert client.post("/api/restore", json=backup).status_code == 200
    assert rows(client)["t212-isa"]["state"] == "saved"


def test_swapped_keys_are_noticed(client, broker):
    for t in ("ARCC", "MAIN", "OBDC"):
        add_holding(client, t, account_type="ISA")
    add_holding(client, "UKW.L", account_type="GIA")
    r = put(client, "t212-gia").get_json()["data"]              # the ISA's key as Invest
    assert (r["saved"], r["looks_like"], r["matches"]) == (False, "t212-isa", 3)
    assert rows(client)["t212-gia"]["state"] == "off"
    assert put(client, "t212-isa").get_json()["data"]["saved"]
    broker.use = "invest"
    assert put(client, "t212-gia", key="k2", secret="s2").get_json()["data"]["saved"]
    r = put(client, "t212-isa", key="k2x", secret="s2").get_json()
    assert not r["success"] and "already connected as Trading 212 Invest" in r["error"]


def test_a_suspicious_key_can_be_kept(client, broker):
    add_holding(client, "ARCC", account_type="ISA")
    assert not put(client, "t212-gia").get_json()["data"]["saved"]
    assert put(client, "t212-gia", **KEYS, confirm=True).get_json()["data"]["saved"]


def test_a_share_held_in_both_accounts_proves_nothing(client, broker):
    for kind in ("ISA", "GIA"):
        add_holding(client, "ARCC", account_type=kind)
    assert put(client, "t212-gia").get_json()["data"]["saved"]


def test_the_same_account_cannot_be_connected_twice(client, broker):
    put(client, "t212-isa")
    for body in (KEYS, {"key": "another", "secret": "pair"}):   # same key; new key, same account
        r = put(client, "t212-gia", **body)
        assert r.status_code == 400 and "already connected" in r.get_json()["error"]


def test_a_practice_key_is_recognised_and_used_there(client, broker):
    broker.use = "practice"
    assert put(client, "t212-gia").get_json()["data"]["practice"] is True
    assert rows(client)["t212-gia"]["practice"] is True
    broker.asked.clear()
    assert client.post("/api/sync/t212").status_code == 200
    assert broker.asked and all(u.startswith("https://demo.") for u in broker.asked)


@pytest.mark.parametrize("failure,status", [
    (t212.T212AuthError("x"), 400), (t212.T212PermissionError("needs Portfolio"), 400),
    (t212.T212ConnectionError("unreachable"), 400), (t212.T212RateLimitError("slow down"), 429)])
def test_a_key_that_fails_is_not_saved(client, broker, failure, status):
    broker.fail = failure
    r = put(client, "t212-isa")
    assert r.status_code == status and not r.get_json()["success"]   # never 401: that means our login
    assert rows(client)["t212-isa"]["state"] == "off"


def test_an_account_in_another_currency_is_refused(client, broker):
    broker.currency = "EUR"
    assert "only GBP accounts" in put(client, "t212-isa").get_json()["error"]


def test_a_replacement_that_fails_keeps_the_old_key(client, broker, tmp_path):
    put(client, "t212-isa")
    broker.fail = t212.T212AuthError("x")
    put(client, "t212-isa", key="wrong", secret="wrong")
    assert json.loads((tmp_path / ".connections.json").read_text())["t212-isa"]["key"] == KEY


@pytest.mark.parametrize("body", [
    {}, {"key": KEY}, {"key": "", "secret": SECRET}, {"key": None, "secret": SECRET},
    {"key": ["x"], "secret": SECRET}, {"key": "a b", "secret": SECRET},
    {"key": "a\r\nX-Evil: 1", "secret": SECRET}, {"key": "k\u00e9y", "secret": SECRET},
    {"key": "x" * 5000, "secret": SECRET}])
def test_bad_input_is_refused_before_anything_is_sent(client, broker, body):
    r = client.put("/api/connections/t212-isa", json=body)
    assert r.status_code == 400 and not broker.asked
    assert client.put("/api/connections/nope", json=KEYS).status_code == 404


def test_the_environment_wins_and_is_not_editable(client, broker):
    put(client, "t212-isa")
    client.application.config.update(T212_API_KEY="env", T212_API_SECRET="env", T212_ACCOUNT_TYPE="ISA")
    assert rows(client)["t212-isa"]["state"] == "server"     # the first key is the ISA's here
    assert rows(client)["t212-gia"]["state"] == "off"
    assert put(client, "t212-isa").status_code == 409
    with client.application.app_context():
        assert [(a.account_type, a.api_key) for a in t212._key_pairs()] == [("ISA", "env")]


def test_the_wait_between_checking_and_syncing_is_ours(monkeypatch):
    waits, replies = [], [t212.T212RateLimitError("x", retry_after=4), ({"id": 1}, {})]
    monkeypatch.setattr(t212, "_sleep", waits.append)

    def request(self, url, params=None):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply
    monkeypatch.setattr(t212.T212Client, "_request_json", request)
    assert t212.T212Client("k", "s", "live").get_account_summary() == {"id": 1} and waits == [4]
    replies[:] = [t212.T212RateLimitError("x", retry_after=60)]
    with pytest.raises(t212.T212RateLimitError):
        t212.T212Client("k", "s", "live").get_account_summary()


# --- AI services ---------------------------------------------------------------------

@pytest.fixture
def replies(monkeypatch):
    """What the next check of an AI service gets back; `asked` records the requests."""
    from app.services.ai_providers import http
    box = {"reply": {"models": [{"name": "llama3.3"}]}, "asked": []}

    def request_json(method, url, headers, body=None, *, timeout=5):
        box["asked"].append((url, headers))
        if isinstance(box["reply"], Exception):
            raise box["reply"]
        return box["reply"]
    monkeypatch.setattr(http, "request_json", request_json)
    return box


@pytest.mark.parametrize("sid,body,sent,checked", [
    ("gemini", {"key": KEY}, {"x-goog-api-key": KEY}, True),
    ("lumo", {"key": KEY}, {"Authorization": f"Bearer {KEY}"}, False),
    ("ollama", {"url": "http://192.168.1.31:11434"}, {}, True),
    ("ollama", {"url": "http://192.168.1.32:11434", "key": KEY}, {"Authorization": f"Bearer {KEY}"}, True)])
def test_connecting_an_ai_turns_on_the_ask_tab(client, replies, sid, body, sent, checked):
    assert client.get("/api/ai").get_json()["data"]["configured"] is False
    assert put(client, sid, **body).get_json()["data"] == {"saved": True, "checked": checked}
    assert replies["asked"][0][1] == sent
    ai = client.get("/api/ai").get_json()["data"]
    assert ai["configured"] and {m["provider"] for m in ai["models"]} == {sid}
    client.delete(f"/api/connections/{sid}")
    assert client.get("/api/ai").get_json()["data"]["configured"] is False


@pytest.mark.parametrize("sid,body", [("gemini", {"key": KEY}), ("lumo", {"key": KEY}),
                                      ("ollama", {"url": "http://192.168.1.33:11434"})])
def test_a_refused_ai_key_is_not_saved(client, replies, sid, body):
    from app.services.ai_providers import Refused, Unreachable
    for failure in (Refused(401, {"error": {"message": f"bad key {KEY}"}}), Unreachable("x")):
        replies["reply"] = failure
        r = put(client, sid, **body)
        assert r.status_code == 400 and KEY not in r.get_data(as_text=True)
    assert rows(client)[sid]["state"] == "off"


def test_claude_is_checked_with_a_free_request(client, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    asked = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): ...

        def do_GET(self):
            asked.append(self.path.split("?")[0])
            good = KEY in (self.headers["Authorization"] or self.headers["x-api-key"])
            body = json.dumps({"data": [], "has_more": False} if good else {
                "type": "error", "error": {"type": "authentication_error", "message": "no"}}).encode()
            self.send_response(200 if good else 401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    try:
        assert "rejected the API key" in put(client, "claude", key="wrong").get_json()["error"]
        assert put(client, "claude", key=KEY).get_json()["data"] == {"saved": True, "checked": True}
        assert set(asked) == {"/v1/models"}
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x", "192.168.1.30", "http://"])
def test_an_ollama_address_must_be_one(client, replies, url):
    assert put(client, "ollama", url=url).status_code == 400 and not replies["asked"]


def test_a_saved_ollama_key_never_goes_to_an_address_from_the_environment(client, replies):
    put(client, "ollama", url="http://192.168.1.34:11434", key=KEY)
    client.application.config["OLLAMA_URL"] = "http://192.168.1.99:11434"
    replies["asked"].clear()
    client.get("/api/ai")
    assert replies["asked"] == [("http://192.168.1.99:11434/api/tags", {})]


def test_a_damaged_file_is_no_connection_not_a_crash(client, broker, tmp_path):
    for damage in ("", "[]", "{not json", '{"t212-isa": 5}'):
        (tmp_path / ".connections.json").write_text(damage)
        assert rows(client)["t212-isa"]["state"] == "off"
        assert client.get("/").status_code == 200
    assert put(client, "t212-isa").get_json()["data"]["saved"]
    assert not list(tmp_path.glob("*.tmp"))


def test_two_saves_at_once_keep_both(client, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from app.services import connections
    app = client.application

    def save(sid):
        with app.app_context():
            for _ in range(20):
                connections.save(sid, {"key": sid})
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(save, ["t212-gia", "t212-isa", "claude", "gemini"]))
    assert set(json.loads((tmp_path / ".connections.json").read_text())) == {
        "t212-gia", "t212-isa", "claude", "gemini"}


def test_the_panel_knows_every_service():
    from app.services.connections import SERVICES
    with open("app/static/js/connections.js") as f:
        script = f.read()
    assert set(re.findall(r'^      "?([\w-]+)"?: \{ name:', script, re.M)) == set(SERVICES)
