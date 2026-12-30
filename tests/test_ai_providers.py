"""Gemini, Lumo and Ollama: what each is sent, how its streamed reply is read, and how
it fails. Each is a stand-in server that speaks the service's published format; the
Claude tests, and what all four share, are in test_ai.py."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import repository as repo
from app.services import ai, ai_providers
from app.services.ai_providers import base, gemini, http, lumo, ollama
from tests.test_ai import ask, tables
from tests.test_review_2026_12 import add, ok

KEYS = {"GEMINI_API_KEY": "gem-key-not-real", "LUMO_API_KEY": "lumo-key-not-real"}


class Server:
    """Answers each POST with the next queued reply: a list of lines to stream, or
    (status, JSON) for an error. `...` in a list waits until `gate` is set."""

    def __init__(self):
        self.requests, self.replies, self.routes = [], [], {}
        self.gate, self.dropped = threading.Event(), threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a): ...

            def json(self, status, data):
                payload = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self.json(*fake.routes.get(self.path, (404, {"error": "no"})))

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path in fake.routes:
                    return self.json(*fake.routes[self.path])
                fake.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                reply = fake.replies.pop(0)
                if isinstance(reply, tuple):
                    return self.json(*reply)
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    for line in reply:
                        if line is ...:
                            while not fake.gate.wait(0.02):
                                self.chunk("\n")
                            continue
                        self.chunk(line + "\n")
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    fake.dropped.set()
                    self.close_connection = True

            def chunk(self, text):
                data = text.encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        threading.Thread(target=self.http.serve_forever, args=(0.01,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}"


@pytest.fixture
def server(live, monkeypatch):
    fake = Server()
    monkeypatch.setattr(gemini, "BASE_URL", fake.url)
    monkeypatch.setattr(lumo, "BASE_URL", fake.url + "/v1")
    monkeypatch.setattr(ollama, "_listed", {})
    monkeypatch.setattr(ai.news_service, "get_feed", lambda t, **k: {"items": [], "stale": False})
    add(live, notes="long-term income")
    yield fake
    fake.gate.set()
    fake.http.shutdown()


@pytest.fixture
def google(live, server):
    live.application.config.update(KEYS, SECRET_KEY="flask-secret")
    return server


@pytest.fixture
def home(live, server):
    """An Ollama server with two models."""
    live.application.config["OLLAMA_URL"] = server.url
    server.routes["/api/tags"] = (200, {"models": [
        {"name": "llama3.3:70b"}, {"name": "nomic-embed-text:latest"}, {"name": "gpt-oss:120b-cloud"}]})
    server.routes["/api/show"] = (200, {"model_info": {
        "general.architecture": "llama", "llama.context_length": 131072}})
    return server


def sse(*events):
    return [line for e in events for line in (f"data: {json.dumps(e)}", "")] + ["data: [DONE]", ""]


# --------------------------------------------------------------------------- #
# Gemini
# --------------------------------------------------------------------------- #

CHIPS = '<style>.c{color:red}</style><a class="c" href="https://www.google.com/search?q=ARCC">ARCC</a>'
GEMINI_USAGE = {"total_input_tokens": 3000, "total_cached_tokens": 1000, "total_output_tokens": 200,
                "total_thought_tokens": 300}


def step(index, start, *deltas):
    yield {"event_type": "step.start", "index": index, "step": start}
    for d in deltas:
        yield {"event_type": "step.delta", "index": index, "delta": d}
    yield {"event_type": "step.stop", "index": index}


def gemini_reply(*steps, status="completed"):
    return ["event: interaction.created", *sse(
        {"event_type": "interaction.created", "interaction": {"id": "v1_x", "status": "in_progress"}},
        *(e for s in steps for e in s),
        {"event_type": "interaction.completed", "interaction": {"status": status, "usage": GEMINI_USAGE}})]


def words(index, *pieces, notes=()):
    return step(index, {"type": "model_output"}, *({"type": "text", "text": p} for p in pieces),
                *([{"type": "text_annotation_delta", "annotations": list(notes)}] if notes else []))


def cite(url, end):
    return {"type": "url_citation", "url": url, "title": "Site", "start_index": 0, "end_index": end}


def test_gemini_answers_and_the_whole_conversation_goes_back(live, google):
    thought = step(0, {"type": "thought", "signature": ""},
                   {"type": "thought_signature", "signature": "SIG-1"})
    google.replies = [gemini_reply(thought, words(1, "Mostly ", "fine.")), gemini_reply(words(0, "Yes."))]
    events = ask(live, model="gemini:gemini-4-carbon", web=False)
    assert "".join(e["text"] for e in events if e["type"] == "text") == "Mostly fine."
    done = events[-1]
    assert done["message"]["text"] == "Mostly fine." and done["chat"]["model"] == "gemini:gemini-4-carbon"
    # 2,000 new and 1,000 cached tokens in; 500 out, as reasoning is charged as output.
    assert done["message"]["cost_usd"] == pytest.approx((2000 * 4 + 1000 * .2 + 500 * 20) / 1e6)
    ask(live, "Sure?", chat_id=done["chat"]["id"])
    first, second = google.requests
    assert first["path"].startswith("/v1beta/interactions") and first["headers"]["x-goog-api-key"] == KEYS["GEMINI_API_KEY"]
    assert first["body"]["store"] is False  # or Google would keep the chat
    assert "tools" not in first["body"] and first["body"]["system_instruction"] == ai.SYSTEM_PROMPT
    asked = first["body"]["input"][0]
    assert asked["type"] == "user_input" and '"ticker":"AAA"' in asked["content"][0]["text"]
    assert second["body"]["input"][:3] == [
        asked, {"type": "thought", "signature": "SIG-1"},
        {"type": "model_output", "content": [{"type": "text", "text": "Mostly fine."}]}]
    assert second["body"]["input"][3]["content"] == [{"type": "text", "text": "Sure?"}]


def test_gemini_searches_with_sources_and_googles_links(live, google):
    text = "It pays £1.92 a share. Debt rose."
    call = step(0, {"type": "google_search_call", "id": "s1", "arguments": {}},
                {"type": "google_search_call", "arguments": {"queries": ["ARCC"]}, "signature": "S2"})
    result = step(1, {"type": "google_search_result", "call_id": "s1", "result": []},
                  {"type": "google_search_result", "result": [{"search_suggestions": CHIPS}], "signature": "S3"})
    # The first position is in bytes ("£" is two); the second falls inside "rose".
    google.replies = [gemini_reply(call, result, words(2, text, notes=[
        cite("https://a.example/1", len("It pays £1.92 a share".encode())),
        cite("https://b.example/2", len(text.encode()) - 3)]))]
    events = ask(live, model="gemini:gemini-helium")
    assert google.requests[0]["body"]["tools"] == [{"type": "google_search"}]
    assert {"type": "status", "text": "Searching the web"} in events
    m = events[-1]["message"]
    assert m["text"] == "It pays £1.92 a share[^1]. Debt rose[^2]."
    assert [s["url"] for s in m["sources"]] == ["https://a.example/1", "https://b.example/2"]
    # Google's HTML is served on its own, with no scripts and no access to this site.
    r = live.get(f"/api/ai/suggestions/{m['suggestions']}")
    policy = r.headers["Content-Security-Policy"]
    assert CHIPS in r.get_data(as_text=True) and r.mimetype == "text/html"
    assert "default-src 'none'" in policy and "script" not in policy and "allow-same-origin" not in policy
    assert "sandbox allow-popups" in policy and r.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert live.get("/api/ai/suggestions/999").status_code == 404
    assert "suggestions" not in json.dumps([e for e in events if e["type"] == "text"])


@pytest.mark.parametrize("signatures, kept", [(["A", "B"], "AB"), (["WHOLE", "WHOLE"], "WHOLE")])
def test_gemini_signatures_in_pieces_or_repeated(signatures, kept):
    made = {"type": "thought"}
    for s in signatures:
        gemini._add(made, {"type": "thought_signature", "signature": s})
    assert made["signature"] == kept


# --------------------------------------------------------------------------- #
# Lumo
# --------------------------------------------------------------------------- #

def delta(text=None, stop=None, **more):
    return {"object": "chat.completion.chunk", "choices": [
        {"index": 0, "delta": {**({"content": text} if text else {}), **more}, "finish_reason": stop}]}


LUMO_USAGE = {"choices": [], "usage": {"prompt_tokens": 2000, "completion_tokens": 400}}


def test_lumo_answers_with_its_search_pages(live, google):
    found = {"results": [{"title": "Results", "url": "https://a.example/1", "description": "x"},
                         {"title": "Same again", "url": "https://a.example/1"}, {"title": "no address"}]}
    google.replies = [[": queued", *sse(
        delta("Let me think", target="reasoning"),
        {"object": "chat.tool_call", "tool_call": {"id": "c1", "name": "web_search", "arguments": "{}"}},
        {"object": "chat.tool_result", "tool_result": {"call_id": "c1", "content": json.dumps(found)}},
        {"object": "lumo.something_new", "x": 1},
        delta("Up "), delta("2%."), delta(stop="stop"), LUMO_USAGE)], sse(delta("Yes."), delta(stop="stop"))]
    events = ask(live, model="lumo:lumo-max")
    m = events[-1]["message"]
    assert m["text"] == "Up 2%." and [s["url"] for s in m["sources"]] == ["https://a.example/1"]
    assert m["cost_credits"] == pytest.approx((2000 * 1.5 + 400 * 5) / 1e6) and "cost_usd" not in m
    chat = events[-1]["chat"]["id"]
    assert "cost_credits" not in ask(live, "Sure?", chat_id=chat)[-1]["message"]  # no count was sent
    first, second = google.requests
    assert first["path"] == "/v1/chat/completions" and first["headers"]["Authorization"] == "Bearer " + KEYS["LUMO_API_KEY"]
    assert first["body"]["tools"] == [{"name": "web_search"}]
    roles = [(x["role"], x["content"]) for x in second["body"]["messages"]]
    assert [r for r, _ in roles] == ["system", "user", "assistant", "user"]
    assert "link to it" in roles[0][1] and '"ticker":"AAA"' in roles[1][1] and "What stands out?" in roles[1][1]
    assert roles[2][1] == "Up 2%." and roles[3][1] == "Sure?"


def streamed(events):
    return "".join(e["text"] for e in events if e["type"] == "text")


def test_what_follows_a_search_is_a_new_paragraph(live, google):
    """Lumo's first real answer said "…giving my view.# Review": the heading was lost."""
    call = {"object": "chat.tool_call", "tool_call": {"id": "c", "name": "web_search", "arguments": "{}"}}
    google.replies = [sse(call, delta("Let me "), delta("look."), call, call, delta("# Rev"), delta("iew"),
                          delta(stop="stop"))]
    events = ask(live, model="lumo:lumo-lite")
    assert streamed(events) == events[-1]["message"]["text"] == "Let me look.\n\n# Review"
    search = step(1, {"type": "google_search_call", "id": "s1", "arguments": {}})
    google.replies = [gemini_reply(words(0, "Let me ", "look."), search, words(2, "# Review"))]
    events = ask(live, model="gemini:gemini-helium")
    assert streamed(events) == events[-1]["message"]["text"] == "Let me look.\n\n# Review"


