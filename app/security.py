"""Request-level security: Host allow-listing, CSRF protection, and a sign-in that
can't be turned off.

Threat model: a LAN tool that may end up reachable more widely (a tunnel, a
port-forward). Without these, anyone who can reach it — or any web page you
visit, via your browser — could read or wipe the portfolio.

* Host check — blocks DNS rebinding (a malicious page re-pointing its own
  hostname at your LAN IP so the browser treats the API as same-origin). IP
  literals and `localhost` are always allowed; other names must be listed in
  ALLOWED_HOSTS.
* CSRF — browsers send `Sec-Fetch-Site`; state-changing requests from another
  site are refused (the `Origin` header is checked for older browsers).
  Non-browser clients (curl, scripts) send neither and are allowed.
* Client allow-list — optional ALLOWED_CLIENTS (IPs/CIDRs): only those peers
  (plus loopback) may connect, e.g. just the reverse proxy and your desktop.
* Auth — always on, in one of two ways:
  - a password: created on the first visit and kept (hashed) beside the database, or
    fixed with AUTH_PASSWORD_HASH. Session-cookie login with a per-client lockout
    after repeated failures.
  - a sign-in proxy (Authentik, Authelia, ...): AUTH_PROXY_HEADER names the header it
    adds for a signed-in user, and a request without it is refused. ALLOWED_CLIENTS
    must then say where the proxy is, as anyone else could add the header themselves.
"""
from __future__ import annotations

import getpass
import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import sys
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    Flask,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from . import cache

logger = logging.getLogger(__name__)

DEFAULT_SECRET_KEY = "vigil-dev-key-change-me"
PBKDF2_METHOD = "pbkdf2:sha256:600000"  # OWASP 2023 minimum iteration count
MIN_PBKDF2_ITERATIONS = 600_000
MIN_PASSWORD_LENGTH = 10
PASSWORD_FILE = ".password_hash"  # kept beside the database
MAX_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_PUBLIC_ENDPOINTS = {"auth.login", "auth.logout", "auth.setup", "static", "api.health"}
_LOOPBACK = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))

bp = Blueprint("auth", __name__)


# --------------------------------------------------------------------------- #
# Setup
# --------------------------------------------------------------------------- #

def init_security(app: Flask) -> None:
    """Wire the request guard, login routes and session settings into `app`."""
    app.config["_CLIENT_NETWORKS"] = _parse_networks(
        app.config.get("ALLOWED_CLIENTS") or [])
    pw_hash = (app.config.get("AUTH_PASSWORD_HASH") or "").strip()
    header = (app.config.get("AUTH_PROXY_HEADER") or "").strip()
    app.config["AUTH_PASSWORD_HASH"] = pw_hash
    app.config["AUTH_PROXY_HEADER"] = header
    if header:
        _validate_proxy_sign_in(pw_hash, app.config["_CLIENT_NETWORKS"])
    elif pw_hash:
        _validate_hash(pw_hash)
    elif not os.path.exists(_beside_db(app.config["DB_PATH"], PASSWORD_FILE)):
        logger.warning("No password yet: open Vigil Capital now and create one. "
                       "Whoever opens it first chooses it.")
    if app.config.get("SECRET_KEY") in (None, "", DEFAULT_SECRET_KEY):
        # Sessions are signed with SECRET_KEY: the public default would let
        # anyone forge a login. Use a random key persisted on the data
        # volume so every worker (and restart) shares it.
        app.config["SECRET_KEY"] = _persistent_secret(app.config["DB_PATH"])

    app.config.update(
        SESSION_COOKIE_NAME="vigil_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(app.config.get("COOKIE_SECURE")),
        PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
    )

    hops = int(app.config.get("PROXY_FIX_HOPS") or 0)
    # X-Forwarded-For and -Host prove nothing if anyone can connect and send them: a new
    # address with each guess would get round the lockout, a made-up host round
    # ALLOWED_HOSTS. So they count only when ALLOWED_CLIENTS keeps others out.
    app.config["_TRUST_FORWARDED"] = trusted = hops > 0 and bool(app.config["_CLIENT_NETWORKS"])
    if hops > 0:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops,
                                x_host=hops if trusted else 0)
        if not trusted:
            logger.warning(
                "PROXY_FIX_HOPS is set without ALLOWED_CLIENTS, so the forwarded host and "
                "client address aren't trusted, and wrong passwords from everyone behind "
                "the proxy count together. Set ALLOWED_CLIENTS to your proxy's address.")

    app.register_blueprint(bp)
    app.before_request(_guard)
    # "Sign out" is only ours to offer when the session is ours too.
    app.context_processor(lambda: {"can_sign_out": not header})


