#!/usr/bin/env python3
"""Field-research helper for the portable `field-research` agent skill.

Memory + verification for collecting objects (companies, plants, shops, ...)
from the web, standard library only.

  * every page the agent reads is stored in SQLite (the agent's context stays small
    and quotes can be checked against the real page text);
  * every fact needs a source URL and an EXACT quote that really occurs in that
    stored page, otherwise it is kept but never counted;
  * an object counts only when all its required fields are confirmed;
  * a contact (phone / e-mail / website) that is the same for several objects is
    SHARED (an operator's switchboard, a parent page). Shared contacts never pass as
    an object's own contact silently: the object keeps being searched for a direct
    contact, and is accepted as "shared" only when the task allows it and the search
    was really tried;
  * the final table is built by `export` from the database, never typed by hand.

Run `fr.py help` for the commands. Output is plain text for the agent.
"""
import argparse
import contextlib
import csv
import hashlib
import http.client
import ipaddress
import socket
import ssl
import struct
import datetime as dt
import html.parser
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import zipfile
try:
    import fcntl
except ImportError:  # not POSIX: tests only
    fcntl = None
from urllib.parse import urljoin, urlsplit
from xml.sax.saxutils import escape


def resolve_agent_cli(name, override="", extra_candidates=()):
    """Find an agent CLI without requiring its virtualenv to be in PATH."""
    candidates = [override, shutil.which(name), os.path.join(os.path.dirname(sys.executable), name)]
    candidates.extend(extra_candidates)
    for candidate in candidates:
        if not candidate:
            continue
        path = os.path.abspath(os.path.expanduser(candidate))
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return os.path.abspath(os.path.expanduser(override)) if override else ""


SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FR_HOME = os.path.expanduser(os.environ.get(
    "FR_HOME", os.path.join(os.environ.get("XDG_DATA_HOME", os.path.join("~", ".local", "share")), "field-research")))
DB = os.path.expanduser(os.environ.get("FR_DB", os.path.join(FR_HOME, "field_research.db")))
EXPORTS = os.path.expanduser(os.environ.get("FR_EXPORTS", os.path.join(FR_HOME, "exports")))
AGENT_BROWSER = os.path.expanduser(os.environ.get("FR_AGENT_BROWSER") or shutil.which("agent-browser") or "")
BROWSER_PATH_FILE = os.path.expanduser(os.environ.get("FR_BROWSER_PATH_FILE", "/etc/hermes/agent-browser-executable-path"))
RUN_DIR = os.environ.get("FR_RUN_DIR", os.path.join(os.path.dirname(DB) or ".", "runs"))
NOTIFY_FILE = os.environ.get("FR_NOTIFY_FILE", os.path.join(os.path.dirname(DB) or ".", "notify.txt"))
HERMES = resolve_agent_cli("hermes", os.environ.get("FR_HERMES", ""), (
    os.path.join(os.path.expanduser(os.environ.get("HERMES_HOME", "~/.hermes")), ".venv", "bin", "hermes"),
    os.path.expanduser("~/.local/bin/hermes"),
    "/opt/hermes/.venv/bin/hermes",
    "/opt/hermes/bin/hermes",
))
OPENCLAW = resolve_agent_cli("openclaw", os.environ.get("FR_OPENCLAW", ""), (
    os.path.expanduser("~/.local/bin/openclaw"),
    os.path.join(os.path.expanduser(os.environ.get("OPENCLAW_HOME", "~/.openclaw")), "bin", "openclaw"),
    "/opt/openclaw/bin/openclaw",
    "/usr/local/bin/openclaw",
))
PLATFORM = os.environ.get("FR_PLATFORM", "auto").strip().lower()
OPENCLAW_AGENT = os.environ.get("FR_OPENCLAW_AGENT", "main").strip()
OPENCLAW_CHANNEL = os.environ.get("FR_NOTIFY_CHANNEL", "").strip()
OPENCLAW_ACCOUNT = os.environ.get("FR_NOTIFY_ACCOUNT", "").strip()
BATCH_DEFAULT = 20
PROXY_FILE = os.environ.get("FR_PROXY_FILE", os.path.join(os.path.dirname(DB) or ".", "proxy.txt"))
PROXY_FALLBACK_HTTP = (403, 451)
GOOGLE_SA_FILE = os.path.expanduser(os.environ.get(
    "FR_GOOGLE_SA_FILE", os.path.join(FR_HOME, "secrets", "google-service-account.json")))
_venv_python = os.path.join(FR_HOME, ".venv", "Scripts" if os.name == "nt" else "bin", "python.exe" if os.name == "nt" else "python3")
VENV_PYTHON = os.path.expanduser(os.environ.get("FR_SHEETS_PYTHON", _venv_python))
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"
SHEET_ID_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]{20,})|^([A-Za-z0-9_-]{30,})$")
CELL_LIMIT = 49000
OUTPUTS = ("xlsx", "csv", "sheets")
VERSION = "3.1.1"
PAGE_LIMIT_DEFAULT = 10
DIRECT_TRIES_DEFAULT = 4
SHOW_CHARS = 5000
MAX_STORED_CHARS = 200_000
CONTACT_FIELDS = ("phone", "email", "website")
CHALLENGE = re.compile(
    r"проверка безопасности|включить javascript|just a moment|checking your browser|verify (?:that )?you are human|"
    r"captcha|подтвердите,? что вы|доступ ограничен|access denied", re.I)
PHONE_RE = re.compile(r"(?:\+7|8)[\s\-(]*\d{3}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}|\(\d{3,5}\)\s*\d{2,3}[\s\-]\d{2}[\s\-]\d{2}")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE_TOKEN_RE = re.compile(
    r"(?<!\d)(?:\+?\d[\s().\-]*){6,15}(?:\s*(?:доб\.?|добавочный|ext\.?)\s*\d{1,6})?(?!\d)", re.I)
CONTACT_LINK = re.compile(r"контакт|свяж|реквизит|о компании|о нас|об организации|структур|филиал|подраздел|"
                          r"contact|about|requisites|branch|kontakt|rekvizit", re.I)


OPEN = []
FETCH_FINAL_URL = ""


DIRECTORY_HOST = re.compile(
    r"spravk|spravinform|sprav\.|kitabi|totadres|orgs\.biz|big-book|book-city|rykovodstvo|catalog|katalog|yell|2gis|zoon|flamp|"
    r"rusprofile|list-org|checko|kontur|bizly|orgpage|pulscen|tiu\.ru|yandex|google|wikipedia|vk\.com|facebook|ok\.ru|hh\.ru|"
    r"youtube|telegram|tatcenter|novostienergetiki|energoseti|lep-snab|b2b|zakupki|goszakup|reestr|e-ecolog|nashagazeta|"
    r"firmika|adresa|infobank|biznes|orgdir|moskva-|cataloxy|spr\.|2gis|maps\.|archive\.org|archive\.ph|archive\.today|webcache|wayback")
DIRECTORY_PATH = re.compile(r"/(?:firms|company_catalog|factory|remont|organi[sz]ations?|org|directory|spravochnik|catalog)/", re.I)


ARCHIVE_URL = re.compile(r"^https?://(?:web\.)?archive\.org/web/(\d{4})(\d{2})(\d{2})\d*[a-z_]*/(https?:/.+)$", re.I)
ARCHIVE_MAX_AGE_DAYS = int(os.environ.get("FR_ARCHIVE_MAX_AGE_DAYS", "1095"))


def unwrap_archive(url):
    """(original url, snapshot date) for a web.archive.org snapshot; (url, None) for anything else."""
    match = ARCHIVE_URL.match(str(url))
    if not match:
        return url, None
    original = match.group(4)
    if original.startswith(("http:/", "https:/")) and "//" not in original[:9]:
        original = original.replace(":/", "://", 1)
    try:
        date = dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        date = None
    return original, date


def ev_host(url):
    """The site an evidence page belongs to: for an archived copy, the site that was archived."""
    return host(unwrap_archive(url)[0])


def archive_stale(url):
    date = unwrap_archive(url)[1]
    return bool(date and (dt.date.today() - date).days > ARCHIVE_MAX_AGE_DAYS)


def is_directory(url):
    """A third-party listing (catalogue, aggregator, social network), never an object's own site."""
    original, snapshot = unwrap_archive(url)
    if original != url:
        return is_directory(original)  # an archived copy of a site is exactly as official as the site
    parts = urlsplit(url if "//" in str(url) else "//" + str(url))
    return bool(DIRECTORY_HOST.search((parts.hostname or "").lower()) or DIRECTORY_PATH.search(parts.path or ""))


def now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def active_platform():
    """The host agent runtime. Explicit configuration wins over auto-detection."""
    if PLATFORM in {"hermes", "openclaw"}:
        return PLATFORM
    if HERMES:
        return "hermes"
    if OPENCLAW:
        return "openclaw"
    return "standalone"


def executable_ready(path):
    return bool(path and os.path.isfile(path) and os.access(path, os.X_OK))


