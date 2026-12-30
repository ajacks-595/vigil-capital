"""Environment-driven configuration for Vigil Capital.

All runtime knobs come from environment variables so the same image behaves
correctly in Docker (where DB_PATH points at the mounted volume) and locally.
"""
from __future__ import annotations

import os


def _as_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


class Config:
    # --- Networking ---
    HOST: str = os.environ.get("HOST", "0.0.0.0")
    PORT: int = _as_int("PORT", 8765)

    # --- Persistence ---
    # In Docker this is /data/dashboard.db (named volume). Locally it falls back
    # to ./data/dashboard.db so dev data is gitignored and out of the way.
    DB_PATH: str = os.environ.get(
        "DB_PATH",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "dashboard.db"),
    )

    # --- App ---
    BASE_CURRENCY: str = os.environ.get("BASE_CURRENCY", "GBP")
    SECRET_KEY: str = os.environ.get("SECRET_KEY", "vigil-dev-key-change-me")
    LOG_LEVEL: str = os.environ.get("LOG_LEVEL", "INFO").upper()

    # Largest request body accepted (a restore upload is the only big one).
    MAX_CONTENT_LENGTH: int = 16 * 1024 * 1024

    # Minutes between background checks (target/stop alerts and the daily value
    # snapshot) while nobody has the dashboard open. 0 turns them off.
    CHECK_INTERVAL_MINUTES: int = _as_int("CHECK_INTERVAL_MINUTES", 15)

    # SQLite busy timeout (ms) — lets concurrent gunicorn workers wait briefly
    # for a write lock rather than erroring under WAL.
    SQLITE_BUSY_TIMEOUT_MS: int = _as_int("SQLITE_BUSY_TIMEOUT_MS", 5000)

    # --- Security (see app/security.py) ---
    # Signing in is always required. With neither of these set, the first visit asks
    # for a new password. AUTH_PASSWORD_HASH fixes it here instead, from
    # `python -m app.security hash-password`.
    AUTH_PASSWORD_HASH: str = os.environ.get("AUTH_PASSWORD_HASH", "")
    # The header a sign-in proxy (Authentik, Authelia, ...) adds for a signed-in user,
    # used instead of a password. Needs ALLOWED_CLIENTS set to the proxy's address.
    AUTH_PROXY_HEADER: str = os.environ.get("AUTH_PROXY_HEADER", "").strip()
    # Hostnames accepted in the Host header, comma-separated (".example.com"
    # matches subdomains; "*" disables the check). IP addresses and localhost
    # are always accepted.
    ALLOWED_HOSTS: list = [h.strip().lower()
                           for h in os.environ.get("ALLOWED_HOSTS", "").split(",")
                           if h.strip()]
    # Set when served over HTTPS (e.g. behind a TLS proxy/tunnel) so the session
    # cookie is never sent in clear text.
    COOKIE_SECURE: bool = os.environ.get("COOKIE_SECURE", "").strip().lower() in (
        "1", "true", "yes", "on")
    # Number of reverse proxies in front of the app whose X-Forwarded-* headers
    # to trust (client IP for the login lockout). 0 = none.
    PROXY_FIX_HOPS: int = _as_int("PROXY_FIX_HOPS", 0)
    # Client IPs/CIDRs allowed to connect, comma-separated (e.g. your reverse
    # proxy and your own machine). Empty = any client. Checked against the
    # direct peer address, never X-Forwarded-For; loopback is always allowed
    # and /api/health is exempt.
    ALLOWED_CLIENTS: list = [c.strip()
                             for c in os.environ.get("ALLOWED_CLIENTS", "").split(",")
                             if c.strip()]

    # --- Optional read-only Trading 212 sync (see app/services/t212.py) ---
    # Leave API_KEY/API_SECRET unset for zero-config manual mode.
    T212_API_KEY: str = os.environ.get("T212_API_KEY", "").strip()
    T212_API_SECRET: str = os.environ.get("T212_API_SECRET", "").strip()
    T212_ENV: str = os.environ.get("T212_ENV", "demo").strip().lower() or "demo"
    # A key belongs to one account, and the API serves two kinds: Invest and Stocks
    # ISA. This says which kind the key above is for ("GIA" = Invest, or "ISA").
    T212_ACCOUNT_TYPE: str = (
        os.environ.get("T212_ACCOUNT_TYPE", "GIA").strip().upper() or "GIA"
    )
    # A second key, for the Stocks ISA, when the one above is for Invest.
    T212_ISA_API_KEY: str = os.environ.get("T212_ISA_API_KEY", "").strip()
    T212_ISA_API_SECRET: str = os.environ.get("T212_ISA_API_SECRET", "").strip()
    T212_DEFAULT_BOOK: str = (
        os.environ.get("T212_DEFAULT_BOOK", "swing").strip().lower() or "swing"
    )

    # --- Optional AI review (see app/services/ai.py) ---
    # Each of these turns on a service: a key for Claude, Gemini or Lumo (billed per
    # question), or the address of an Ollama server. *_MODEL is offered first.
    ANTHROPIC_API_KEY: str = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    AI_MODEL: str = os.environ.get("AI_MODEL", "").strip()
    GEMINI_API_KEY: str = os.environ.get("GEMINI_API_KEY", "").strip()
    GEMINI_MODEL: str = os.environ.get("GEMINI_MODEL", "").strip()
    LUMO_API_KEY: str = os.environ.get("LUMO_API_KEY", "").strip()
    LUMO_MODEL: str = os.environ.get("LUMO_MODEL", "").strip()
    OLLAMA_URL: str = os.environ.get("OLLAMA_URL", "").strip()
    OLLAMA_API_KEY: str = os.environ.get("OLLAMA_API_KEY", "").strip()
    OLLAMA_MODEL: str = os.environ.get("OLLAMA_MODEL", "").strip()

    @classmethod
    def as_dict(cls) -> dict:
        return {
            k: getattr(cls, k)
            for k in dir(cls)
            if k.isupper() and not k.startswith("_")
        }