def test_lumo_is_asked_again_without_the_optional_settings(live, google):
    google.replies = [(400, {"error": {"message": "reasoning_effort not supported"}}),
                      sse(delta("Fine."), delta(stop="stop"))]
    assert ask(live, model="lumo:lumo-lite")[-1]["message"]["text"] == "Fine."
    first, second = (r["body"] for r in google.requests)
    assert "reasoning_effort" in first and "reasoning_effort" not in second and "stream_options" not in second


# --------------------------------------------------------------------------- #
# Ollama
# --------------------------------------------------------------------------- #

def chat_lines(*pieces, reason="stop"):
    return [*(json.dumps({"message": {"role": "assistant", **p}, "done": False}) for p in pieces),
            json.dumps({"message": {"content": ""}, "done": True, "done_reason": reason,
                        "prompt_eval_count": 9000, "eval_count": 50})]


def test_ollama_lists_its_models_and_answers(live, home):
    models = ok(live.get("/api/ai"))["models"]
    assert [(m["id"], m["web"], m["sent_to"]) for m in models] == [
        ("ollama:llama3.3:70b", False, ""), ("ollama:gpt-oss:120b-cloud", False, "Ollama's cloud")]
    home.replies = [chat_lines({"thinking": "hmm"}, {"content": "Mostly "}, {"content": "fine."})]
    done = ask(live, model="ollama:llama3.3:70b", web=True)[-1]
    assert done["message"]["text"] == "Mostly fine." and done["chat"]["web"] is False
    assert not {"cost_usd", "cost_credits"} & set(done["message"])
    body = home.requests[0]["body"]
    assert body["model"] == "llama3.3:70b" and body["messages"][0]["role"] == "system"
    assert '"ticker":"AAA"' in body["messages"][1]["content"] and "tools" not in body
    assert body["options"] == {"num_ctx": 16384}  # its own default could drop half the figures


