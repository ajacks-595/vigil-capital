"""Connecting to an address the user typed: a webhook, or an Ollama. Real connections to
servers on this machine, so that what is tested is what runs. (From pull request 7.)"""
import shutil
import socket
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.services import net, notify
from app.services.ai_providers import http
from app.services.ai_providers.base import AIError
from tests.test_review_2026_12 import ok


class Server:
    """`seen` is what it was asked; /moved redirects."""

    def __init__(self, address="127.0.0.1", tls=None):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                seen.append((self.command, self.path, body))
                self.send_response(302 if self.path == "/moved" else 200)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            do_GET = do_POST

            def log_message(self, *_):
                pass

        class Listener(ThreadingHTTPServer):
            address_family = socket.AF_INET6 if ":" in address else socket.AF_INET

            def handle_error(self, *_):  # a refused handshake is part of the test
                pass
        self.http = Listener((address, 0), Handler)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls)
            self.http.socket = context.wrap_socket(self.http.socket, server_side=True)
        self.port = self.http.server_port
        threading.Thread(target=self.http.serve_forever, args=(0.02,), daemon=True).start()


@pytest.fixture
def serve(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    running = []

    def start(**options):
        running.append(Server(**options))
        return running[-1]
    yield start
    for server in running:
        server.http.shutdown()
        server.http.server_close()


@pytest.fixture
def names(monkeypatch):
    """Made-up names: {name: [the answer to each lookup, the last one from then on]}.
    `names.tried` is every address a connection was tried to; only local ones are made."""
    class Names(dict):
        tried, asked = [], []
    known, look_up, connect = Names(), socket.getaddrinfo, socket.socket.connect
    known.tried, known.asked = [], []

    def getaddrinfo(host, port, *args, **kwargs):
        known.asked.append(host)
        if host not in known:  # an address, or nothing: no test asks a real name server
            return look_up(host, port, *args, **{**kwargs, "flags": socket.AI_NUMERICHOST})
        answers = known[host]
        ip = answers[min(known.asked.count(host), len(answers)) - 1]
        six = ":" in ip
        return [(socket.AF_INET6 if six else socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 (ip, port, 0, 0) if six else (ip, port))]

    def only_here(self, address):
        known.tried.append(address[0])
        if not address[0].startswith("127.") and address[0] != "::1":
            raise ConnectionRefusedError("not in a test")
        return connect(self, address)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", only_here)
    return known


def ask(url):
    return http.request_json("GET", url, {}, timeout=2)


BLOCKED = ["169.254.169.254", "fe80::1", "::ffff:169.254.169.254", "fd00:ec2::254", "fd00:ec2::23",
           "100.100.100.200"]


@pytest.mark.parametrize("address", BLOCKED)
def test_credentials_of_a_cloud_server_are_out_of_reach(names, address):
    names["name.test"] = [address]
    literal = f"[{address}]" if ":" in address else address
    for host in ("name.test", literal):
        assert notify._post("mattermost", f"http://{host}/x", "hi") == (False, "that address isn't allowed")
        with pytest.raises(AIError, match="isn't allowed"):
            ask(f"http://{host}/x")
        with pytest.raises(AIError, match="isn't allowed"):
            list(http.post_lines(f"http://{host}/x", {}, {}))
    assert names.tried == []


@pytest.mark.parametrize("address", ["10.0.0.5", "fd00:ec3::1", "fd12:3456::5", "100.100.100.100", "100.64.0.7"])
def test_home_and_vpn_addresses_near_them_are_not(names, address):
    names["name.test"] = [address]
    assert "ConnectionError" in notify._post("mattermost", "http://name.test/x", "hi")[1]
    assert names.tried == [address]


def test_a_name_with_one_bad_address_is_refused_whole(monkeypatch):
    found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80)) for ip in ("10.0.0.5", "169.254.169.254")]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: found)
    with pytest.raises(net.BlockedAddress):
        net.connect("name.test", 80, 1)


@pytest.mark.parametrize("send", [lambda url: notify._post("mattermost", url, "hi"),
                                  lambda url: pytest.raises(http.Unreachable, ask, url)])
def test_a_name_is_looked_up_once_and_that_address_used(names, send):
    names["name.test"] = ["10.9.9.9", "169.254.169.254"]  # harmless when checked, then not
    send("http://name.test/x")
    assert names.asked == ["name.test"] and names.tried == ["10.9.9.9"]


@pytest.mark.parametrize("address", ["127.0.0.1", "::1"])
def test_private_addresses_work(serve, address):
    server = serve(address=address)
    url = f"http://{f'[{address}]' if ':' in address else address}:{server.port}"
    assert notify._post("discord", f"{url}/hook?a=1", "hi") == (True, "sent")
    assert ask(f"{url}/api/tags") == {} and list(http.post_lines(f"{url}/chat", {}, {"a": 1})) == ["{}"]
    assert server.seen == [("POST", "/hook?a=1", '{"content": "hi"}'), ("GET", "/api/tags", ""),
                           ("POST", "/chat", '{"a": 1}')]