def json_command(name):
    """Read an optional argv-only command override without invoking a shell."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"{name} must be a JSON array of arguments") from error
    if not isinstance(value, list) or not value or not all(isinstance(x, str) and x for x in value):
        raise RuntimeError(f"{name} must be a non-empty JSON array of strings")
    return value


def norm(text):
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).casefold().split())


def digits(text):
    d = re.sub(r"\D", "", str(text or ""))
    return d[-10:] if len(d) >= 10 else d


def host(url):
    h = (urlsplit(url if "//" in str(url) else "//" + str(url)).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def same_site(left, right):
    """Exact host or parent/subdomain. Never collapse unrelated alpha.co.uk and beta.co.uk."""
    left, right = host(left), host(right)
    return bool(left and right and (left == right or left.endswith("." + right) or right.endswith("." + left)))


def source_group(value):
    """Conservative independence bucket: subdomains and multi-label public suffix peers do not corroborate each other."""
    parts = host(value).split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host(value)


def site_key(url):
    return re.sub(r"^https?://(?:www\.)?", "", norm(url)).rstrip("/")


def value_key(field, value):
    if field == "phone":
        return digits(value)
    if field == "website":
        return site_key(value)
    return norm(value)


def connect():
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    conn = sqlite3.connect(DB, timeout=20)
    conn.row_factory = sqlite3.Row
    OPEN.append(conn)
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, text TEXT, target INTEGER, required TEXT, types TEXT,
        page_limit INTEGER, created_at TEXT);
    CREATE TABLE IF NOT EXISTS companies(id INTEGER PRIMARY KEY, task_id INTEGER, name TEXT, norm TEXT, type TEXT, site TEXT,
        status TEXT DEFAULT 'open', drop_reason TEXT, UNIQUE(task_id, norm));
    CREATE TABLE IF NOT EXISTS pages(task_id INTEGER, url TEXT, company_id INTEGER, title TEXT, text TEXT, method TEXT,
        problem TEXT, fetched_at TEXT, PRIMARY KEY(task_id, url));
    CREATE TABLE IF NOT EXISTS facts(id INTEGER PRIMARY KEY, task_id INTEGER, company_id INTEGER, field TEXT, value TEXT,
        url TEXT, quote TEXT, verified INTEGER, note TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS visits(task_id INTEGER, company_id INTEGER, url TEXT, PRIMARY KEY(task_id, company_id, url));
    CREATE TABLE IF NOT EXISTS snapshots(id INTEGER PRIMARY KEY, original_url TEXT, final_url TEXT, title TEXT, text TEXT,
        method TEXT, problem TEXT, fetched_at TEXT, content_sha256 TEXT,
        UNIQUE(original_url, content_sha256, problem));
    CREATE TABLE IF NOT EXISTS activity(id INTEGER PRIMARY KEY, task_id INTEGER, kind TEXT, item_key TEXT,
        cached INTEGER DEFAULT 0, detail TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS entities(id INTEGER PRIMARY KEY, identity_key TEXT UNIQUE, name TEXT, type TEXT, site TEXT,
        operator_id TEXT, identifier TEXT, address TEXT, updated_at TEXT);
    INSERT OR IGNORE INTO visits SELECT task_id, company_id, url FROM pages WHERE company_id IS NOT NULL;
    """)
    legacy_fact_columns = {row[1] for row in conn.execute("PRAGMA table_info(facts)")}
    for table, column, ddl in (("tasks", "accept_shared", "INTEGER DEFAULT 0"),
                               ("tasks", "direct_tries", f"INTEGER DEFAULT {DIRECT_TRIES_DEFAULT}"),
                               ("tasks", "output", "TEXT DEFAULT 'xlsx'"),
                               ("tasks", "sheet_url", "TEXT DEFAULT ''"),
                               ("tasks", "type_targets", "TEXT DEFAULT '{}'"),
                               ("tasks", "entity_mode", "TEXT DEFAULT 'auto'"),
                               ("companies", "settled", "INTEGER DEFAULT 0"),
                               ("companies", "identity_key", "TEXT DEFAULT ''"),
                               ("companies", "operator_id", "TEXT DEFAULT ''"),
                               ("companies", "identifier", "TEXT DEFAULT ''"),
                               ("companies", "address", "TEXT DEFAULT ''"),
                               ("companies", "identity_status", "TEXT DEFAULT 'claimed'"),
                               ("companies", "entity_id", "INTEGER"),
                               ("pages", "snapshot_id", "INTEGER"),
                               ("facts", "snapshot_id", "INTEGER"),
                               ("facts", "fragment", "TEXT DEFAULT ''"),
                               ("facts", "scope", "TEXT DEFAULT ''"),
                               ("facts", "owner", "TEXT DEFAULT ''"),
                               ("facts", "quote_verified", "INTEGER DEFAULT 0"),
                               ("facts", "ownership_verified", "INTEGER DEFAULT 0")):
        if column not in [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    if "quote_verified" not in legacy_fact_columns:
        # Preserve already-published results from pre-3.1 databases. New facts
        # always pass the separate ownership gate; legacy facts are visibly marked.
        conn.execute("UPDATE facts SET quote_verified=verified, ownership_verified=verified, scope='legacy' WHERE verified=1")
    # Upgrade old page rows into immutable, cross-task snapshots. Existing task/page
    # associations stay untouched, so no old evidence is rewritten.
    for page in conn.execute("SELECT rowid,* FROM pages WHERE snapshot_id IS NULL AND text<>''").fetchall():
        digest = hashlib.sha256(page["text"].encode("utf-8")).hexdigest()
        conn.execute("INSERT OR IGNORE INTO snapshots(original_url,final_url,title,text,method,problem,fetched_at,content_sha256) "
                     "VALUES(?,?,?,?,?,?,?,?)", (page["url"], page["url"], page["title"], page["text"], page["method"],
                                                  page["problem"], page["fetched_at"], digest))
        snapshot_id = conn.execute("SELECT id FROM snapshots WHERE original_url=? AND content_sha256=? AND problem=?",
                                   (page["url"], digest, page["problem"])).fetchone()[0]
        conn.execute("UPDATE pages SET snapshot_id=? WHERE rowid=?", (snapshot_id, page["rowid"]))
    conn.execute("UPDATE facts SET snapshot_id=(SELECT p.snapshot_id FROM pages p WHERE p.task_id=facts.task_id "
                 "AND p.url=facts.url) WHERE snapshot_id IS NULL")
    conn.commit()
    return conn


def pages_used(conn, task_id, company_id):
    return conn.execute("SELECT count(*) FROM visits WHERE task_id=? AND company_id=?", (task_id, company_id)).fetchone()[0]


def die(message):
    print("ERROR:", message)
    sys.exit(1)


def task_row(conn, task_id):
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return row or die(f"unknown task {task_id}")


# ------------------------------------------------------------------- fetching
@contextlib.contextmanager
def browser_lock():
    """One headless browser session at a time across processes (chat agent + background batches)."""
    if fcntl is None:
        yield
        return
    os.makedirs(RUN_DIR, exist_ok=True)
    with open(os.path.join(RUN_DIR, "browser.lock"), "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def fetch_page_http(url):
    raw, _, via = fetch_html(url)
    title = (re.search(r"(?is)<title[^>]*>(.*?)</title>", raw) or [None, ""])[1].strip()
    raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    return title, " ".join(re.sub(r"<[^>]+>", " ", raw).split()), "http" if via == "direct" else "http+rf-bridge"


def fetch_page_browser(url):
    if not AGENT_BROWSER or not os.path.isfile(AGENT_BROWSER):
        raise RuntimeError("agent-browser is not installed; HTTP reading also failed")
    env = dict(os.environ)
    if os.path.exists(BROWSER_PATH_FILE):
        env["AGENT_BROWSER_EXECUTABLE_PATH"] = open(BROWSER_PATH_FILE).read().strip()
    with browser_lock():
        opened = subprocess.run([AGENT_BROWSER, "open", url], capture_output=True, text=True, timeout=90, env=env)
        text = subprocess.run([AGENT_BROWSER, "get", "text", "body"], capture_output=True, text=True, timeout=60, env=env).stdout
        subprocess.run([AGENT_BROWSER, "close"], capture_output=True, text=True, timeout=30, env=env)
    title = (opened.stdout.strip().splitlines() or [""])[0].lstrip("✓ ").strip()
    if len(text.strip()) <= 80:
        raise RuntimeError("browser returned almost no text")
    return title, text, "browser"


def fetch_page(url):
    """Plain HTTP first (fast); headless Chromium with JavaScript when the page looks empty, blocked,
    or is a contacts page without any phone in the static HTML."""
    errors = []
    try:
        title, text, method = fetch_page_http(url)
        contactish = bool(re.search(r"kontakt|contact|контакт|rekvizit|about", urlsplit(url).path, re.I))
        if len(text.strip()) >= 300 and not CHALLENGE.search(text[:400]) and (not contactish or PHONE_RE.search(text)):
            return title, text, method
        errors.append("http text too thin or without phones")
    except Exception as error:
        errors.append(f"http failed: {type(error).__name__}")
    if os.path.exists(AGENT_BROWSER):
        try:
            return fetch_page_browser(url)
        except Exception as error:
            errors.append(f"browser failed: {type(error).__name__}")
    raise RuntimeError("; ".join(errors))


def fetch_proxy():
    """(host, port) of the SOCKS5 bridge through an RF server, or None. Read from FR_PROXY or proxy.txt."""
    raw = os.environ.get("FR_PROXY")
    if raw is None:
        try:
            raw = open(PROXY_FILE, encoding="utf-8").read()
        except OSError:
            return None
    raw = raw.strip().replace("socks5://", "")
    if not raw:
        return None
    host_, _, port = raw.rpartition(":")
    if not host_ or not port.isdigit():
        raise ValueError(f"bad proxy setting: {raw!r}")
    return host_, int(port)


def check_public_url(url):
    """Refuse anything that is not an http(s) address of a public host: the agent picks URLs, and pages can
    contain links to internal services (SSRF). Names are resolved here; the bridge's server filters again."""
    parts = urlsplit(url)
    name = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not name or parts.username or parts.password:
        raise ValueError("only http(s) URLs are allowed")
    if name == "localhost" or name.endswith((".local", ".internal", ".lan", ".localhost")) or "." not in name and ":" not in name:
        raise ValueError("internal host names are not allowed")
    try:
        addresses = [ipaddress.ip_address(name)]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(a[4][0]) for a in socket.getaddrinfo(name, parts.port or 443, proto=socket.IPPROTO_TCP)]
        except OSError:
            return []  # unresolvable here (e.g. blocked DNS): the bridge may still resolve it
    for address in addresses:
        if not address.is_global:
            raise ValueError("non-public addresses are not allowed")
    return addresses


def socks5_connect(proxy, name, port, timeout):
    """SOCKS5 CONNECT with the host NAME sent to the bridge, so it is resolved on the RF side."""
    sock = socket.create_connection(proxy, timeout=timeout)
    try:
        sock.sendall(b"\x05\x01\x00")
        if sock.recv(2) != b"\x05\x00":
            raise OSError("socks: no acceptable authentication")
        encoded = name.encode("idna")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(encoded)]) + encoded + struct.pack("!H", port))
        head = sock.recv(4)
        if len(head) < 4 or head[1] != 0:
            raise OSError(f"socks: connect refused (code {head[1] if len(head) > 1 else '?'})")
        skip = {1: 4, 4: 16}.get(head[3])
        if skip is None:
            skip = sock.recv(1)[0]
        remaining = skip + 2
        while remaining > 0:
            chunk = sock.recv(remaining)
            if not chunk:
                raise OSError("socks: truncated reply")
            remaining -= len(chunk)
        return sock
    except Exception:
        sock.close()
        raise


class _ProxiedHTTP(http.client.HTTPConnection):
    def __init__(self, name, port, proxy, timeout):
        super().__init__(name, port, timeout=timeout)
        self.proxy = proxy

    def connect(self):
        self.sock = socks5_connect(self.proxy, self.host, self.port, self.timeout)