def _parse_networks(entries: list[str]) -> list:
    """ALLOWED_CLIENTS entries -> ip_network objects. A typo fails startup
    (fail closed) rather than silently allowing or blocking everyone."""
    nets = []
    for entry in entries:
        try:
            nets.append(ipaddress.ip_network(entry.strip(), strict=False))
        except ValueError as exc:
            raise RuntimeError(f"ALLOWED_CLIENTS: invalid IP/CIDR {entry!r}") from exc
    return nets


def _validate_proxy_sign_in(pw_hash: str, networks: list) -> None:
    """The header is only proof of a sign-in if nobody but the proxy can reach us."""
    if pw_hash:
        raise RuntimeError("Set AUTH_PROXY_HEADER or AUTH_PASSWORD_HASH, not both")
    if not networks or any(net.prefixlen == 0 for net in networks):
        raise RuntimeError(
            "AUTH_PROXY_HEADER needs ALLOWED_CLIENTS set to your sign-in proxy's "
            "address: anyone else who can connect could add the header themselves")


def _well_formed(pw_hash: str) -> bool:
    return (pw_hash.count("$") == 2
            and pw_hash.startswith(("pbkdf2:", "scrypt:")))


def _validate_hash(pw_hash: str) -> None:
    """Fail closed on a malformed hash (a typo must not silently disable auth)
    and warn about weak PBKDF2 parameters."""
    invalid = RuntimeError(
        "AUTH_PASSWORD_HASH is not a valid password hash; generate one with "
        "`python -m app.security hash-password`")
    method = pw_hash.split("$", 1)[0]
    # werkzeug returns False (never matches) for a malformed hash rather than
    # raising, which would lock everyone out with no explanation.
    if not _well_formed(pw_hash):
        raise invalid
    try:
        check_password_hash(pw_hash, "")
    except Exception as exc:  # noqa: BLE001 - werkzeug raises ValueError/TypeError
        raise invalid from exc
    if method.startswith("pbkdf2:"):
        parts = method.split(":")
        iterations = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        if iterations < MIN_PBKDF2_ITERATIONS:
            logger.warning("AUTH_PASSWORD_HASH uses %d PBKDF2 iterations "
                           "(< %d recommended); regenerate it.",
                           iterations, MIN_PBKDF2_ITERATIONS)


def _beside_db(db_path: str, name: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), name)