def test_ollama_is_given_room_or_refuses(live, home):
    with live.application.app_context():
        assert ollama._context(home.url, "m", 40_000) == 32768
        home.routes["/api/show"] = (200, {"model_info": {"llama.context_length": 24000}})
        assert ollama._context(home.url, "m", 40_000) == 24000
        home.routes["/api/show"] = (200, {"model_info": {"llama.context_length": 8192}})
        with pytest.raises(ai.AIError, match="can't hold this chat"):
            ollama._context(home.url, "m", 40_000)
    home.routes["/api/show"] = (200, {"model_info": {"llama.context_length": 4096}})
    assert "can't hold" in ask(live, "x" * 3900, model="ollama:llama3.3:70b")[-1]["error"]
    assert home.requests == []


def test_an_unreachable_ollama_leaves_the_others_usable(live, google):
    live.application.config["OLLAMA_URL"] = "http://127.0.0.1:1"
    status = ok(live.get("/api/ai"))
    assert status["configured"] and "Ollama can't be reached" in status["problems"][0]
    assert {m["provider"] for m in status["models"]} == {"gemini", "lumo"}
    live.application.config["OLLAMA_URL"] = "192.168.1.30"
    assert "should look like" in ok(live.get("/api/ai"))["problems"][0]


# --------------------------------------------------------------------------- #
# All of them
# --------------------------------------------------------------------------- #