class _ProxiedHTTPS(http.client.HTTPSConnection):
    def __init__(self, name, port, proxy, timeout):
        super().__init__(name, port, timeout=timeout, context=ssl.create_default_context())
        self.proxy = proxy

    def connect(self):
        raw = socks5_connect(self.proxy, self.host, self.port, self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, name, port, address, timeout):
        super().__init__(name, port, timeout=timeout)
        self.address = str(address)

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), timeout=self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, name, port, address, timeout):
        super().__init__(name, port, timeout=timeout, context=ssl.create_default_context())
        self.address = str(address)

    def connect(self):
        raw = socket.create_connection((self.address, self.port), timeout=self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def fetch_direct(url, timeout=25, hops=5):
    """Direct fetch pinned to the public address validated for every redirect target."""
    global FETCH_FINAL_URL
    for _ in range(hops):
        addresses = check_public_url(url)
        if not addresses:
            raise urllib.error.URLError("DNS resolution failed")
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        connection = (_PinnedHTTPS if parts.scheme == "https" else _PinnedHTTP)(
            parts.hostname, port, addresses[0], timeout)
        try:
            connection.request("GET", (parts.path or "/") + ("?" + parts.query if parts.query else ""),
                               headers={"Host": parts.netloc, "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) field-research",
                                        "Accept": "text/html,application/xhtml+xml", "Connection": "close"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                url = urljoin(url, response.getheader("Location"))
                continue
            if response.status >= 400:
                raise urllib.error.HTTPError(url, response.status, response.reason, response.headers, None)
            charset = response.headers.get_content_charset() or "utf-8"
            FETCH_FINAL_URL = url
            return response.read(3_000_000).decode(charset, "replace"), charset
        finally:
            connection.close()
    raise OSError("too many redirects")


def fetch_via_proxy(url, proxy, timeout=30, hops=5):
    global FETCH_FINAL_URL
    for _ in range(hops):
        check_public_url(url)
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        connection = (_ProxiedHTTPS if parts.scheme == "https" else _ProxiedHTTP)(parts.hostname, port, proxy, timeout)
        try:
            connection.request("GET", (parts.path or "/") + ("?" + parts.query if parts.query else ""),
                               headers={"Host": parts.netloc, "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) field-research",
                                        "Accept": "text/html,application/xhtml+xml", "Connection": "close"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                url = urljoin(url, response.getheader("Location"))
                continue
            if response.status >= 400:
                raise urllib.error.HTTPError(url, response.status, response.reason, response.headers, None)
            charset = response.headers.get_content_charset() or "utf-8"
            FETCH_FINAL_URL = url
            return response.read(3_000_000).decode(charset, "replace"), charset
        finally:
            connection.close()
    raise OSError("too many redirects")


def fetch_html(url):
    """Direct fetch; when the site cannot be reached from here (RF sites often block foreign servers)
    one more try through the RF bridge. Returns (html, charset, via)."""
    try:
        raw, charset = fetch_direct(url)
        return raw, charset, "direct"
    except urllib.error.HTTPError as error:
        if error.code not in PROXY_FALLBACK_HTTP:
            raise
        failure = error
    except (urllib.error.URLError, OSError) as error:
        failure = error
    proxy = fetch_proxy()
    if proxy is None:
        raise failure
    raw, charset = fetch_via_proxy(url, proxy)
    return raw, charset, "rf-bridge"


class _Anchors(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.links, self._href, self._text = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href, self._text = dict(attrs).get("href"), []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._text).split())))
            self._href = None


def contact_links(raw_html, base_url):
    """Links on a page that probably lead to contacts / about / requisites of the same site."""
    parser = _Anchors()
    parser.feed(raw_html)
    base_host = host(base_url)
    found = {}
    for href, text in parser.links:
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        url = urljoin(base_url, href).split("#")[0]
        if not same_site(url, base_host) or not CONTACT_LINK.search(f"{text} {urlsplit(url).path}"):
            continue
        found.setdefault(url, text or urlsplit(url).path)
    return list(found.items())


def interesting(text):
    phones = list(dict.fromkeys(m.group().strip() for m in PHONE_RE.finditer(text)))[:12]
    emails = list(dict.fromkeys(EMAIL_RE.findall(text)))[:8]
    return phones, emails


# ------------------------------------------------------------------- commands
def object_identity_key(name, site="", identifier="", operator_id="", address="", mode="auto", external_key=""):
    """A stable key only when the caller supplied enough object-level context.

    Names and domains remain discovery signals. A legal identifier is strongest;
    a branch needs both its operator and address. The fallback is deliberately
    scoped to the complete claim so two same-name objects are not silently merged.
    """
    if norm(external_key):
        return "external:" + norm(external_key)
    if norm(identifier):
        return "identifier:" + norm(identifier)
    if norm(operator_id) and norm(address):
        return "branch:" + norm(operator_id) + "|" + norm(address)
    claim = "|".join((mode, norm(name), ev_host(site), norm(address)))
    return "claim:" + hashlib.sha256(claim.encode("utf-8")).hexdigest()[:20]


def cmd_new(a):
    conn = connect()
    required = [x.strip() for x in a.required.split(",") if x.strip()]
    types = [x.strip() for x in (a.types or "").split(",") if x.strip()]
    type_targets = {}
    for item in (a.type_targets or "").split(","):
        if not item.strip():
            continue
        name, separator, amount = item.rpartition("=")
        if not separator or not name.strip() or not amount.strip().isdigit() or int(amount) < 1:
            die("--type-targets must look like 'type A=10,type B=10'")
        type_targets[name.strip()] = int(amount)
    for name in type_targets:
        if name not in types:
            types.append(name)
    if sum(type_targets.values()) > a.target:
        die("the sum of --type-targets cannot exceed --target")
    if a.output == "sheets" and not spreadsheet_id(a.sheet_url):
        die("Google Sheets output needs --sheet-url with the link to the table (ask the user for it, "
            "and to share it with the service account: `fr.py sheets-info`).")
    if a.output == "sheets":
        ok, message = check_sheets_access(a.sheet_url)
        if not ok:
            die(f"SHEETS ACCESS PROBLEM: {message}. The task was NOT created. Tell the user exactly this, wait until they "
                f"fix the access (share the table with the service account from `fr.py sheets-info` as Editor), then run this command again.")
        print(f"SHEETS OK: {message}")
    cur = conn.execute("INSERT INTO tasks(text,target,required,types,page_limit,created_at,accept_shared,direct_tries,output,sheet_url,type_targets,entity_mode) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (a.text, a.target, json.dumps(required, ensure_ascii=False), json.dumps(types, ensure_ascii=False),
                         a.page_limit, now(), 1 if a.accept_shared else 0, a.direct_tries, a.output, a.sheet_url or "",
                          json.dumps(type_targets, ensure_ascii=False), a.entity_mode))
    conn.commit()
    print(f"TASK {cur.lastrowid} created: target={a.target}, required={required}, types={types}, type targets={type_targets}, "
          f"page limit per company={a.page_limit}, shared contacts "
          + (f"ACCEPTED as a fallback after {a.direct_tries} pages / `settle`" if a.accept_shared else "NOT accepted: every object needs its own contact")
          + f"; entity mode={a.entity_mode}; result goes to: {a.output}" + (f" ({a.sheet_url})" if a.output == "sheets" else ""))


def cmd_add(a):
    conn = connect()
    task = task_row(conn, a.task)
    base = norm(re.sub(r"\b(ооо|оао|пао|ао|зао|нпо|нпп|пк|тд|llc|ltd|inc)\b", "", norm(a.name))).strip(" \"«»'.,")
    identity = object_identity_key(a.name, a.site, a.identifier, a.operator_id, a.address, task["entity_mode"], a.entity_key)
    strong_identity = bool(a.entity_key or a.identifier or (a.operator_id and a.address))
    semantic_identity = bool(a.identifier or (a.operator_id and a.address))
    entity_id = None
    if semantic_identity:
        known = conn.execute("SELECT * FROM entities WHERE identity_key=?", (identity,)).fetchone()
        if known:
            entity_id = known["id"]
            print(f"KNOWN ENTITY {entity_id}: reused identity across campaigns; this task will verify it against its own criteria")
        else:
            entity_id = conn.execute(
                "INSERT INTO entities(identity_key,name,type,site,operator_id,identifier,address,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (identity, a.name.strip(), a.type or "", a.site or "", a.operator_id or "", a.identifier or "",
                 a.address or "", now())).lastrowid
    row = (conn.execute("SELECT * FROM companies WHERE task_id=? AND identity_key=?", (a.task, identity)).fetchone()
           if strong_identity else None)
    if row:
        conflicts = [field for field, value in (("type", a.type), ("site", a.site), ("address", a.address),
                                                ("operator_id", a.operator_id), ("identifier", a.identifier))
                     if value and row[field] and norm(value) != norm(row[field])]
        if conflicts:
            conn.execute("UPDATE companies SET identity_status='review' WHERE id=?", (row["id"],))
            conn.commit()
            print(f"IDENTITY REVIEW: company {row['id']} has conflicting {', '.join(conflicts)}; existing values were NOT overwritten")
            return
        conn.execute("UPDATE companies SET type=COALESCE(NULLIF(type,''),?), site=COALESCE(NULLIF(site,''),?), "
                     "address=COALESCE(NULLIF(address,''),?), operator_id=COALESCE(NULLIF(operator_id,''),?), "
                     "identifier=COALESCE(NULLIF(identifier,''),?), entity_id=COALESCE(entity_id,?) WHERE id=?",
                     (a.type or "", a.site or "", a.address or "", a.operator_id or "", a.identifier or "", entity_id, row["id"]))
        conn.commit()
        print(f"COMPANY {row['id']} already known by the same identity key (filled empty fields only)")
        return
    same_name = conn.execute("SELECT id FROM companies WHERE task_id=? AND (norm=? OR norm LIKE ?)",
                             (a.task, base, base + "|%" )).fetchall()
    if not strong_identity:
        identity += ":" + str(len(same_name) + 1)
    key = base if not same_name else base + "|" + identity.rsplit(":", 1)[-1][:12]
    identity_status = "review" if same_name and not strong_identity else "claimed"
    cur = conn.execute("INSERT INTO companies(task_id,name,norm,type,site,identity_key,operator_id,identifier,address,identity_status,entity_id) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (a.task, a.name.strip(), key, a.type or "", a.site or "", identity, a.operator_id or "",
                        a.identifier or "", a.address or "", identity_status, entity_id))
    conn.commit()
    print(f"COMPANY {cur.lastrowid} added: {a.name.strip()} [{a.type or '-'}]")
    if same_name and not strong_identity:
        conn.execute("UPDATE companies SET identity_status='review' WHERE task_id=? AND (norm=? OR norm LIKE ?)",
                     (a.task, base, base + "|%"))
        conn.commit()
        print("IDENTITY REVIEW: name/domain are candidate signals only. The object was kept separate; use --entity-key for a "
              "stable import key, or add a verified identifier / operator+address before merging.")


def cmd_known(a):
    """Read-only discovery of semantically identified entities from earlier campaigns."""
    conn = connect()
    needle = "%" + norm(a.query) + "%"
    rows = conn.execute("SELECT * FROM entities WHERE lower(name) LIKE ? OR lower(identifier) LIKE ? OR lower(address) LIKE ? "
                        "ORDER BY updated_at DESC LIMIT ?", (needle, needle, needle, a.limit)).fetchall()
    if not rows:
        print("no known entities with a verified cross-campaign identity")
        return
    for row in rows:
        print(f"ENTITY {row['id']}: {row['name']} | {row['type'] or '-'} | {row['site'] or '-'} | "
              f"identifier={row['identifier'] or '-'} operator={row['operator_id'] or '-'} address={row['address'] or '-'}")


def cmd_read(a):
    global FETCH_FINAL_URL
    conn = connect()
    task = task_row(conn, a.task)
    url = a.url.strip()
    company_id = a.company
    if not company_id:
        site_matches = [r["id"] for r in conn.execute("SELECT id, site FROM companies WHERE task_id=? AND status='open'", (a.task,))
                        if r["site"] and same_site(ev_host(r["site"]), ev_host(url))]
        if len(site_matches) == 1:
            company_id = site_matches[0]
    if company_id:
        tries = pages_used(conn, a.task, company_id)
        already = conn.execute("SELECT 1 FROM visits WHERE task_id=? AND company_id=? AND url=?", (a.task, company_id, url)).fetchone()
        if tries >= task["page_limit"] and not already:
            print(f"LIMIT: company {company_id} already used {tries} pages (limit {task['page_limit']}). "
                  f"Decide: `fr.py drop {a.task} {company_id} --reason ...` unless it is already confirmed.")
            return
    if company_id:
        conn.execute("INSERT OR IGNORE INTO visits VALUES(?,?,?)", (a.task, company_id, url))
        conn.commit()
    row = conn.execute("SELECT * FROM pages WHERE task_id=? AND url=?", (a.task, url)).fetchone()
    if row is None and not a.refresh:
        cached = conn.execute("SELECT * FROM snapshots WHERE original_url=? AND problem='' ORDER BY id DESC LIMIT 1",
                              (url,)).fetchone()
        if cached:
            conn.execute("INSERT INTO pages(task_id,url,company_id,title,text,method,problem,fetched_at,snapshot_id) "
                         "VALUES(?,?,?,?,?,?,?,?,?)", (a.task, url, company_id, cached["title"], cached["text"],
                                                       "cache:" + cached["method"], "", cached["fetched_at"], cached["id"]))
            conn.execute("INSERT INTO activity(task_id,kind,item_key,cached,detail,created_at) VALUES(?,?,?,?,?,?)",
                         (a.task, "read", url, 1, f"snapshot {cached['id']}", now()))
            conn.commit()
            row = conn.execute("SELECT * FROM pages WHERE task_id=? AND url=?", (a.task, url)).fetchone()
    if row is None or a.refresh:
        FETCH_FINAL_URL = ""
        try:
            title, text, method = fetch_page(url)
        except RuntimeError as error:
            problem = str(error)[:300]
            digest = hashlib.sha256(problem.encode("utf-8")).hexdigest()
            conn.execute("INSERT OR IGNORE INTO snapshots(original_url,final_url,title,text,method,problem,fetched_at,content_sha256) "
                         "VALUES(?,?,?,?,?,?,?,?)", (url, FETCH_FINAL_URL or url, "", "", "none", problem, now(), digest))
            snapshot_id = conn.execute("SELECT id FROM snapshots WHERE original_url=? AND content_sha256=? AND problem=?",
                                       (url, digest, problem)).fetchone()[0]
            conn.execute("INSERT OR REPLACE INTO pages(task_id,url,company_id,title,text,method,problem,fetched_at,snapshot_id) "
                         "VALUES(?,?,?,?,?,?,?,?,?)", (a.task, url, company_id, "", "", "none", problem, now(), snapshot_id))
            conn.execute("INSERT INTO activity(task_id,kind,item_key,cached,detail,created_at) VALUES(?,?,?,?,?,?)",
                         (a.task, "read", url, 0, problem, now()))
            conn.commit()
            print(f"UNREADABLE: {url} ({error})")
            return
        problem = ""
        if len(text.strip()) < 200 and CHALLENGE.search(text):
            problem = "access_challenge"
        elif len(text.strip()) < 80:
            problem = "insufficient_content"
        final_url = FETCH_FINAL_URL or url
        if ev_host(final_url) != ev_host(url):
            problem = f"redirected_to_other_domain:{final_url}"
        stored = text[:MAX_STORED_CHARS]
        digest = hashlib.sha256(stored.encode("utf-8")).hexdigest()
        conn.execute("INSERT OR IGNORE INTO snapshots(original_url,final_url,title,text,method,problem,fetched_at,content_sha256) "
                     "VALUES(?,?,?,?,?,?,?,?)", (url, final_url, title[:300], stored, method, problem, now(), digest))
        snapshot_id = conn.execute("SELECT id FROM snapshots WHERE original_url=? AND content_sha256=? AND problem=?",
                                   (url, digest, problem)).fetchone()[0]
        conn.execute("INSERT OR REPLACE INTO pages(task_id,url,company_id,title,text,method,problem,fetched_at,snapshot_id) "
                     "VALUES(?,?,?,?,?,?,?,?,?)",
                     (a.task, url, company_id, title[:300], stored, method, problem, now(), snapshot_id))
        conn.execute("INSERT INTO activity(task_id,kind,item_key,cached,detail,created_at) VALUES(?,?,?,?,?,?)",
                     (a.task, "read", url, 0, f"snapshot {snapshot_id}", now()))
        conn.commit()
        row = conn.execute("SELECT * FROM pages WHERE task_id=? AND url=?", (a.task, url)).fetchone()
    if row["problem"]:
        extra = " Do NOT try to get around it." if row["problem"] == "access_challenge" else ""
        print(f"PAGE PROBLEM: {row['problem']} for {url}.{extra} Skip this page.")
        return
    phones, emails = interesting(row["text"])
    print(f"PAGE OK ({row['method']}, {len(row['text'])} chars, snapshot {row['snapshot_id']}): {row['title']}\nURL: {url}")
    if not company_id:
        print("NOTE: no --company given, this page does not count against any company's page limit.")
    print("phone-like strings on the page:", phones or "none")
    print("e-mails on the page:", emails or "none")
    print("----- text (first part) -----")
    print(row["text"][: a.chars])
    if len(row["text"]) > a.chars:
        print(f"----- {len(row['text']) - a.chars} more chars stored; use `fr.py find {a.task} {url} <word>` to look inside -----")


