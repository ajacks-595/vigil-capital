"""Smoke test: every parameterless GET route returns a non-5xx status."""
from tests.conftest import add_holding


def test_all_get_routes_non_5xx(client, app):
    add_holding(client, "MAIN")  # give the data routes something to render
    failures = []
    for rule in app.url_map.iter_rules():
        if "GET" not in (rule.methods or set()):
            continue
        if "<" in rule.rule:  # skip parameterised routes
            continue
        resp = client.get(rule.rule)
        if resp.status_code >= 500:
            failures.append((rule.rule, resp.status_code))
    assert not failures, f"5xx from routes: {failures}"


def test_index_page_renders(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Vigil Capital" in resp.data
    # CSP-safe: no inline event handlers in the shell.
    assert b"onclick=" not in resp.data


def test_compose_passes_every_setting():
    """Every env var config.py reads must be forwarded by docker-compose.yml,
    or setting it in .env silently does nothing (as ALLOWED_CLIENTS once did)."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    cfg = (root / "config.py").read_text()
    read = (set(re.findall(r'os\.environ\.get\("([A-Z_]+)"', cfg))
            | set(re.findall(r'_as_int\("([A-Z_]+)"', cfg)))
    compose = (root / "docker-compose.yml").read_text()
    env_block = compose.split("    environment:\n", 1)[1]
    passed = set(re.findall(r"^      ([A-Z_]+):", env_block, re.MULTILINE))
    internal = {"SQLITE_BUSY_TIMEOUT_MS"}  # tuning knob with a safe default
    assert read - passed - internal == set()