def _create_private(path: str, text: str) -> bool:
    """Write a file only this user can read, unless there already is one. Atomic, so
    two workers (or two people) can't both win: False means someone else did."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        except OSError:  # a filesystem without hard links, as on some network shares
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return False
            with os.fdopen(fd, "w") as f:
                f.write(text)
        return True
    finally:
        os.unlink(tmp)


def _persistent_secret(db_path: str) -> str:
    """Load (or atomically create) a random session key next to the database."""
    path = _beside_db(db_path, ".secret_key")
    if not os.path.exists(path):
        _create_private(path, secrets.token_hex(32))
    with open(path) as f:
        key = f.read().strip()
    if len(key) < 32:
        raise RuntimeError(f"session key file {path} is empty or truncated")
    return key


# --------------------------------------------------------------------------- #
# Per-request guard
# --------------------------------------------------------------------------- #

def _deny(status: int, message: str):
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "data": None, "error": message}), status
    return message, status, {"Content-Type": "text/plain; charset=utf-8"}


def _peer_address() -> str:
    """The direct TCP peer. Behind ProxyFix, remote_addr becomes the
    X-Forwarded-For client, so use the pre-rewrite value: the allow-list must
    not be satisfiable by a forged header."""
    orig = request.environ.get("werkzeug.proxy_fix.orig") or {}
    return orig.get("REMOTE_ADDR") or request.remote_addr or ""


def client_allowed(addr: str, networks: list) -> bool:
    """True if `networks` is empty (no restriction), `addr` is loopback, or
    `addr` falls in one of `networks`."""
    if not networks:
        return True
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in net for net in (*_LOOPBACK, *networks))


def _guard():
    peer = _peer_address()
    if (request.endpoint != "api.health"
            and not client_allowed(peer, current_app.config["_CLIENT_NETWORKS"])):
        logger.warning("refused client %s (not in ALLOWED_CLIENTS)", peer)
        return _deny(403, f"client {peer} is not allowed: add it to ALLOWED_CLIENTS")
    if not host_allowed(request.host, current_app.config.get("ALLOWED_HOSTS") or []):
        return _deny(400, "untrusted Host header: add this hostname to ALLOWED_HOSTS")
    if request.method not in _SAFE_METHODS and not _same_origin():
        return _deny(403, "cross-site request blocked")
    if request.endpoint in _PUBLIC_ENDPOINTS:
        return None
    header = current_app.config["AUTH_PROXY_HEADER"]
    if header:
        if request.headers.get(header, "").strip():
            return None
        logger.warning("refused a request with no %s header", header)
        return _deny(401, "not signed in: open Vigil Capital through your sign-in proxy")
    if _authenticated():
        return None
    if request.path.startswith("/api/"):
        return _deny(401, "login required")
    return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))


def _hostname(host: str) -> str:
    host = (host or "").strip().lower()
    if host.startswith("["):  # [ipv6]:port
        end = host.find("]")
        return host[1:end] if end != -1 else ""
    if host.count(":") == 1:  # name:port or ipv4:port
        host = host.split(":", 1)[0]
    return host.rstrip(".")


def host_allowed(host: str, allowed: list[str]) -> bool:
    """IP literals and localhost always pass (DNS rebinding needs an attacker's
    *hostname*). Other names must match an ALLOWED_HOSTS entry exactly, or end
    with an entry that starts with '.'. An entry of '*' disables the check."""
    if "*" in allowed:
        return True
    name = _hostname(host)
    if not name:
        return False
    if name == "localhost":
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    for entry in allowed:
        if entry.startswith("."):
            if name.endswith(entry) or name == entry[1:]:
                return True
        elif name == entry:
            return True
    return False


def _same_origin() -> bool:
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None:
        # "none" = user-initiated (typed URL/bookmark); "same-site" is refused
        # too, since a sibling subdomain is a different app.
        return site in ("same-origin", "none")
    origin = request.headers.get("Origin")
    if origin is None:
        return True  # not a browser: CSRF is a browser-borne attack
    try:
        return urlsplit(origin).netloc.lower() == request.host.lower()
    except ValueError:
        return False


def _password_hash() -> str:
    """The password's hash, or "" if none has been created yet. Read from the file
    each time, so every worker sees a new or removed password at once. A damaged file
    is an error, never "no password yet"."""
    fixed = current_app.config["AUTH_PASSWORD_HASH"]
    if fixed:
        return fixed
    path = _beside_db(current_app.config["DB_PATH"], PASSWORD_FILE)
    try:
        with open(path) as f:
            saved = f.read().strip()
    except FileNotFoundError:
        return ""
    if not _well_formed(saved):
        raise RuntimeError(f"{path} is damaged; remove it with "
                           "`python -m app.security reset-password`")
    return saved


def _auth_fingerprint(pw_hash: str) -> str:
    """Tied to the hash, so changing the password logs out every existing session."""
    return hashlib.sha256(pw_hash.encode()).hexdigest()[:32]


def _authenticated() -> bool:
    pw_hash = _password_hash()
    return bool(pw_hash) and hmac.compare_digest(
        str(session.get("auth") or ""), _auth_fingerprint(pw_hash))


def _sign_in(pw_hash: str) -> None:
    session.clear()
    session.permanent = True
    session["auth"] = _auth_fingerprint(pw_hash)


def _safe_next(value: str | None) -> str:
    """Only allow local redirect targets (no //host or scheme). Backslashes and
    control characters are refused anywhere: browsers and URL parsers drop tabs
    and newlines, so "/<tab>/evil.example" would become "//evil.example"."""
    if (not value or not value.startswith("/") or value.startswith("//")
            or "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        return "/"
    return value


# --------------------------------------------------------------------------- #
# First visit, login, logout
# --------------------------------------------------------------------------- #

@bp.route("/setup", methods=["GET", "POST"])
def setup():
    """Create the password. Only works while there isn't one."""
    if current_app.config["AUTH_PROXY_HEADER"] or _password_hash():
        return redirect(url_for("auth.login"))
    error, status = None, 200
    if request.method == "POST":
        password = request.form.get("password", "")
        if password != request.form.get("repeat", ""):
            error, status = "The two passwords don't match.", 400
        elif len(password) < MIN_PASSWORD_LENGTH:
            error, status = f"Use at least {MIN_PASSWORD_LENGTH} characters.", 400
        else:
            pw_hash = hash_password(password)
            path = _beside_db(current_app.config["DB_PATH"], PASSWORD_FILE)
            if not _create_private(path, pw_hash):
                return redirect(url_for("auth.login"))  # someone else was first
            logger.warning("password created from %s", request.remote_addr)
            _sign_in(pw_hash)
            return redirect("/")
    return render_template("setup.html", error=error,
                           min_length=MIN_PASSWORD_LENGTH), status


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_app.config["AUTH_PROXY_HEADER"]:
        return redirect("/")
    pw_hash = _password_hash()
    if not pw_hash:
        return redirect(url_for("auth.setup"))
    target = _safe_next(request.values.get("next"))
    error, status = None, 200
    if request.method == "POST":
        client = ((request.remote_addr if current_app.config["_TRUST_FORWARDED"]
                   else _peer_address()) or "unknown")
        key = f"authfail:{client}"
        # Counted before the slow check, so guesses sent together can't slip past.
        attempt = cache.claim_attempt(key, MAX_FAILURES, LOCKOUT_SECONDS)
        if attempt is None:
            error, status = "Too many failed attempts. Try again in 15 minutes.", 429
        elif check_password_hash(pw_hash, request.form.get("password", "")):
            cache.delete(key)
            _sign_in(pw_hash)
            return redirect(target)
        else:
            logger.warning("failed login from %s (%d)", client, attempt)
            error, status = "Incorrect password.", 401
    return render_template("login.html", error=error, next=target), status


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


# --------------------------------------------------------------------------- #
# CLI: python -m app.security hash-password [--stdin] | reset-password
# --------------------------------------------------------------------------- #

def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    return generate_password_hash(password, method=PBKDF2_METHOD)


def _reset_password() -> int:
    from config import Config
    if Config.AUTH_PASSWORD_HASH:
        print("The password is set by AUTH_PASSWORD_HASH: change it there.",
              file=sys.stderr)
        return 1
    try:
        os.unlink(_beside_db(Config.DB_PATH, PASSWORD_FILE))
    except FileNotFoundError:
        print("There is no password to remove.")
    else:
        print("Password removed and everyone signed out. Open Vigil Capital now and "
              "create a new one: whoever opens it first chooses it.")
    return 0


def _cli(argv: list[str]) -> int:
    if argv and argv[0] == "reset-password":
        return _reset_password()
    if not argv or argv[0] != "hash-password":
        print("usage: python -m app.security hash-password [--stdin] | reset-password",
              file=sys.stderr)
        return 2
    if "--stdin" in argv:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("New password: ")
        if getpass.getpass("Repeat password: ") != password:
            print("passwords do not match", file=sys.stderr)
            return 1
    try:
        print(hash_password(password))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