def cmd_find(a):
    conn = connect()
    row = conn.execute("SELECT text FROM pages WHERE task_id=? AND url=?", (a.task, a.url)).fetchone()
    if not row:
        die("page not read yet; run `read` first")
    text, hits = row["text"], 0
    for m in re.finditer(re.escape(a.word), text, re.I):
        print("...", text[max(0, m.start() - 160): m.end() + 200].replace("\n", " "), "...")
        hits += 1
        if hits >= a.max:
            break
    print(f"{hits} hit(s)" if hits else "no hits")


def cmd_links(a):
    """Where are the contacts of this site? Lists contact/about/requisites links of the page's own site."""
    try:
        raw, _, _ = fetch_html(a.url)
    except Exception as error:
        die(f"cannot fetch {a.url}: {type(error).__name__}")
    found = contact_links(raw, a.url)
    root = "{0.scheme}://{0.netloc}".format(urlsplit(a.url))
    guesses = [root + p for p in ("/contacts", "/contacts/", "/kontakty", "/about/contacts", "/company/contacts") if root + p not in dict(found)]
    for url, text in found[: a.max]:
        print(f"{url}  | {text[:60]}")
    if not found:
        print("no contact-like links in the static HTML (the site may build its menu with JavaScript)")
    print("guesses to try with `read` if nothing above helps:", ", ".join(guesses[:4]))


def verified_quote(conn, task_id, url, quote, value, field, company=None):
    row = conn.execute("SELECT text, problem FROM pages WHERE task_id=? AND url=?", (task_id, url)).fetchone()
    if not row or row["problem"]:
        return 0, "page was not read successfully with `read`"
    if not norm(quote) or norm(quote) not in norm(row["text"]):
        return 0, "quote does not occur in the stored text of that page"
    if field in ("phone", "tel", "телефон"):
        tokens = {digits(match.group()) for match in PHONE_TOKEN_RE.finditer(quote)}
        if len(digits(value)) < 5 or digits(value) not in tokens:
            return 0, "quote does not contain this phone as one complete phone token"
    if field in ("email", "e-mail", "почта"):
        tokens = {norm(item) for item in EMAIL_RE.findall(quote)}
        if norm(value) not in tokens:
            return 0, "quote does not contain this exact e-mail address"
    if field in ("phone", "tel", "телефон", "email", "e-mail", "почта") and archive_stale(url):
        return 0, f"the archived snapshot is older than {ARCHIVE_MAX_AGE_DAYS // 365} years: contacts may be outdated"
    if field == "website":
        if unwrap_archive(value)[0] != value:
            return 0, "record the site's own address, not its web.archive.org copy"
        site = host(value)
        if not site or (ev_host(url) != site and site not in norm(quote)):
            return 0, "the page is not on this website and the quote does not mention its address"
        if is_directory(value):
            return 0, "this is a catalogue/aggregator listing, not the object's own website: record the official site that the listing names"
    if field in ("address", "адрес"):
        words = [w for w in re.findall(r"\w{4,}", norm(value))]
        if words and sum(1 for w in words if w in norm(quote)) * 2 < len(words):
            return 0, "quote does not contain this address"
    return 1, ""


def quote_context(text, quote, radius=350):
    """A short exact window around a quote, used only when the caller did not provide the object card."""
    start = norm(text).find(norm(quote))
    if start < 0:
        return ""
    # norm() changes whitespace length. Find by the first significant part in the original text instead.
    needle = " ".join(str(quote).split())
    raw = " ".join(str(text).split())
    position = raw.casefold().find(needle.casefold())
    return raw[max(0, position - radius): position + len(needle) + radius] if position >= 0 else ""


def contact_ownership(conn, task_id, company, url, quote, fragment, scope, owner):
    """Verify the model's semantic ownership claim against one stored object block.

    The model chooses the block and scope. Python independently checks that the exact
    block exists, contains the contact quote, and also contains object identity evidence.
    A page-wide/header/footer/parent contact never becomes an object's direct contact.
    """
    page = conn.execute("SELECT text,snapshot_id FROM pages WHERE task_id=? AND url=?", (task_id, url)).fetchone()
    if not page:
        return 0, "page was not read successfully with `read`"
    if scope not in ("object", "branch"):
        return 0, f"contact scope is {scope or 'unknown'}, not a specific object/branch card"
    fragment = fragment or quote_context(page["text"], quote)
    if not fragment or norm(fragment) not in norm(page["text"]):
        return 0, "object fragment does not occur in the stored snapshot"
    if norm(quote) not in norm(fragment):
        return 0, "contact quote is outside the supplied object fragment"
    if owner and norm(owner) == norm(company["name"]) and norm(owner) in norm(fragment):
        return 1, ""
    identity = conn.execute(
        "SELECT field,quote,value FROM facts WHERE company_id=? AND url=? AND verified=1 "
        "AND field IN ('name','address','identifier','operator_id','branch_id') ORDER BY id",
        (company["id"], url)).fetchall()
    bound = [fact for fact in identity if norm(fact["quote"]) and norm(fact["quote"]) in norm(fragment)]
    if not bound:
        # A dedicated card can itself carry the identity. Require more than a
        # branch number: all numbers plus either two name words or one distinctive
        # long word must occur in the same fragment.
        name_words = [word for word in re.findall(r"[a-zа-яё]{3,}|\d+", norm(company["name"]))
                      if word not in {"ооо", "оао", "пао", "ао", "llc", "ltd", "компания"}]
        numbers = [word for word in name_words if word.isdigit()]
        words = [word for word in name_words if not word.isdigit()]
        present = [word for word in words if word in norm(fragment)]
        number_ok = not numbers or all(number in re.findall(r"\d+", norm(fragment)) for number in numbers)
        word_ok = (bool(numbers) and bool(present)) or len(set(present)) >= 2 or any(len(word) >= 8 for word in present)
        if number_ok and word_ok:
            return 1, ""
        return 0, "the same object fragment has no verified name/address/identifier evidence for this object"
    # A matching branch number alone is deliberately insufficient.
    meaningful = [fact for fact in bound if fact["field"] != "name" or
                  any(len(token) >= 4 and not token.isdigit() for token in re.findall(r"\w+", norm(fact["value"])))]
    if not meaningful:
        return 0, "identity evidence contains only a number; operator/address/identifier is required"
    return 1, ""


def cmd_fact(a):
    conn = connect()
    task_row(conn, a.task)
    company = conn.execute("SELECT * FROM companies WHERE id=? AND task_id=?", (a.company, a.task)).fetchone()
    if not company:
        die("unknown company")
    field = a.field.lower()
    quote_ok, why = verified_quote(conn, a.task, a.url, a.quote, a.value, field, company)
    ownership_ok = 1
    fragment = a.fragment or ""
    if quote_ok and field in ("phone", "tel", "телефон", "email", "e-mail", "почта"):
        ownership_ok, ownership_why = contact_ownership(conn, a.task, company, a.url, a.quote, fragment, a.scope, a.owner)
        if not ownership_ok:
            why = ownership_why
    # `verified` retains its historic meaning: the source quote is real. Direct
    # ownership is a separate gate and is never inferred from quote existence.
    ok = int(bool(quote_ok))
    page = conn.execute("SELECT snapshot_id FROM pages WHERE task_id=? AND url=?", (a.task, a.url)).fetchone()
    snapshot_id = page["snapshot_id"] if page else None
    if ok and field == "website" and not company["site"]:
        conn.execute("UPDATE companies SET site=? WHERE id=?", (a.value, a.company))
    conn.execute("INSERT INTO facts(task_id,company_id,field,value,url,quote,verified,note,created_at,snapshot_id,fragment,scope,owner,quote_verified,ownership_verified) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (a.task, a.company, field, a.value.strip(), a.url, a.quote.strip(), ok, why, now(), snapshot_id,
                  fragment.strip(), a.scope, a.owner.strip(), quote_ok, ownership_ok))
    conn.commit()
    if not quote_ok:
        print(f"FACT stored but NOT verified: {why}. It will not count.")
    elif field in ("phone", "tel", "телефон", "email", "e-mail", "почта") and not ownership_ok:
        print(f"FACT stored, quote VERIFIED but ownership NOT verified: {why}. It cannot count as this object's own contact.")
    else:
        print("FACT stored, VERIFIED quote and object binding.")
    if quote_ok and field in CONTACT_FIELDS:
        sharers = other_sharers(conn, a.task, a.company, field, a.value)
        if sharers:
            names = ", ".join(f"#{i}" for i in sharers[:5])
            print(f"NOTE: the same {field} is already used by {names}: it is a SHARED contact (operator / parent), not the object's own. "
                  f"Look for this object's own {field} (its page, branch/plant card, `fr.py links`).")


def excerpt(text, quote, radius=140):
    raw = " ".join(str(text or "").split())
    needle = " ".join(str(quote or "").split())
    position = raw.casefold().find(needle.casefold())
    if position < 0:
        return raw[: radius * 2]
    return raw[max(0, position - radius): position + len(needle) + radius]