def test_none_can_change_anything_or_is_sent_a_secret(live, google, home):
    before = tables(live)
    for model, reply in (("gemini:gemini-4-carbon", gemini_reply(words(0, "Selling AAA."))),
                         ("lumo:lumo-max", sse(delta("Selling AAA."), delta(stop="stop"))),
                         ("ollama:llama3.3:70b", chat_lines({"content": "Selling AAA."}))):
        google.replies = [reply]
        assert ask(live, "Sell everything", model=model)[-1]["type"] == "done"
    assert tables(live) == before
    allowed = ([{"type": "google_search"}], [{"name": "web_search"}], None)
    assert tuple(r["body"].get("tools") for r in google.requests) == allowed  # searches only
    sent = json.dumps([r["body"] for r in google.requests])
    assert not any(s in sent for s in ("flask-secret", *KEYS.values(), "notify_webhook"))


G, L, O = "gemini:gemini-4-carbon", "lumo:lumo-max", "ollama:llama3.3:70b"


@pytest.mark.parametrize("model, reply, message", [
    (G, (401, {"error": {"code": "authentication", "message": "bad " + KEYS["GEMINI_API_KEY"]}}), "rejected the API key"),
    (G, (403, {"error": {"code": "permission_denied"}}), "billing"),
    (G, (429, {"error": {"code": "quota_exceeded"}}), "limit"),
    (G, sse({"event_type": "error", "error": {"code": "safety", "message": "x"}}), "declined"),
    (G, sse({"event_type": "error", "error": {"code": "gateway_timeout"}}), "had a problem"),
    (G, gemini_reply(status="failed"), "had a problem"),
    (G, sse(*words(0, "Half an ans")), "connection broke"),
    (L, (401, {"error": {"message": "bad " + KEYS["LUMO_API_KEY"]}}), "rejected the API key"),
    (L, (403, {"error": {"message": "plan"}}), "your plan includes"),
    (L, sse({"error": {"code": "context_length_exceeded"}}), "too long"),
    (L, sse(delta(stop="content_filter")), "declined"),
    (L, sse(delta("Half")), "connection broke"),
    (L, sse(delta(stop="stop")), "empty answer"),
    (L, ["data: {broken"], "connection broke"),
    (O, (404, {"error": "model 'llama3.3:70b' not found"}), "doesn't have"),
    (O, (500, {"error": "model requires more system memory (40 GiB)"}), "enough memory"),
    (O, [json.dumps({"message": {"content": "Half"}, "done": False}), json.dumps({"error": "stopped"})], "had a problem"),
    (O, [json.dumps({"message": {"content": "Half"}, "done": False})], "stopped part way"),
])
def test_failures_are_explained_and_leave_nothing_behind(live, google, home, caplog, model, reply, message):
    google.replies = [reply]
    events = ask(live, model=model)
    assert events[-1]["type"] == "error" and message in events[-1]["error"]
    assert ok(live.get("/api/ai"))["chats"] == []
    for key in KEYS.values():
        assert key not in json.dumps(events) and key not in caplog.text


@pytest.mark.parametrize("model, reply", [
    (G, gemini_reply(words(0, "Long"), status="incomplete")),
    (L, sse(delta("Long"), delta(stop="length"))), (O, chat_lines({"content": "Long"}, reason="length"))])
def test_an_answer_cut_short_says_so(live, google, home, model, reply):
    google.replies = [reply]
    assert ask(live, model=model)[-1]["message"]["cut_short"] is True