def test_the_next_address_is_tried_when_one_doesnt_answer(serve, monkeypatch):
    port = serve().port
    found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ("127.0.0.9", "127.0.0.1")]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: found)
    assert notify._post("mattermost", f"http://name.test:{port}/x", "hi") == (True, "sent")


def test_a_redirect_is_a_failure_not_followed(live, serve):
    server = serve()
    ok(live.put("/api/settings", json={"notify_webhook_type": "discord",
                                       "notify_webhook_url": f"http://127.0.0.1:{server.port}/moved"}))
    r = live.post("/api/notify/test", json={})
    assert r.status_code == 400 and "302" in r.get_json()["error"]
    assert [path for _, path, _ in server.seen] == ["/moved"]


def test_errors_do_not_echo_the_url(live, names, caplog):
    names["hooks.test"] = ["10.9.9.9"]
    ok(live.put("/api/settings", json={"notify_webhook_type": "discord",
                                       "notify_webhook_url": "https://hooks.test/abc/SECRET"}))
    r = live.post("/api/notify/test", json={})
    assert r.status_code == 400 and names.tried == ["10.9.9.9"]
    assert "SECRET" not in r.get_data(as_text=True) + caplog.text and "hooks.test" in caplog.text


def test_a_proxy_is_used_and_not_a_way_round(serve, names, monkeypatch):
    proxy = serve()
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.port}")
    names["far.test"] = ["10.9.9.9"]
    assert notify._post("mattermost", "http://far.test/x", "hi") == (True, "sent")
    assert notify._post("mattermost", "http://169.254.169.254/x", "hi")[0] is False
    assert [path for _, path, _ in proxy.seen] == ["http://far.test/x"]


@pytest.mark.parametrize("host", ["[fe80::1%25lo]", "[fe80::1%25nosuch0]", "[fe80::1]", "169%2E254.169.254",
                                  "2852039166", "[fd00:ec2::23]"])
def test_nor_is_another_way_to_write_the_address(serve, names, monkeypatch, host):
    proxy = serve()
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.port}")
    assert notify._post("mattermost", f"http://{host}/x", "hi") == (False, "that address isn't allowed")
    assert proxy.seen == []
    monkeypatch.delenv("http_proxy")
    assert notify._post("mattermost", f"http://{host}/x", "hi")[0] is False
    assert names.tried == []


@pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl to make certificates")
def test_certificates_are_still_checked(serve, names, monkeypatch, tmp_path):
    def certificate(name):
        files = str(tmp_path / f"{name}.pem"), str(tmp_path / f"{name}.key")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                        "-subj", f"/CN={name}", "-addext", f"subjectAltName=DNS:{name}",
                        "-out", files[0], "-keyout", files[1]], check=True, capture_output=True)
        return files
    right, wrong = certificate("good.test"), certificate("other.test")
    for name in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"):  # trust both, so only the name differs
        both = tmp_path / "trusted.pem"
        both.write_text(open(right[0]).read() + open(wrong[0]).read())
        monkeypatch.setenv(name, str(both))
    names["good.test"] = ["127.0.0.1"]
    good, other = (f"https://good.test:{serve(tls=t).port}/x" for t in (right, wrong))
    assert notify._post("mattermost", good, "hi") == (True, "sent") and ask(good) == {}
    assert notify._post("mattermost", other, "hi") == (False, "request failed (SSLError)")
    with pytest.raises(http.Unreachable, match="SSLCertVerificationError"):
        ask(other)


@pytest.mark.parametrize("how", ["panel", "environment"])
def test_the_page_says_why(live, tmp_path, how):
    from app import create_app
    from tests.conftest import PROXY_LOGIN, signed_in
    url = "http://169.254.169.254"
    if how == "panel":
        r = live.put("/api/connections/ollama", json={"url": url})
        assert r.status_code == 400 and r.get_json()["error"] == "That address isn't allowed."
        assert {c["id"]: c["state"] for c in ok(live.get("/api/connections"))}["ollama"] == "off"
    else:
        c = signed_in(create_app({"DB_PATH": str(tmp_path / "e.db"), "OLLAMA_URL": url, **PROXY_LOGIN})).test_client()
        assert ok(c.get("/api/ai"))["problems"] == ["That address isn't allowed."]


@pytest.mark.parametrize("url", ["http://127.0.0.1:{}/admin#", "http://127.0.0.1:{}/admin#x", "http://127.0.0.1:{}/admin?",
                                 "http://127.0.0.1:{}/admin?a=", "http://me:secret@127.0.0.1:{}"])
def test_an_ollama_address_is_only_an_address(live, serve, url):
    """What Vigil adds to it must stay part of the path: after a # it would be dropped."""
    server = serve()
    r = live.put("/api/connections/ollama", json={"url": url.format(server.port)})
    assert r.status_code == 400 and "should look like" in r.get_json()["error"]
    assert "secret" not in r.get_data(as_text=True) and server.seen == []


def test_an_ollama_behind_a_path_still_works(live, serve):
    server = serve()
    r = live.put("/api/connections/ollama", json={"url": f"http://127.0.0.1:{server.port}/ollama/"})
    assert "no models yet" in r.get_json()["error"]  # it answered, with an empty list
    assert [path for _, path, _ in server.seen] == ["/ollama/api/tags"]