def cmd_review_pack(a):
    """Evidence cards from immutable snapshots; no network calls and no database writes."""
    conn = connect()
    task_row(conn, a.task)
    params = [a.task]
    where = "f.task_id=?"
    if a.company:
        where += " AND f.company_id=?"
        params.append(a.company)
    pages = conn.execute("SELECT p.*,s.final_url,s.content_sha256 FROM pages p LEFT JOIN snapshots s ON s.id=p.snapshot_id "
                         "WHERE p.task_id=?" + (" AND p.company_id=?" if a.company else "") + " ORDER BY p.url",
                         ([a.task, a.company] if a.company else [a.task])).fetchall()
    for page in pages:
        state = "OK" if not page["problem"] else "PROBLEM: " + page["problem"]
        print(f"PAGE {state}: {page['url']} -> {page['final_url'] or page['url']} | snapshot={page['snapshot_id']} "
              f"sha256={(page['content_sha256'] or '-')[:16]}")
    rows = conn.execute(
        "SELECT f.*,c.name,s.final_url,s.content_sha256,s.fetched_at,s.text snapshot_text "
        "FROM facts f JOIN companies c ON c.id=f.company_id "
        "LEFT JOIN snapshots s ON s.id=f.snapshot_id WHERE " + where + " ORDER BY f.company_id,f.id", params).fetchall()
    if not rows:
        print("REVIEW PACK: no facts")
        return
    current = None
    for fact in rows:
        if current != fact["company_id"]:
            current = fact["company_id"]
            print(f"\nOBJECT #{current}: {fact['name']}")
        scope = fact["scope"] or ("object" if fact["field"] not in ("phone", "email") else "unknown")
        contact = fact["field"] in ("phone", "tel", "телефон", "email", "e-mail", "почта")
        if fact["quote_verified"] and (not contact or fact["ownership_verified"]):
            verdict = "VERIFIED"
        elif fact["quote_verified"]:
            verdict = "QUOTE VERIFIED / OWNERSHIP REVIEW: " + (fact["note"] or "not bound to object")
        else:
            verdict = "REVIEW: " + (fact["note"] or "not verified")
        print(f"- {fact['field']}={fact['value']} | {verdict} | scope={scope}")
        print(f"  source: {fact['url']} -> {fact['final_url'] or fact['url']} | snapshot={fact['snapshot_id']} "
              f"sha256={(fact['content_sha256'] or '-')[:16]} fetched={fact['fetched_at'] or '-'}")
        print("  excerpt:", excerpt(fact["snapshot_text"], fact["fragment"] or fact["quote"]))


# ----------------------------------------------------------------- evaluation
def fact_groups(conn, task_id):
    """(field, normalised value) -> set of company ids that have a verified fact with it."""
    groups = {}
    for f in conn.execute("SELECT company_id, field, value FROM facts WHERE task_id=? AND verified=1", (task_id,)):
        if f["field"] in CONTACT_FIELDS:
            groups.setdefault((f["field"], value_key(f["field"], f["value"])), set()).add(f["company_id"])
    return groups


def other_sharers(conn, task_id, company_id, field, value):
    return sorted(fact_groups(conn, task_id).get((field, value_key(field, value)), set()) - {company_id})


def accepted_contact_groups(conn, task, company, field, groups=None):
    """Accepted value groups, safest first: own official contact, corroborated contact, then shared fallback."""
    groups = fact_groups(conn, task["id"]) if groups is None else groups
    facts = conn.execute("SELECT * FROM facts WHERE company_id=? AND field=? AND verified=1 ORDER BY id",
                         (company["id"], field)).fetchall()
    all_facts = conn.execute("SELECT * FROM facts WHERE company_id=? AND verified=1", (company["id"],)).fetchall()
    mail_hosts = {host(f["value"].split("@")[-1]) for f in all_facts if f["field"] == "email" and "@" in f["value"]}
    site_host = ""
    if company["site"] and (not is_directory(company["site"]) or any(same_site(company["site"], h) for h in mail_hosts)):
        site_host = ev_host(company["site"])
    values = {}
    for fact in facts:
        values.setdefault(value_key(field, fact["value"]), []).append(fact)
    accepted = []
    for key, items in values.items():
        direct_items = [item for item in items if item["ownership_verified"]]
        official = bool(site_host and any(
            same_site(ev_host(f["url"]), site_host)
            and (not is_directory(f["url"]) or any(same_site(site_host, h) for h in mail_hosts))
            for f in direct_items))
        independent = len({source_group(ev_host(f["url"])) for f in direct_items}) >= 2
        others = sorted(groups.get((field, key), set()) - {company["id"]})
        # An unbound operator/parent contact is useful only as an explicitly
        # shared fallback and only when another object independently carries it.
        shared_candidate = bool(others and items and not direct_items)
        if not (official or independent or shared_candidate):
            continue
        accepted.append((items, others, official))
    accepted.sort(key=lambda row: (bool(row[1]), not row[2], row[0][0]["id"]))
    return accepted


def company_state(conn, task, company, groups=None):
    """field -> (confirmed, why, shared_with)"""
    groups = fact_groups(conn, task["id"]) if groups is None else groups
    required = json.loads(task["required"])
    facts = conn.execute("SELECT * FROM facts WHERE company_id=? AND verified=1", (company["id"],)).fetchall()
    result = {}
    for field in required:
        key = field.lower()
        mine = [f for f in facts if f["field"] == key]
        if key == "name":
            result[field] = (True, "", [])
        elif key == "type":
            result[field] = (True, "", []) if company["type"] else (False, "no type", [])
        elif key in ("phone", "email"):
            accepted = accepted_contact_groups(conn, task, company, key, groups)
            if accepted:
                result[field] = (True, "", accepted[0][1])
            else:
                result[field] = (False, "no verified fact" if not mine else
                                 "not yet official / not confirmed by 2 independent sites", [])
        elif key == "website":
            if mine:
                gkey = value_key(key, mine[0]["value"])
                result[field] = (True, "", sorted(groups.get((key, gkey), set()) - {company["id"]}))
            else:
                result[field] = (False, "no verified fact", [])
        else:
            result[field] = (True, "", []) if mine else (False, "no verified fact", [])
    return result


def evaluate(conn, task, company, groups, pages):
    """-> (kind, state). kind: confirmed | shared_ok | shared_pending | open | dropped"""
    state = company_state(conn, task, company, groups)
    if company["status"] == "dropped":
        return "dropped", state
    if not all(ok for ok, _, _ in state.values()):
        return "open", state
    shared = [f for f, (ok, _, others) in state.items() if f.lower() in CONTACT_FIELDS and others]
    if not shared:
        return "confirmed", state
    if task["accept_shared"] and (company["settled"] or pages >= task["direct_tries"]):
        return "shared_ok", state
    return "shared_pending", state


def overview(conn, task):
    groups = fact_groups(conn, task["id"])
    rows = []
    for c in conn.execute("SELECT * FROM companies WHERE task_id=? ORDER BY id", (task["id"],)):
        pages = pages_used(conn, task["id"], c["id"])
        kind, state = evaluate(conn, task, c, groups, pages)
        rows.append((c, state, pages, kind))
    return rows


def counted(kind):
    return kind in ("confirmed", "shared_ok")


def coverage_goals(task):
    targets = json.loads(task["type_targets"] or "{}") if "type_targets" in task.keys() else {}
    return targets or {name: 1 for name in json.loads(task["types"])}


def coverage(task, rows):
    return {name: sum(1 for c, _, _, kind in rows if counted(kind) and name.lower() in norm(c["type"]))
            for name in coverage_goals(task)}


def missing_text(task, state):
    out = []
    for f, (good, why, others) in state.items():
        if not good:
            out.append(f"{f} ({why})")
        elif f.lower() in CONTACT_FIELDS and others:
            out.append(f"{f} is SHARED with " + ", ".join(f"#{i}" for i in others[:4]) + ": find the object's own")
    return out


def cmd_status(a):
    conn = connect()
    task = task_row(conn, a.task)
    rows = overview(conn, task)
    done = sum(1 for r in rows if counted(r[3]))
    direct = sum(1 for r in rows if r[3] == "confirmed")
    cover = coverage(task, rows)
    goals = coverage_goals(task)
    print(f"TASK {task['id']}: confirmed {done}/{task['target']} (own contacts {direct}, shared {done - direct}); "
          f"companies known {len(rows)}; pages read {conn.execute('SELECT count(*) FROM pages WHERE task_id=?', (task['id'],)).fetchone()[0]}")
    if cover:
        print("type coverage:", cover, "required:", goals)
    labels = {"confirmed": "CONFIRMED", "shared_ok": "CONFIRMED-SHARED", "shared_pending": "SHARED-PENDING", "open": "open", "dropped": "DROPPED"}
    for c, state, pages, kind in rows:
        missing = missing_text(task, state) if kind != "dropped" and kind != "confirmed" else []
        print(f" #{c['id']} [{labels[kind]}] {c['name']} | {c['type'] or '-'} | site={c['site'] or '-'} | pages={pages}"
              + (" | IDENTITY-REVIEW" if c["identity_status"] == "review" else "")
              + (f" | {'; '.join(missing)}" if missing else "")
              + (f" | dropped: {c['drop_reason']}" if kind == "dropped" else ""))
    pending = [r for r in rows if r[3] == "shared_pending"]
    if pending:
        print(f"{len(pending)} object(s) have only a SHARED contact: read their own pages (`--company <id>`) for a direct one; "
              f"after {task['direct_tries']} pages they count as shared, or `fr.py settle` once you truly looked.")
    lacking = [t for t, v in cover.items() if v < goals[t]]
    if done >= task["target"] and not lacking and not pending:
        print("STOP: target reached")
    else:
        print(f"CONTINUE: need {max(0, task['target'] - done)} more confirmed"
              + (f"; type quotas not reached: {', '.join(f'{t} {cover[t]}/{goals[t]}' for t in lacking)}" if lacking else "")
              + ("; finish the direct-contact search of the SHARED-PENDING objects" if pending else ""))


def cmd_next(a):
    conn = connect()
    task = task_row(conn, a.task)
    todo = [r for r in overview(conn, task) if r[3] in ("open", "shared_pending")]
    todo.sort(key=lambda r: (r[3] != "shared_pending", r[2], r[0]["id"]))
    for c, state, pages, kind in todo[: a.count]:
        print(f"#{c['id']} {c['name']} (site {c['site'] or 'unknown'}) pages used {pages}/{task['page_limit']} "
              f"{kind}: {'; '.join(missing_text(task, state))}")
    if not todo:
        print("no open companies: search for new ones")


def cmd_drop(a):
    conn = connect()
    conn.execute("UPDATE companies SET status='dropped', drop_reason=? WHERE id=? AND task_id=?", (a.reason, a.company, a.task))
    conn.commit()
    print(f"company {a.company} dropped: {a.reason}")


def cmd_settle(a):
    """The agent really looked for an own contact and found none: accept the shared one (only if the task allows)."""
    conn = connect()
    task = task_row(conn, a.task)
    if not task["accept_shared"]:
        die("this task requires every object's own contact; shared contacts are not accepted. Drop the object or keep searching.")
    pages = pages_used(conn, a.task, a.company)
    if pages < 2:
        die(f"only {pages} page(s) read for this company with --company; read at least 2 pages (its own page, contacts) first.")
    conn.execute("UPDATE companies SET settled=1 WHERE id=? AND task_id=?", (a.company, a.task))
    conn.commit()
    print(f"company {a.company}: shared contact accepted after {pages} pages ({a.reason})")


def cmd_tasks(a):
    conn = connect()
    for t in conn.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT 5"):
        done = sum(1 for r in overview(conn, t) if counted(r[3]))
        print(f"TASK {t['id']} ({t['created_at']}): confirmed {done}/{t['target']} - {t['text'][:100]}")
    print("Resume with: fr.py summary <id>")


def cmd_summary(a):
    conn = connect()
    task = task_row(conn, a.task)
    print(f"TASK {task['id']}: {task['text']}\ntarget={task['target']} required={task['required']} types={task['types']} "
          f"shared_contacts={'accepted' if task['accept_shared'] else 'not accepted'} output={task['output'] or 'xlsx'}")
    cmd_status(argparse.Namespace(task=a.task))