def test_quiet_models_keep_the_page_connected_and_stop_when_it_closes(live, home, monkeypatch):
    """Ollama can work for minutes without a word, and must stop when nobody is waiting."""
    monkeypatch.setattr(http, "PING_SECONDS", 0.05)
    first = json.dumps({"message": {"content": "Mostly "}, "done": False})

    class Silent(list):
        def __iter__(self):
            yield first
            time.sleep(0.3)     # quiet: nothing at all is sent
            yield ...           # then blank lines until the other end goes away
    home.replies = [Silent()]
    with live.application.test_request_context():
        events = ai.ask("Hi", model=O)
        seen = []
        while len(seen) < 6:
            seen.append(next(events)["type"])
        assert "text" in seen and seen.count("ping") >= 2
        events.close()
        assert repo.list_ai_chats() == []
    assert home.dropped.wait(3)
    assert not any(t.name == "ai-reply" and t.is_alive() for t in threading.enumerate())


def test_closing_wakes_a_reader_that_hears_nothing(live, home, monkeypatch):
    monkeypatch.setattr(http, "PING_SECONDS", 0.05)

    class Mute(list):
        def __iter__(self):
            home.gate.wait(5)
            return iter(())
    home.replies = [Mute()]
    lines = http.post_lines(f"{home.url}/api/chat", {}, {})
    assert next(lines) is None
    lines.close()
    end = time.monotonic() + 2
    while time.monotonic() < end and any(t.name == "ai-reply" and t.is_alive() for t in threading.enumerate()):
        time.sleep(0.01)
    assert not any(t.name == "ai-reply" and t.is_alive() for t in threading.enumerate())


def test_an_endless_answer_is_stopped(live, home, monkeypatch):
    monkeypatch.setattr(http, "PING_SECONDS", 0.02)
    monkeypatch.setattr(http, "_LIMIT_SECONDS", 0.2)
    home.replies = [[...]]
    assert "took too long" in ask(live, model=O)[-1]["error"]


def test_a_chat_stays_with_its_service(live, google):
    google.replies = [sse(delta("Fine."), delta(stop="stop"))] * 2
    chat = ask(live, model=L)[-1]["chat"]["id"]
    ask(live, "Sure?", chat_id=chat, model=G)  # a chat's model can't be changed
    assert [r["path"] for r in google.requests] == ["/v1/chat/completions"] * 2
    live.application.config["LUMO_API_KEY"] = ""
    assert "Lumo, which isn't set up" in ask(live, "Again?", 400, chat_id=chat)
    assert ok(live.get(f"/api/ai/chats/{chat}"))["messages"][1]["text"] == "Fine."  # still readable


def test_the_model_in_the_settings_comes_first(live, google, home):
    live.application.config.update(GEMINI_MODEL="gemini-helium", LUMO_MODEL="lumo-next", OLLAMA_MODEL="gpt-oss:120b-cloud")
    ids = [m["id"] for m in ok(live.get("/api/ai"))["models"]]
    assert ids == ["gemini:gemini-helium", "gemini:gemini-4-carbon", "lumo:lumo-next", "lumo:lumo-max",
                   "lumo:lumo-lite", "ollama:gpt-oss:120b-cloud", "ollama:llama3.3:70b"]


def test_a_chat_from_before_the_other_services_still_opens(live, tmp_path):
    import sqlite3

    from app import db as database
    path = str(tmp_path / "old.db")
    database.init_db(path)
    conn = sqlite3.connect(path)
    conn.executescript("""
        ALTER TABLE ai_chats DROP COLUMN provider;
        INSERT INTO ai_chats(id, title, model, system, web, created_at, updated_at)
            VALUES (1, 'Old', 'claude-opus-5-6', 's', 1, 'x', 'x');
        INSERT INTO ai_messages(chat_id, role, content, created_at) VALUES
            (1, 'user', '[{"type":"text","text":"Hi"}]', 'x'),
            (1, 'assistant', '[{"type":"text","text":"Hello"}]', 'x');""")
    conn.close()
    for _ in range(2):  # safe to run again
        database.init_db(path)
    live.application.config["DB_PATH"] = path
    chat = ok(live.get("/api/ai/chats/1"))
    assert chat["model"] == "anthropic:claude-opus-5-6"
    assert [m["text"] for m in chat["messages"]] == ["Hi", "Hello"]


def test_every_service_has_all_its_parts():
    for name, p in ai_providers.PROVIDERS.items():
        assert p.NAME == name and all(hasattr(p, part) for part in (
            "LABEL", "SENT_TO", "EXTRA_PROMPT", "configured", "models", "converse", "read", "cost", "explain"))
    assert base.PING_SECONDS < 60  # Cloudflare closes a connection after 100 quiet seconds