# --------------------------------------------------------------- xlsx writer
def col(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def sheet_xml(rows):
    out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
    for r, row in enumerate(rows, 1):
        out.append(f'<row r="{r}">')
        for c, value in enumerate(row, 1):
            text = escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(value if value is not None else "")))
            style = ' s="1"' if r == 1 else ""
            out.append(f'<c r="{col(c)}{r}" t="inlineStr"{style}><is><t xml:space="preserve">{text}</t></is></c>')
        out.append("</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def write_xlsx(path, sheets):
    names = list(sheets)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1, len(names) + 1))
                   + "</Types>")
        z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr("xl/workbook.xml", '<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   + "".join(f'<sheet name="{escape(n)[:31]}" sheetId="{i}" r:id="rId{i}"/>' for i, n in enumerate(names, 1)) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(names) + 1))
                   + f'<Relationship Id="rId{len(names) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
        z.writestr("xl/styles.xml", '<?xml version="1.0" encoding="UTF-8"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   '<fonts count="2"><font><sz val="10"/><name val="Arial"/></font><font><b/><sz val="10"/><name val="Arial"/></font></fonts>'
                   '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
                   '<borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
                   '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
                   '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
                   '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
        for i, n in enumerate(names, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", sheet_xml(sheets[n]))


def best_fact(conn, task, company, field, groups=None):
    if field == "name":
        return company["name"], ""
    if field == "type":
        return company["type"], ""
    facts = conn.execute("SELECT * FROM facts WHERE company_id=? AND field=? AND verified=1 ORDER BY id", (company["id"], field)).fetchall()
    if field == "website" and company["site"] and not facts:
        return unwrap_archive(company["site"])[0], ""
    if field in ("phone", "email"):
        accepted = accepted_contact_groups(conn, task, company, field, groups)
        if accepted:
            fact = accepted[0][0][0]
            return fact["value"], fact["url"]
        return "", ""
    return (facts[0]["value"], facts[0]["url"]) if facts else ("", "")


def contact_scope_text(task, state, kind):
    shared = [f for f, (ok, _, others) in state.items() if f.lower() in CONTACT_FIELDS and ok and others]
    if not shared:
        return "собственные контакты объекта"
    return "общий контакт (" + ", ".join(f"{f}: совпадает с {len(state[f][2])} др." for f in shared) + ")"


def writable_dir(preferred):
    """The export folder, or a fallback next to the database when it is not writable (a Permission error
    at the very end of a long collection once cost the finished file)."""
    for candidate in (preferred, os.path.join(os.path.dirname(DB) or ".", "exports")):
        try:
            os.makedirs(candidate, exist_ok=True)
            probe = os.path.join(candidate, ".w")
            open(probe, "w").close()
            os.remove(probe)
            return candidate
        except OSError:
            continue
    raise OSError("no writable folder for the export")


def export_tables(task_id):
    """The result as plain tables: ({sheet name: rows}, confirmed, with_own_contacts, unconfirmed)."""
    conn = connect()
    task = task_row(conn, task_id)
    rows = overview(conn, task)
    required = json.loads(task["required"])
    extra = [f for f in CONTACT_FIELDS + ("address",) if f not in required and conn.execute(
        "SELECT 1 FROM facts WHERE task_id=? AND field=? AND verified=1 LIMIT 1", (task_id, f)).fetchone()]
    fields = [f for f in dict.fromkeys(required + extra) if f not in ("name", "type")]
    def archive_note(company):
        dates = sorted({str(unwrap_archive(f["url"])[1]) for f in conn.execute(
            "SELECT url FROM facts WHERE company_id=? AND verified=1 AND field IN ('phone','email')", (company["id"],))
            if unwrap_archive(f["url"])[1]})
        return f"; из веб-архива (снимок {', '.join(dates)})" if dates else ""

    groups = fact_groups(conn, task_id)
    ok_rows = [[c["name"], c["type"]] + [v for f in fields for v in best_fact(conn, task, c, f, groups)] + [contact_scope_text(task, state, kind) + archive_note(c)]
               for c, state, _, kind in rows if counted(kind)]
    head = ["Название", "Тип"] + [x for f in fields for x in (f, f"{f}: источник")] + ["Контакты"]
    bad = []
    for c, state, pages, kind in rows:
        if counted(kind):
            continue
        bad.append([c["name"], c["type"], c["site"],
                    {"dropped": "отсеяно", "shared_pending": "только общий контакт", "open": "не завершено"}[kind],
                    c["drop_reason"] or "; ".join(missing_text(task, state)), pages])
    evid = [["Компания", "Поле", "Значение", "Источник", "Цитата со страницы", "Цитата найдена на странице",
             "Область контакта", "Принадлежность объекту", "Снимок"]]
    for f in conn.execute("SELECT f.*, c.name FROM facts f JOIN companies c ON c.id=f.company_id WHERE f.task_id=? ORDER BY f.id", (task_id,)):
        evid.append([f["name"], f["field"], f["value"], f["url"], f["quote"],
                     "да" if f["quote_verified"] else "НЕТ: " + (f["note"] or ""), f["scope"] or "-",
                     "да" if f["ownership_verified"] else "нет: " + (f["note"] or "не связано с объектом"),
                     f["snapshot_id"] or "-"])
    direct = sum(1 for r in rows if r[3] == "confirmed")
    summary = [["Показатель", "Значение"], ["Задача", task["text"]], ["Нужно объектов", task["target"]],
               ["Подтверждено", len(ok_rows)], ["из них с собственными контактами", direct],
               ["из них с общим контактом (оператора)", len(ok_rows) - direct],
               ["Обязательные поля", ", ".join(required)],
               ["Подтверждено только по обязательным полям", "да — остальные поля не проверялись, если не указаны"],
               ["Покрытие типов", json.dumps(coverage(task, rows), ensure_ascii=False)], ["Сформировано (UTC)", now()]]
    conn.close()
    tables = {"Результаты": [head] + ok_rows,
              "Не подтверждено": [["Название", "Тип", "Сайт", "Статус", "Причина / чего не хватает", "Страниц прочитано"]] + bad,
              "Доказательства": evid, "Сводка": summary}
    return tables, len(ok_rows), direct, len(bad)


def build_export(task_id, out=None):
    """Writes the xlsx; returns (path, confirmed, with_own_contacts, unconfirmed)."""
    tables, confirmed, direct, bad = export_tables(task_id)
    directory = writable_dir(EXPORTS)
    path = out or os.path.join(directory, f"research_{task_id}_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}_{os.urandom(2).hex()}.xlsx")
    write_xlsx(path, tables)
    return path, confirmed, direct, bad


def csv_safe(value):
    """A cell that a spreadsheet program would read as a formula is turned into text (web data is untrusted)."""
    text = str(value if value is not None else "")
    if text[:1] in ("=", "@") or (text[:1] in ("+", "-") and not re.fullmatch(r"[+\-\d\s()./]+", text)):
        return "'" + text
    return text


def write_csv(path, rows):
    """UTF-8 with BOM and ';' so that Russian Excel opens it correctly."""
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=";")
        for row in rows:
            writer.writerow([csv_safe(v) for v in row])


# ------------------------------------------------------------ Google Sheets
class SheetsError(Exception):
    pass


def spreadsheet_id(url):
    match = SHEET_ID_RE.search(str(url or "").strip())
    return (match.group(1) or match.group(2)) if match else ""


def google_available():
    try:
        import google.oauth2.service_account  # noqa: F401
        import google.auth.transport.requests  # noqa: F401
        return True
    except ImportError:
        return False


def sheets_session():
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    if not os.path.isfile(GOOGLE_SA_FILE):
        raise SheetsError("на сервере не настроен сервисный аккаунт Google")
    try:
        credentials = service_account.Credentials.from_service_account_file(GOOGLE_SA_FILE, scopes=[SHEETS_SCOPE])
    except (ValueError, OSError) as error:
        raise SheetsError(f"не удалось загрузить сервисный аккаунт ({type(error).__name__})")
    return AuthorizedSession(credentials), credentials.service_account_email


def sheets_call(session, email, method, url, **kwargs):
    for attempt in range(4):
        try:
            response = session.request(method, url, timeout=60, **kwargs)
        except Exception as error:
            if attempt < 3:
                time.sleep(2 ** attempt * 2)
                continue
            raise SheetsError(f"сетевая ошибка Google Sheets ({type(error).__name__})") from error
        if response.status_code in (429, 500, 502, 503, 504) and attempt < 3:
            time.sleep(2 ** attempt * 2)
            continue
        break
    if response.status_code == 403:
        raise SheetsError(f"нет прав редактора: откройте доступ к таблице аккаунту {email} с ролью «Редактор»")
    if response.status_code == 404:
        raise SheetsError(f"таблица не найдена или не открыта для аккаунта {email}")
    if response.status_code >= 400:
        try:
            detail = response.json().get("error", {}).get("message", "")
        except ValueError:
            detail = ""
        raise SheetsError(f"Google отклонил запрос ({response.status_code}) {detail[:150]}")
    return response.json() if response.content else {}


def sheets_check(url):
    """Can the service account edit this spreadsheet? Proven by adding and deleting a probe tab."""
    sid = spreadsheet_id(url)
    if not sid:
        raise SheetsError("в ссылке не найден идентификатор таблицы")
    session, email = sheets_session()
    meta = sheets_call(session, email, "GET", f"{SHEETS_API}/{sid}?fields=properties.title")
    probe = "fr-probe-" + os.urandom(3).hex()
    sheet_id = None
    try:
        made = sheets_call(session, email, "POST", f"{SHEETS_API}/{sid}:batchUpdate",
                           json={"requests": [{"addSheet": {"properties": {"title": probe}}}]})
        sheet_id = made["replies"][0]["addSheet"]["properties"]["sheetId"]
    except (KeyError, IndexError, TypeError) as error:
        raise SheetsError("Google Sheets вернул неожиданный ответ при проверке прав") from error
    finally:
        if sheet_id is not None:
            with contextlib.suppress(Exception):
                sheets_call(session, email, "POST", f"{SHEETS_API}/{sid}:batchUpdate",
                            json={"requests": [{"deleteSheet": {"sheetId": sheet_id}}]})
    return meta.get("properties", {}).get("title", ""), email


def check_sheets_access(url):
    """(ok, message). In-process when the Google libraries are importable, else through the interpreter that has them."""
    try:
        if google_available():
            title, email = sheets_check(url)
            return True, f"таблица «{title}» доступна для записи аккаунту {email}"
        if not os.path.exists(VENV_PYTHON):
            return False, "на сервере нет библиотек Google"
        done = subprocess.run([VENV_PYTHON, os.path.abspath(__file__), "sheets-check", url], capture_output=True, text=True,
                              timeout=180, env=dict(os.environ))
        text = (done.stdout or "").strip()
        if text.startswith("SHEETS OK"):
            return True, text[len("SHEETS OK:"):].strip()
        reason = text.split("SHEETS ACCESS PROBLEM:", 1)[-1].splitlines()[0].strip() if "SHEETS ACCESS PROBLEM" in text else "проверка не удалась"
        return False, reason
    except SheetsError as error:
        return False, str(error)
    except Exception as error:
        return False, f"проверка не удалась ({type(error).__name__})"


def clean_cell(value):
    return str(value if value is not None else "")[:CELL_LIMIT]


def sheets_push(task_id, url):
    """New tabs in the user's spreadsheet (nothing existing is touched). Values are written as plain text (RAW)."""
    sid = spreadsheet_id(url)
    if not sid:
        raise SheetsError("в ссылке не найден идентификатор таблицы")
    tables, confirmed, direct, bad = export_tables(task_id)
    session, email = sheets_session()
    stamp = dt.datetime.now().strftime("%d.%m %H-%M-%S")
    first_link = ""
    created = []
    try:
        for name in ("Результаты", "Не подтверждено", "Доказательства"):
            rows = tables[name]
            if name != "Результаты" and len(rows) < 2:
                continue
            title = f"{name} #{task_id} {stamp}"[:95]
            width = max(len(r) for r in rows)
            made = sheets_call(session, email, "POST", f"{SHEETS_API}/{sid}:batchUpdate", json={"requests": [{"addSheet": {"properties": {
                "title": title, "gridProperties": {"rowCount": max(len(rows), 2), "columnCount": width,
                                                   "frozenRowCount": 1}}}}]})
            sheet_id = made["replies"][0]["addSheet"]["properties"]["sheetId"]
            created.append(sheet_id)
            quoted = "'" + title.replace("'", "''") + "'"
            start, size, batch = 0, 0, []
            for index, row in enumerate(rows):
                cells = [clean_cell(v) for v in row]
                weight = sum(len(c) for c in cells) + 8 * len(cells)
                if batch and (len(batch) >= 500 or size + weight > 1_500_000):
                    sheets_call(session, email, "POST", f"{SHEETS_API}/{sid}/values:batchUpdate", json={
                        "valueInputOption": "RAW", "data": [{"range": f"{quoted}!A{start + 1}", "values": batch}]})
                    start, size, batch = index, 0, []
                batch.append(cells)
                size += weight
            if batch:
                sheets_call(session, email, "POST", f"{SHEETS_API}/{sid}/values:batchUpdate", json={
                    "valueInputOption": "RAW", "data": [{"range": f"{quoted}!A{start + 1}", "values": batch}]})
            sheets_call(session, email, "POST", f"{SHEETS_API}/{sid}:batchUpdate", json={"requests": [{"repeatCell": {
                "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}}, "fields": "userEnteredFormat.textFormat.bold"}}]})
            if not first_link:
                first_link = f"https://docs.google.com/spreadsheets/d/{sid}/edit#gid={sheet_id}"
    except Exception as error:
        for sheet_id in reversed(created):
            with contextlib.suppress(Exception):
                sheets_call(session, email, "POST", f"{SHEETS_API}/{sid}:batchUpdate",
                            json={"requests": [{"deleteSheet": {"sheetId": sheet_id}}]})
        if isinstance(error, SheetsError):
            raise
        raise SheetsError(f"неожиданный ответ Google Sheets ({type(error).__name__})") from error
    return {"url": first_link, "confirmed": confirmed, "unconfirmed": bad}


def push_sheets(task_id, url):
    """In-process when the Google libraries are importable, otherwise through the interpreter that has them."""
    if google_available():
        return sheets_push(task_id, url)
    if not os.path.exists(VENV_PYTHON):
        raise SheetsError("на сервере нет библиотек Google")
    done = subprocess.run([VENV_PYTHON, os.path.abspath(__file__), "sheets-push", str(task_id), "--url", url],
                          capture_output=True, text=True, timeout=1800, env=dict(os.environ))
    lines = [x for x in (done.stdout or "").splitlines() if x.startswith("{")]
    if not lines:
        raise SheetsError("запись в Google Таблицу не удалась")
    result = json.loads(lines[-1])
    if not result.get("ok"):
        raise SheetsError(result.get("error", "ошибка записи"))
    return result


def deliver(task_id, fmt=None, url=None, out=None):
    """Writes the result in the format the user chose. Google Sheets falls back to an Excel file with the reason."""
    conn = connect()
    task = task_row(conn, task_id)
    fmt = fmt or task["output"] or "xlsx"
    url = url or task["sheet_url"] or ""
    conn.close()
    result = {"format": fmt, "files": [], "link": "", "note": ""}
    if fmt == "sheets":
        try:
            info = push_sheets(task_id, url)
            result.update(link=info["url"], confirmed=info["confirmed"], unconfirmed=info["unconfirmed"])
            tables, confirmed, direct, bad = export_tables(task_id)
            result["direct"] = direct
            return result
        except SheetsError as error:
            result["note"] = f"В Google Таблицу записать не удалось: {error}. Вместо этого файл Excel."
            fmt = "xlsx"
    if fmt == "csv":
        tables, confirmed, direct, bad = export_tables(task_id)
        directory = writable_dir(EXPORTS)
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + os.urandom(2).hex()
        main = out or os.path.join(directory, f"research_{task_id}_{stamp}.csv")
        write_csv(main, tables["Результаты"])
        files = [main]
        if len(tables["Доказательства"]) > 1:
            evidence = os.path.splitext(main)[0] + "_evidence.csv"
            write_csv(evidence, tables["Доказательства"])
            files.append(evidence)
        result.update(files=files, confirmed=confirmed, direct=direct, unconfirmed=bad)
        return result
    path, confirmed, direct, bad = build_export(task_id, out)
    result.update(files=[path], confirmed=confirmed, direct=direct, unconfirmed=bad, format="xlsx")
    return result


def cmd_export(a):
    result = deliver(a.task, a.format, a.sheet_url, a.out)
    print(f"EXPORTED {result['confirmed']} confirmed ({result.get('direct', 0)} with own contacts), {result['unconfirmed']} unconfirmed")
    if result["note"]:
        print("NOTE:", result["note"])
    if result["link"]:
        print(f"GOOGLE SHEET written: {result['link']}\nSend this link to the user (new tabs were added to their table).")
    for path in result["files"]:
        print(f"Send it to the user with a line:\nMEDIA:{path}")


def running_in_venv():
    """Compared by environment, not by interpreter file: the venv's python is a symlink to the base interpreter,
    so the executable path alone cannot tell them apart (this once made `sheets-info` fail for the bot)."""
    root = os.path.dirname(os.path.dirname(VENV_PYTHON))
    return os.path.realpath(sys.prefix) == os.path.realpath(root)


def reexec_with_google():
    """Run the same command with the interpreter that has the Google libraries."""
    if os.path.exists(VENV_PYTHON) and not running_in_venv():
        done = subprocess.run([VENV_PYTHON, os.path.abspath(__file__)] + sys.argv[1:], env=dict(os.environ))
        sys.exit(done.returncode)
    die("Google libraries are not available on this server")


def cmd_sheets_info(a):
    """The service account e-mail the user must give editor access to."""
    if not google_available():
        reexec_with_google()
    try:
        _, email = sheets_session()
    except SheetsError as error:
        die(str(error))
    print(f"SERVICE ACCOUNT: {email}\nAsk the user to open the table -> Share -> add this address with the role Editor.")


def cmd_sheets_check(a):
    if not google_available():
        reexec_with_google()
    try:
        title, email = sheets_check(a.url)
    except SheetsError as error:
        print(f"SHEETS ACCESS PROBLEM: {error}\nTell the user exactly this, wait for their confirmation and check again.")
        return
    print(f"SHEETS OK: таблица «{title}» доступна для записи аккаунту {email}")


def cmd_sheets_push(a):
    try:
        result = sheets_push(a.task, a.url)
        print(json.dumps(dict(result, ok=True), ensure_ascii=False))
    except SheetsError as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))


# ------------------------------------------------------- background batch runs
def notify_target():
    try:
        return open(NOTIFY_FILE, encoding="utf-8").read().strip()
    except OSError:
        return ""


def notify(text, target=None):
    target = target or notify_target()
    if not target:
        return False
    try:
        override = json_command("FR_NOTIFY_COMMAND")
        if override:
            used = any("{text}" in part for part in override)
            command = [part.replace("{target}", target).replace("{text}", text) for part in override]
            if not used:
                command.append(text)
        elif active_platform() == "hermes" and HERMES:
            command = [HERMES, "send", "-t", target, "-q", text]
        elif active_platform() == "openclaw" and OPENCLAW:
            media, body = [], []
            for line in text.splitlines():
                if line.startswith("MEDIA:") and line[6:].strip():
                    media.append(line[6:].strip())
                else:
                    body.append(line)
            command = [OPENCLAW, "message", "send"]
            if OPENCLAW_CHANNEL:
                command += ["--channel", OPENCLAW_CHANNEL]
            if OPENCLAW_ACCOUNT:
                command += ["--account", OPENCLAW_ACCOUNT]
            command += ["--target", target]
            if "\n".join(body).strip():
                command += ["--message", "\n".join(body).strip()]
            for path in media:
                command += ["--media", path]
        else:
            return False
        done = subprocess.run(command, capture_output=True, text=True, timeout=120)
        return done.returncode == 0
    except Exception:
        return False


def run_hermes(prompt, timeout):
    """Run one fresh batch turn through Hermes, OpenClaw, or a configured argv command."""
    env = dict(os.environ, FR_WORKER="1")
    try:
        override = json_command("FR_AGENT_COMMAND")
        stdin = prompt
        if override:
            used = any("{prompt}" in part for part in override)
            command = [part.replace("{prompt}", prompt) for part in override]
            stdin = None if used else prompt
        elif active_platform() == "hermes" and HERMES:
            command = [HERMES, "chat", "--query-file", "-", "-s", "field-research"]
        elif active_platform() == "openclaw" and OPENCLAW:
            session = f"field-research-{os.getpid()}-{os.urandom(4).hex()}"
            command = [OPENCLAW, "agent", "--agent", OPENCLAW_AGENT, "--session-key", session,
                       "--message-file", "-"]
            stdin = "$field-research\n" + prompt
            env.pop("OPENCLAW_SHELL", None)
        else:
            raise RuntimeError("no Hermes/OpenClaw agent CLI found; set FR_AGENT_COMMAND")
        done = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=timeout, env=env)
        if done.returncode:
            raise RuntimeError(f"agent batch failed with exit code {done.returncode}")
        return (done.stdout or "")[-300:]
    except subprocess.TimeoutExpired:
        return "batch timed out"


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def pid_path(task_id):
    return os.path.join(RUN_DIR, f"task_{task_id}.pid")


def batch_prompt(task, done, batch):
    return (f"Используй навык field-research. Это ФОНОВАЯ ПОРЦИЯ сбора: продолжай ЗАДАНИЕ {task['id']} "
            f"(новое не создавай, `fr.py run` не запускай, пользователю не пиши, export не делай). "
            f"Сначала `fr.py summary {task['id']}`. Подтверждено сейчас {done} из {task['target']}. "
            f"Найди ещё около {batch} новых подтверждённых объектов и остановись. Исходное задание пользователя: {task['text']} "
            f"Если задание не ограничивает регион, бери РАЗНЫЕ регионы и города, не набирай объекты из одного места. "
            f"Ищи конкретные объекты, не списки и каталоги; у каждого нужен собственный источник по каждому обязательному полю. "
            f"Объект засчитывается, только когда подтверждены все обязательные поля. В конце ответь одной строкой: сколько подтверждено всего.")


def task_progress(conn, task):
    rows = overview(conn, task)
    done = sum(1 for r in rows if counted(r[3]))
    cover = coverage(task, rows)
    goals = coverage_goals(task)
    # objects that still wait for an own contact are simply not counted; they must not keep a finished task running
    finished = done >= task["target"] and not [t for t, v in cover.items() if v < goals[t]]
    return done, finished


def snapshot(task_id):
    """Fresh connection per look: the background loop lives for hours while other processes write."""
    conn = connect()
    try:
        task = dict(task_row(conn, task_id))
        done, finished = task_progress(conn, task)
        return task, done, finished
    finally:
        conn.close()
        if conn in OPEN:
            OPEN.remove(conn)


def drive(task_id, batch=BATCH_DEFAULT, max_batches=0, batch_timeout=3000, stall_limit=2):
    task, _, _ = snapshot(task_id)
    max_batches = max_batches or max(6, -(-task["target"] // batch) * 2)
    if not notify(f"Принял задачу, собираю в фоне порциями (задание {task_id}, цель {task['target']}). "
                  f"Чат свободен, файл пришлю целиком, когда соберу."):
        raise RuntimeError("background delivery is not configured or the first notification failed")
    stalled = 0
    for number in range(1, max_batches + 1):
        task, before, finished = snapshot(task_id)
        if finished:
            break
        try:
            run_hermes(batch_prompt(task, before, batch), batch_timeout)
        except Exception as error:
            notify(f"Фоновый сбор задания {task_id} остановлен из-за ошибки запуска агента: {type(error).__name__}. "
                   "Данные сохранены; проверьте `field-research runs` и журнал процесса.")
            raise
        _, after, finished = snapshot(task_id)
        if not notify(f"Порция {number}: подтверждено {after} из {task['target']}."):
            raise RuntimeError("progress notification failed; collection stopped to avoid silent completion")
        stalled = 0 if after > before else stalled + 1
        if finished or stalled >= stall_limit:
            break
    _, _, finished = snapshot(task_id)
    try:
        result = deliver(task_id)
    except Exception as error:
        notify(f"Сбор завершён, но выгрузить результат не удалось: {type(error).__name__}. Данные сохранены в базе (задание {task_id}), "
               f"напишите «выгрузи задание {task_id}».")
        raise
    confirmed = result["confirmed"]
    verdict = "Готово" if finished else "Остановился раньше цели (поиск перестал давать новые подтверждённые объекты)"
    text = f"{verdict}: подтверждено {confirmed} из {task['target']}, не подтверждено {result['unconfirmed']}."
    if result["note"]:
        text += "\n" + result["note"]
    if result["link"]:
        text += f"\nGoogle Таблица (добавлены новые вкладки): {result['link']}"
    for path in result["files"]:
        text += f"\nMEDIA:{path}"
    if not notify(text):
        raise RuntimeError("final result was created but delivery failed")
    return confirmed, finished


def cmd_run(a):
    """Start a long collection in the background so the chat stays free."""
    if os.environ.get("FR_WORKER"):
        die("`run` is not available inside a background batch session.")
    if not notify_target():
        die(f"background delivery target is missing; put the chat/user target in {NOTIFY_FILE}")
    platform = active_platform()
    if not json_command("FR_AGENT_COMMAND"):
        executable = HERMES if platform == "hermes" else OPENCLAW if platform == "openclaw" else ""
        if not executable_ready(executable):
            die(f"{platform} agent CLI is unavailable; run `field-research doctor`")
    conn = connect()
    task = task_row(conn, a.task)
    if task["output"] == "sheets":
        ok, message = check_sheets_access(task["sheet_url"])
        if not ok:
            die(f"SHEETS ACCESS PROBLEM: {message}. The background run was NOT started. Tell the user exactly this and "
                f"start it again with `fr.py run {a.task}` after they fix the access.")
    os.makedirs(RUN_DIR, exist_ok=True)
    try:
        running = pid_alive(int(open(pid_path(a.task)).read().strip()))
    except (OSError, ValueError):
        running = False
    if running:
        print(f"Task {a.task} is already running in the background (see `fr.py runs`).")
        return
    log = open(os.path.join(RUN_DIR, f"task_{a.task}.log"), "a")
    process = subprocess.Popen([sys.executable, os.path.abspath(__file__), "drive", str(a.task), "--batch", str(a.batch),
                                "--max-batches", str(a.max_batches)], stdout=log, stderr=log, start_new_session=True,
                               env=dict(os.environ, FR_WORKER="1"))
    open(pid_path(a.task), "w").write(str(process.pid))
    print(f"STARTED background collection for task {a.task} (target {task['target']}, batches of {a.batch}). "
          f"The user is notified after each batch and gets the Excel at the end. "
          f"Reply to the user now with one short message and do not search anything else for this task in this chat.")


def cmd_drive(a):
    try:
        drive(a.task, a.batch, a.max_batches)
    finally:
        with contextlib.suppress(OSError):
            os.remove(pid_path(a.task))


def cmd_runs(a):
    conn = connect()
    for t in conn.execute("SELECT * FROM tasks ORDER BY id DESC LIMIT 5"):
        try:
            running = pid_alive(int(open(pid_path(t["id"])).read().strip()))
        except (OSError, ValueError):
            running = False
        done, _ = task_progress(conn, t)
        print(f"TASK {t['id']}: {done}/{t['target']} {'RUNNING in background' if running else 'not running'} - {t['text'][:70]}")


def cmd_doctor(a):
    """Local, non-network readiness check. It never reads credentials or modifies research rows."""
    problems = []
    for label, path in (("state", FR_HOME), ("exports", EXPORTS), ("runs", RUN_DIR)):
        try:
            os.makedirs(path, exist_ok=True)
            probe = os.path.join(path, ".write-test")
            with open(probe, "w", encoding="utf-8") as handle:
                handle.write("ok")
            os.remove(probe)
            print(f"OK {label}: {path}")
        except OSError as error:
            problems.append(f"{label} is not writable: {path} ({type(error).__name__})")
    platform = active_platform()
    print(f"INFO platform: {platform}")
    if platform == "hermes":
        if executable_ready(HERMES):
            print(f"OK agent CLI: {HERMES}")
        else:
            problems.append("Hermes was selected but its executable is missing")
    elif platform == "openclaw":
        if executable_ready(OPENCLAW):
            print(f"OK agent CLI: {OPENCLAW}")
        else:
            problems.append("OpenClaw was selected but its executable is missing")
    elif json_command("FR_AGENT_COMMAND"):
        print("OK agent CLI: custom FR_AGENT_COMMAND")
    else:
        problems.append("Hermes/OpenClaw CLI not found; manual collection works, background batches do not")
    if notify_target():
        print("OK background delivery target: configured")
    else:
        print(f"INFO background delivery: not configured ({NOTIFY_FILE}); manual collection remains available")
    if AGENT_BROWSER and os.path.isfile(AGENT_BROWSER):
        print(f"OK JavaScript browser: {AGENT_BROWSER}")
    else:
        print("INFO JavaScript browser: not found (HTTP reader remains available)")
    if os.path.isfile(GOOGLE_SA_FILE):
        print(f"INFO Google service account: configured at {GOOGLE_SA_FILE}")
        if not google_available() and not os.path.isfile(VENV_PYTHON):
            problems.append("Google service account exists but google-auth is unavailable")
    else:
        print("INFO Google Sheets: not configured (XLSX and CSV remain available)")
    print(f"INFO SQLite: {sqlite3.sqlite_version}; Python: {sys.version.split()[0]}")
    if problems:
        for problem in problems:
            print("PROBLEM:", problem)
        raise SystemExit(1)
    print("READY")


def build_parser():
    p = argparse.ArgumentParser(prog="fr.py", description=__doc__.split("\n")[0])
    p.add_argument("--version", action="version", version=f"field-research {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("new"); s.add_argument("text"); s.add_argument("--target", type=int, required=True)
    s.add_argument("--required", default="name,type,phone"); s.add_argument("--types", default="")
    s.add_argument("--entity-mode", choices=("auto", "company", "branch"), default="auto",
                   help="what one result row represents; branch mode requires operator/address evidence")
    s.add_argument("--type-targets", default="", help="exact quotas, e.g. 'ТЭЦ=10,ПМЭС=10'")
    s.add_argument("--page-limit", type=int, default=PAGE_LIMIT_DEFAULT)
    s.add_argument("--accept-shared", action="store_true", help="a shared (operator) contact may be accepted as a flagged fallback")
    s.add_argument("--direct-tries", type=int, default=DIRECT_TRIES_DEFAULT)
    s.add_argument("--output", choices=OUTPUTS, default="xlsx", help="where the result goes: xlsx, csv or sheets")
    s.add_argument("--sheet-url", default="", help="link to the user's Google table (for --output sheets)"); s.set_defaults(fn=cmd_new)
    s = sub.add_parser("add"); s.add_argument("task", type=int); s.add_argument("name"); s.add_argument("--type", default="")
    s.add_argument("--site", default=""); s.add_argument("--identifier", default="")
    s.add_argument("--operator-id", default=""); s.add_argument("--address", default="")
    s.add_argument("--entity-key", default="", help="stable source/card ID for idempotent imports; not a semantic name match")
    s.set_defaults(fn=cmd_add)
    s = sub.add_parser("known", help="find semantically identified entities from earlier campaigns")
    s.add_argument("query"); s.add_argument("--limit", type=int, default=10); s.set_defaults(fn=cmd_known)
    s = sub.add_parser("read"); s.add_argument("task", type=int); s.add_argument("url"); s.add_argument("--company", type=int)
    s.add_argument("--chars", type=int, default=SHOW_CHARS); s.add_argument("--refresh", action="store_true",
                   help="download again and create a new immutable snapshot instead of reusing the cache"); s.set_defaults(fn=cmd_read)
    s = sub.add_parser("find"); s.add_argument("task", type=int); s.add_argument("url"); s.add_argument("word")
    s.add_argument("--max", type=int, default=5); s.set_defaults(fn=cmd_find)
    s = sub.add_parser("links"); s.add_argument("url"); s.add_argument("--max", type=int, default=15); s.set_defaults(fn=cmd_links)
    s = sub.add_parser("fact"); s.add_argument("task", type=int); s.add_argument("company", type=int)
    s.add_argument("--field", required=True); s.add_argument("--value", required=True); s.add_argument("--url", required=True)
    s.add_argument("--quote", required=True); s.add_argument("--fragment", default="",
                   help="exact object/card fragment containing both identity and the contact")
    s.add_argument("--scope", choices=("object", "branch", "parent", "header", "footer", "page", "unknown"), default="object")
    s.add_argument("--owner", default="", help="semantic owner claimed by the model; must be supported by the fragment")
    s.set_defaults(fn=cmd_fact)
    s = sub.add_parser("review-pack", help="show evidence cards from saved snapshots without network access")
    s.add_argument("task", type=int); s.add_argument("--company", type=int); s.set_defaults(fn=cmd_review_pack)
    for name, fn in (("status", cmd_status), ("summary", cmd_summary)):
        s = sub.add_parser(name); s.add_argument("task", type=int); s.set_defaults(fn=fn)
    s = sub.add_parser("tasks"); s.set_defaults(fn=cmd_tasks)
    s = sub.add_parser("next"); s.add_argument("task", type=int); s.add_argument("--count", type=int, default=5); s.set_defaults(fn=cmd_next)
    s = sub.add_parser("drop"); s.add_argument("task", type=int); s.add_argument("company", type=int)
    s.add_argument("--reason", required=True); s.set_defaults(fn=cmd_drop)
    s = sub.add_parser("settle"); s.add_argument("task", type=int); s.add_argument("company", type=int)
    s.add_argument("--reason", required=True); s.set_defaults(fn=cmd_settle)
    s = sub.add_parser("export"); s.add_argument("task", type=int); s.add_argument("--out")
    s.add_argument("--format", choices=OUTPUTS, default=None, help="default: the task's chosen output")
    s.add_argument("--sheet-url", default=None); s.set_defaults(fn=cmd_export)
    s = sub.add_parser("sheets-info"); s.set_defaults(fn=cmd_sheets_info)
    s = sub.add_parser("sheets-check"); s.add_argument("url"); s.set_defaults(fn=cmd_sheets_check)
    s = sub.add_parser("sheets-push"); s.add_argument("task", type=int); s.add_argument("--url", required=True); s.set_defaults(fn=cmd_sheets_push)
    for name, fn in (("run", cmd_run), ("drive", cmd_drive)):
        s = sub.add_parser(name); s.add_argument("task", type=int); s.add_argument("--batch", type=int, default=BATCH_DEFAULT)
        s.add_argument("--max-batches", type=int, default=0, help="0 = twice the batches the target needs"); s.set_defaults(fn=fn)
    s = sub.add_parser("runs"); s.set_defaults(fn=cmd_runs)
    s = sub.add_parser("doctor", help="check local installation without network access"); s.set_defaults(fn=cmd_doctor)
    return p


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser().parse_args(argv or ["-h"])
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        args.fn(args)
    finally:
        while OPEN:
            OPEN.pop().close()


if __name__ == "__main__":
    main()
