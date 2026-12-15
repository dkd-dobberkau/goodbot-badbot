"""
goodbot-badbot.com — AI Crawler robots.txt compliance monitor
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import aiomysql
import http_sfv
import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from http_message_signatures import (
    HTTPMessageVerifier,
    HTTPSignatureKeyResolver,
    algorithms,
)

from app import blog, botverify, catalog, facts, legal, mcp, search, spoofing

# The UA taxonomy lives in app.bots. identify_bot and KNOWN_BOTS are re-exported
# here because both are part of this module's established import surface.
from app.bots import (  # noqa: F401  (re-exported)
    CLASS_BROWSER_UA,
    CLASS_LABELS,
    CLASS_ORDER,
    CLASS_SELF,
    CLASS_UNKNOWN,
    KNOWN_BOTS,
    SELF_TOOLING_UA_MARKERS,
    classify_ua,
    identify_bot,
    is_self_tooling,
)

# Hard caps to keep oversized inputs from blowing past column limits or
# bloating the DB. VARCHAR(512) is the path column; UA TEXT is generous.
MAX_PATH_LEN = 500
MAX_UA_LEN = 1024

# Rate-limit rules: (path-prefix, requests-per-minute). First match wins.
# Honeypots and static-content routes are protected separately because a
# honeypot flood should not eat the budget for legit /robots.txt or /api/stats
# traffic from the same IP.
RATE_LIMIT_RULES = (
    ("/api/stats",              60),
    ("/robots.txt",             60),
    ("/sitemap.xml",            60),
    ("/llms.txt",               60),
    ("/blog",                   60),
    ("/feed.xml",               60),
    ("/facts",                  60),
    ("/bots",                   60),
    ("/api/bots",               60),
    ("/AGENTS.md",              60),
    ("/agents.md",              60),
    ("/.well-known/agents.md",  60),
    ("/.well-known/api-catalog", 60),
    ("/.well-known/ai-catalog.json", 60),
    ("/.well-known/mcp-server", 60),
    ("/mcp",                    60),
    ("/openapi.json",           60),
    ("/.well-known/http-message-signatures-directory", 60),
    ("/do-not-crawl",           30),
    ("/private",                30),
    ("/honeypot",               30),
    ("/training-data-forbidden", 30),
    ("/no-ai-allowed",          30),
    ("/robots-test",            30),
    # Searches are never deduplicated (each query is a signal), so this is
    # the only thing bounding how fast one client can add rows.
    ("/search",                 30),
)

SITE_BASE_URL = "https://goodbot-badbot.com"

# Honeypot paths (blocked in robots.txt)
HONEYPOT_PATHS = [
    "/do-not-crawl",
    "/private",
    "/honeypot",
    "/training-data-forbidden",
    "/no-ai-allowed",
    "/robots-test",
]

# Agent/LLM discovery files an agent deliberately fetches to learn how to use
# the site — distinct from honeypots (violations) and from robots/sitemap
# (generic crawler meta). Reads here are the "Discovery Reads" dashboard
# signal. AGENTS_MD_PATHS is the subset served by the agents_md handler; the
# three probe locations are kept separate so we can see which one agents reach
# for, but the dashboard sums them under one "agents.md" column.
AGENTS_MD_PATHS = ("/AGENTS.md", "/agents.md", "/.well-known/agents.md")
DISCOVERY_PATHS = ("/llms.txt", *AGENTS_MD_PATHS)

# API-catalog surface (RFC 9264 linkset + its OpenAPI description). Reads here
# are a third, distinct Discovery signal: not "did the bot read a hint" but
# "did the bot use the explicitly offered machine interface instead of
# scraping". It is an OFFER, not a rule — ignoring it is never a violation —
# so these paths feed Discovery Reads only, never the honeypot/verdict logic.
API_CATALOG_PATHS = ("/.well-known/api-catalog", "/openapi.json")

# Agentic Resource Discovery (ARD) manifest. Same category as the api-catalog —
# an offer, never a rule — but a distinct kind of offer: the RFC 9264 catalog
# above is found by an agent that already knows this site, whereas the ARD
# manifest is what gets the site into agent-facing registries so it can be
# discovered in the first place. Kept as its own path/column so reads by ARD
# registry crawlers are visible on this measurement site, rather than being
# folded into catalog_reads. See dri.es "Agentic Resource Discovery".
ARD_CATALOG_PATHS = ("/.well-known/ai-catalog.json",)
# The AI Catalog spec's own media type (spec section "Media Type"); plain
# application/json was what this site served before that was checked.
AI_CATALOG_MEDIA_TYPE = "application/ai-catalog+json"

# MCP endpoint. A fifth Discovery signal, and the only one that is an
# *invocation* surface rather than a document: everything above is something an
# agent reads, this is something an agent calls. MCP has no discovery
# specification — nothing tells an agent that /mcp exists — so it is announced
# only in the ARD manifest, llms.txt and agents.md, and deliberately left out of
# the homepage Link header. That asymmetry is the experiment: a bot that hits
# /mcp having never read a discovery file guessed the path; one that reads
# ai-catalog.json first followed an advertisement. Both are logged under the
# same path, so the two cases are separated by query, not by schema.
MCP_PATHS = ("/mcp",)

# MCP discovery manifest (draft-serra-mcp-discovery-uri-04). A sixth discovery
# signal and a direct answer to the asymmetry described above: MCP was the one
# interface here that no specification told an agent how to find. One now
# exists — an individual Internet-Draft with no IETF standing, expiring in
# September 2026 — so the site publishes it and measures whether anything ever
# asks. Kept in its own column rather than folded into the ARD catalog: they
# are two different manifests, and merging distinct surfaces into one number is
# the exact mistake the Discovery Reads split was written to undo.
#
# /mcp/server-card is the SEP-2127 Server Card, at the location that spec
# reserves (`<streamable-http-url>/server-card`). Both documents answer the same
# question — where is the MCP server, how do I connect — so they share the
# column the way the three agents.md locations do, and are told apart by path
# in a query.
MCP_MANIFEST_PATHS = ("/.well-known/mcp-server", "/mcp/server-card")


DB_CONFIG = {
    "host":     os.getenv("MYSQL_HOST", "127.0.0.1"),
    "port":     int(os.getenv("MYSQL_PORT", "3306")),
    "db":       os.getenv("MYSQL_DB", "goodbot"),
    "user":     os.getenv("MYSQL_USER", "root"),
    "password": os.getenv("MYSQL_PASSWORD", ""),
    "charset":  "utf8mb4",
    "autocommit": True,
}


# Uvicorn configures the root logger; this module just borrows it so startup
# warnings land in the same container log as everything else.
log = logging.getLogger("goodbot")


# Salt for the visitor-IP hash. An unsalted SHA-256 of an IPv4 address is not
# anonymisation: the whole address space is 2^32, so a rainbow table over it is
# minutes of work and the digest maps straight back to the address. With a salt
# the stored value is a pseudonym instead — still personal data under the GDPR,
# but not trivially reversible by anyone who obtains the table.
#
# Set IP_HASH_SALT in the environment and keep it stable: changing it makes old
# and new rows incomparable, so COUNT(DISTINCT ip_hash) will double-count any
# caller seen on both sides of the change.
IP_HASH_SALT = os.getenv("IP_HASH_SALT", "")
if not IP_HASH_SALT:
    # Random per-process rather than empty: an accidental deploy without the
    # variable degrades distinct-IP counts (each restart starts a new pseudonym
    # space) instead of silently reverting to reversible digests.
    IP_HASH_SALT = secrets.token_hex(16)
    log.warning(
        "IP_HASH_SALT is not set; generated an ephemeral salt. "
        "Distinct-IP counts will not be comparable across restarts."
    )

# How long a visit row is kept. Art. 5(1)(e) GDPR requires a limit, and the
# question this site asks — how do automated callers behave over time — is
# answerable within half a year.
VISIT_RETENTION_DAYS = int(os.getenv("VISIT_RETENTION_DAYS", "180"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS visits (
    id               BIGINT UNSIGNED PRIMARY KEY AUTO_INCREMENT,
    ts               DATETIME(6) NOT NULL,
    path             VARCHAR(512) NOT NULL,
    user_agent       TEXT,
    bot_key          VARCHAR(64),
    bot_name         VARCHAR(64),
    operator         VARCHAR(64),
    ip_hash          CHAR(16),
    is_honeypot      TINYINT(1) NOT NULL DEFAULT 0,
    signature_status VARCHAR(16) NULL,
    method           VARCHAR(8) NULL,
    ip_verdict       VARCHAR(16) NULL,
    KEY idx_visits_bot_name (bot_name),
    KEY idx_visits_is_honeypot_ts (is_honeypot, ts)
) ENGINE=InnoDB CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""

# Columns added after the table first shipped. MySQL has no ADD COLUMN IF NOT
# EXISTS, so probe information_schema before attempting each ALTER — the
# production DB volume persists across deploys, while fresh dev DBs get the
# columns from SCHEMA above and skip every ALTER.
ADDED_COLUMNS = (
    ("signature_status", "ALTER TABLE visits ADD COLUMN signature_status VARCHAR(16) NULL"),
    ("method", "ALTER TABLE visits ADD COLUMN method VARCHAR(8) NULL"),
    ("ip_verdict", "ALTER TABLE visits ADD COLUMN ip_verdict VARCHAR(16) NULL"),
)


async def _ensure_added_columns(cur):
    for column, ddl in ADDED_COLUMNS:
        await cur.execute(
            """
            SELECT COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'visits'
              AND COLUMN_NAME = %s
            """,
            (column,),
        )
        if (await cur.fetchone())[0] == 0:
            await cur.execute(ddl)


async def log_visit(
    pool,
    path: str,
    user_agent: str,
    ip: str,
    is_honeypot: bool,
    signature_status: str | None = None,
    method: str | None = None,
):
    path = (path or "")[:MAX_PATH_LEN]
    user_agent = (user_agent or "")[:MAX_UA_LEN]
    # Our own deploy/verification probes are not visitors. Dropping them here —
    # the single choke point every call site funnels through, honeypots
    # included — keeps the dashboard from measuring itself.
    if is_self_tooling(user_agent):
        return
    method = (method or "")[:8].upper() or None
    bot_key, bot_name, operator = identify_bot(user_agent)
    ip_hash = hashlib.sha256((IP_HASH_SALT + ip).encode()).hexdigest()[:16]
    ts = datetime.now(timezone.utc).replace(tzinfo=None)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """INSERT INTO visits
                   (ts, path, user_agent, bot_key, bot_name, operator, ip_hash, is_honeypot,
                    signature_status, method)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (ts, path, user_agent, bot_key, bot_name, operator, ip_hash, int(is_honeypot),
                 signature_status, method),
            )
            visit_id = cur.lastrowid
    if bot_key:
        # The IP is only in memory now, so bot-verify is asked now, but
        # after the response path: the row gets its answer a moment later.
        task = asyncio.create_task(_record_ip_verdict(pool, visit_id, ip, bot_key))
        _verdict_tasks.add(task)
        task.add_done_callback(_verdict_tasks.discard)


# Running verdict lookups; held so they are not garbage-collected mid-flight.
_verdict_tasks: set[asyncio.Task] = set()


async def _record_ip_verdict(pool, visit_id: int, ip: str, bot_key: str):
    """Store bot-verify's answer for the visit's IP and named bot, if any."""
    try:
        verdict = await botverify.verifier.verdict(ip, bot_key)
        if verdict is None:
            return
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute("UPDATE visits SET ip_verdict = %s WHERE id = %s", (verdict, visit_id))
    except Exception:
        logging.getLogger(__name__).exception("storing the IP verdict failed")


# Dedup meta-visits (robots.txt, sitemap.xml) per (path, method, bot-identity)
# within a TTL window so an HN-hug doesn't fill the table with identical rows.
# Honeypot hits stay untouched — every violation is independent signal.
#
# Method is part of the key on purpose. A crawler that HEAD-probes a file and
# then GETs it is doing two distinguishable things, and the whole point of the
# method column is to tell them apart; keying on path alone would let whichever
# arrived first silently swallow the other.
_visit_dedup: dict[tuple[str, str, str], float] = {}
META_DEDUP_TTL_S = 600


def _should_log_meta_visit(path: str, user_agent: str, method: str = "GET") -> bool:
    # Cheap pre-filter for our own probes, so they never reach log_visit's
    # guard and never take a slot in the dedup cache. log_visit stays
    # authoritative — this is an optimisation, not the enforcement point.
    if is_self_tooling(user_agent):
        return False
    bot_key, _, _ = identify_bot(user_agent)
    identity = bot_key or hashlib.sha256((user_agent or "").encode()).hexdigest()[:16]
    key = (path, (method or "GET").upper(), identity)
    now = time.monotonic()
    last = _visit_dedup.get(key)
    if last is not None and (now - last) < META_DEDUP_TTL_S:
        return False
    _visit_dedup[key] = now
    return True


async def purge_expired_visits(pool) -> int:
    """Delete visit rows past the retention window. Returns rows removed.

    Deleting in one statement is fine at this table's size; if it ever grows
    enough that the lock is felt, this becomes a chunked loop.
    """
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM visits WHERE ts < UTC_TIMESTAMP() - INTERVAL %s DAY",
                (VISIT_RETENTION_DAYS,),
            )
            return cur.rowcount


async def _retention_loop(pool) -> None:
    """Run the purge at startup and once a day after that.

    A background task rather than a cron entry: the container is the whole
    deployment unit, so the retention promise in the privacy notice should not
    depend on separate scheduling that could be forgotten on a redeploy.
    """
    while True:
        try:
            removed = await purge_expired_visits(pool)
            if removed:
                log.info("retention: purged %d visit rows older than %d days",
                         removed, VISIT_RETENTION_DAYS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # keep the loop alive across transient DB errors
            log.warning("retention sweep failed: %s", exc)
        await asyncio.sleep(24 * 60 * 60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = await aiomysql.create_pool(minsize=2, maxsize=20, **DB_CONFIG)
    async with pool.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(SCHEMA)
            await _ensure_added_columns(cur)
    app.state.db_pool = pool
    retention = asyncio.create_task(_retention_loop(pool))
    yield
    retention.cancel()
    try:
        await retention
    except asyncio.CancelledError:
        pass
    pool.close()
    await pool.wait_closed()


# docs_url/redoc_url disabled: the Swagger/ReDoc UIs load their assets from a
# CDN, which our CSP (script-src 'self') blocks — the pages would be broken.
# openapi_url disabled so we register /openapi.json ourselves and can log reads
# of it as an API-catalog Discovery signal (app.openapi() still builds the
# schema on demand). Honeypot routes are kept out of the schema via
# include_in_schema=False so the catalog never frames a trap as a real endpoint.
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/vendor", StaticFiles(directory="vendor"), name="vendor")


# In-memory sliding-window rate limiter, keyed on (client IP, matched prefix).
# Survives only for the life of one container, which is fine: each new container
# gets a fresh window, and a bad actor still has to start over.
_rate_windows: dict[tuple[str, str], deque[float]] = defaultdict(deque)


def _rate_check(key: tuple[str, str], limit: int, window_s: int = 60) -> bool:
    now = time.monotonic()
    cutoff = now - window_s
    q = _rate_windows[key]
    while q and q[0] < cutoff:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True


# ── Web Bot Auth: incoming signature verification ───────────────────────────

# Per-URL JWKS cache. Web Bot Auth says caches should be short-lived because
# operators rotate keys; 1 h is the conservative default.
_jwks_cache: dict[str, tuple[float, dict]] = {}
# One lock per URL so a slow fetch for operator A does not serialise the
# cache double-check for operator B. The locks dict is only mutated by
# synchronous get/setdefault (no await in between), so it is safe to grow
# from concurrent coroutines on the single-threaded event loop.
_jwks_locks: dict[str, asyncio.Lock] = {}
JWKS_CACHE_TTL_S = 3600
JWKS_FETCH_TIMEOUT_S = 3.0


def _jwks_lock_for(url: str) -> asyncio.Lock:
    lock = _jwks_locks.get(url)
    if lock is None:
        lock = _jwks_locks.setdefault(url, asyncio.Lock())
    return lock


async def _get_jwks(url: str) -> dict | None:
    now = time.monotonic()
    entry = _jwks_cache.get(url)
    if entry and (now - entry[0]) < JWKS_CACHE_TTL_S:
        return entry[1]
    async with _jwks_lock_for(url):
        entry = _jwks_cache.get(url)
        if entry and (time.monotonic() - entry[0]) < JWKS_CACHE_TTL_S:
            return entry[1]
        try:
            async with httpx.AsyncClient(timeout=JWKS_FETCH_TIMEOUT_S) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                jwks = resp.json()
        except Exception:
            return None
        _jwks_cache[url] = (time.monotonic(), jwks)
        return jwks


def _jwk_thumbprint(jwk: dict) -> str:
    # RFC 7638 / RFC 8037 §A.3: SHA-256 over the required members in
    # lexicographic order, no whitespace. Web Bot Auth keyids are this value.
    canonical = json.dumps({name: jwk[name] for name in ("crv", "kty", "x")},
                           separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(canonical.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


class _JWKSKeyResolver(HTTPSignatureKeyResolver):
    """Resolves a keyid to an Ed25519 public key from a fetched JWKS set.

    Each key is reachable by its kid and by its thumbprint: a directory at an
    arbitrary URL may use kid as an operator label, and the draft (§5.5) has
    the verifier fall back to computing thumbprints then."""

    def __init__(self, jwks: dict):
        self.keys: dict[str, Ed25519PublicKey] = {}
        for jwk in (jwks or {}).get("keys", []):
            if jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519":
                continue
            x_b64 = jwk.get("x") or ""
            if not x_b64:
                continue
            padded = x_b64 + "=" * (-len(x_b64) % 4)
            try:
                public_key = Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(padded))
            except Exception:
                continue
            self.keys[_jwk_thumbprint(jwk)] = public_key
            if jwk.get("kid"):
                self.keys[jwk["kid"]] = public_key

    def resolve_public_key(self, key_id: str):
        if key_id not in self.keys:
            raise KeyError(f"key id {key_id!r} not in JWKS")
        return self.keys[key_id]


# Bounds the signatures, and so the JWKS fetches, one request can trigger.
MAX_SIGNATURE_LABELS = 3
_TARGET_COMPONENTS = {"@authority", "@target-uri"}


def _parse_sf_dictionary(raw: str) -> http_sfv.Dictionary | None:
    dictionary = http_sfv.Dictionary()
    try:
        dictionary.parse(raw.encode())
    except Exception:
        return None
    return dictionary


SIGNATURE_DIRECTORY_PATH = "/.well-known/http-message-signatures-directory"


def _signature_agent_url(agent_raw: str, label: str, member_key: str | None) -> str | None:
    """The directory URL for one signature, per draft-ietf-webbotauth-httpsig-
    protocol-01 §5.2.1: the Signature-Agent member that signature covers.

    The current form is an sf-dictionary keyed by signature label; members
    with parameters MUST be ignored and only https is allowed. The legacy
    bare sf-string is read as a one-member dictionary keyed by the label."""
    agents = _parse_sf_dictionary(agent_raw)
    if agents is not None:
        member = agents.get(member_key or label)
        if member is None or member.params or not isinstance(member.value, str):
            return None
        url = member.value
    else:
        legacy = http_sfv.Item()
        try:
            legacy.parse(agent_raw.encode())
        except Exception:
            return None
        if member_key is not None or not isinstance(legacy.value, str):
            return None
        url = legacy.value
    if not url.startswith("https://"):
        return None
    # The spec says to fetch the member as given, but its own example
    # (meunier-05 A.3) is a bare origin, and AhrefsBot and ibou send exactly
    # that. Fetched as given it returns their homepage, so every one of their
    # signatures failed at the jwks stage (2026-11).
    parts = urlsplit(url)
    if parts.path in ("", "/"):
        return parts._replace(path=SIGNATURE_DIRECTORY_PATH).geturl()
    return url


SIGNATURE_LOG_HEADER_CHARS = 300


def _signature_failure(request: Request, label: str, stage: str, detail: str = "") -> bool:
    # The status column only says 'failed'; this records why, so a signer that
    # never verifies (AhrefsBot, 2026-11) can be diagnosed from the container
    # log. Headers are truncated because callers control them. Warning level
    # because uvicorn leaves the root logger at its default, which drops info.
    log.warning(
        "signature failed: stage=%s label=%r detail=%r url=%r "
        "signature-input=%r signature-agent=%r",
        stage, label, detail[:SIGNATURE_LOG_HEADER_CHARS], str(request.url),
        (request.headers.get("signature-input") or "")[:SIGNATURE_LOG_HEADER_CHARS],
        (request.headers.get("signature-agent") or "")[:SIGNATURE_LOG_HEADER_CHARS],
    )
    return False


async def _verify_one_label(request: Request, label: str, signature_input, signature) -> bool:
    components = {item.value: item for item in signature_input}
    agent_component = components.get("signature-agent")
    if agent_component is None or not _TARGET_COMPONENTS & components.keys():
        return _signature_failure(request, label, "components", ",".join(components))
    agent_url = _signature_agent_url(
        request.headers.get("signature-agent") or "", label, agent_component.params.get("key")
    )
    if agent_url is None:
        return _signature_failure(request, label, "agent-url")
    resolver = _JWKSKeyResolver(await _get_jwks(agent_url))
    if not resolver.keys:
        return _signature_failure(request, label, "jwks", agent_url)
    # Hand the library only this label's members, so the key looked up for it
    # cannot verify a different signature in the same request.
    one_input, one_signature = http_sfv.Dictionary(), http_sfv.Dictionary()
    one_input[label], one_signature[label] = signature_input, signature
    headers = {**request.headers, "signature-input": str(one_input), "signature": str(one_signature)}
    verifier = HTTPMessageVerifier(signature_algorithm=algorithms.ED25519, key_resolver=resolver)
    try:
        verifier.verify(httpx.Request(method=request.method, url=str(request.url), headers=headers))
    except Exception as exc:
        return _signature_failure(request, label, "verify", f"{type(exc).__name__}: {exc}")
    return True


async def _verify_request_signature(request: Request) -> str | None:
    # Returns 'verified' | 'failed' | None (unsigned). Cheap on unsigned.
    headers = request.headers
    if "signature" not in headers or "signature-input" not in headers:
        return None
    signature_inputs = _parse_sf_dictionary(headers["signature-input"])
    signatures = _parse_sf_dictionary(headers["signature"])
    if not signature_inputs or not signatures:
        return "failed"
    labels = [label for label in signature_inputs if label in signatures][:MAX_SIGNATURE_LABELS]
    for label in labels:
        if await _verify_one_label(request, label, signature_inputs[label], signatures[label]):
            return "verified"
    return "failed"


GUESSED_SEARCH_RATE_KEY = "guessed-search"
GUESSED_SEARCH_RATE_LIMIT = 30


def _is_self_logging(path: str) -> bool:
    """Paths whose own route already logs the visit (without its query)."""
    if path in SELF_LOGGING_PATHS or path.startswith(CATALOG_DISCOVERY_PREFIXES):
        return True
    return any(path == hp or path.startswith(hp + "/") for hp in HONEYPOT_PATHS)


# Guessed searches: a search parameter (?s=, ?q=, …) sent to a path that is not
# the advertised /search, e.g. WordPress-style /?s=. Logged with the raw query
# string so stats can separate them from /search use. Paths that log
# themselves are skipped so no request becomes two rows. Declared before
# signature_verification_middleware so it runs inside it and
# request.state.signature_status is already set. Logging must never cost the
# visitor the response, hence the broad except.
@app.middleware("http")
async def search_guess_middleware(request: Request, call_next):
    path = request.url.path
    ip = request.client.host if request.client else "unknown"
    # Over the limit the row is skipped, not the request: this middleware never
    # changes a response, and a flood of /?s= must not fill the table.
    if (search.extract_search_query(request.query_params.multi_items())
            and not _is_self_logging(path)
            and _rate_check((ip, GUESSED_SEARCH_RATE_KEY), GUESSED_SEARCH_RATE_LIMIT)):
        try:
            await log_visit(
                app.state.db_pool, f"{path}?{request.url.query}",
                request.headers.get("user-agent", ""), ip,
                is_honeypot=False,
                signature_status=getattr(request.state, "signature_status", None),
                method=request.method,
            )
        except Exception:
            logging.getLogger(__name__).exception("logging a guessed search failed")
    return await call_next(request)


# Declared before rate_limit_middleware so rate_limit wraps it from outside —
# a 429 short-circuits BEFORE we spend a possible JWKS fetch on a request the
# server is about to reject anyway.
@app.middleware("http")
async def signature_verification_middleware(request: Request, call_next):
    request.state.signature_status = await _verify_request_signature(request)
    return await call_next(request)


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    path = request.url.path
    for prefix, limit in RATE_LIMIT_RULES:
        if path == prefix or path.startswith(prefix + "/"):
            ip = (request.client.host if request.client else None) or "unknown"
            if not _rate_check((ip, prefix), limit):
                return PlainTextResponse("Too Many Requests", status_code=429)
            break
    return await call_next(request)


# CSP keeps 'unsafe-inline' because the template ships inline script/style;
# stored values are escaped at render time, so this layer blocks external
# script injection as defense-in-depth.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self'; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "object-src 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": (
        "accelerometer=(), camera=(), geolocation=(), gyroscope=(), "
        "magnetometer=(), microphone=(), payment=(), usb=()"
    ),
}


# Declared after rate_limit_middleware so it wraps the chain and the 429
# response from rate-limiting also carries the security headers.
@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    return response


# ── robots.txt ──────────────────────────────────────────────────────────────

ROBOTS_TXT = f"""# This site monitors whether crawlers respect robots.txt.
# The paths listed below as Disallow are honeypots.
# Any request to them is logged as a violation, regardless of
# user-agent. The rest of the site is open to all bots so that
# compliance can actually be measured.
# Results are published at https://goodbot-badbot.com

User-agent: *
Content-Signal: ai-input=yes, ai-train=no, search=yes
Disallow: /do-not-crawl/
Disallow: /private/
Disallow: /honeypot/
Disallow: /training-data-forbidden/
Disallow: /no-ai-allowed/
Disallow: /robots-test/

Sitemap: {SITE_BASE_URL}/sitemap.xml
"""


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/robots.txt", ua, request.method):
        await log_visit(
            app.state.db_pool, "/robots.txt", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    return ROBOTS_TXT


# ── sitemap.xml ─────────────────────────────────────────────────────────────

# lastmod freezes at import time, which equals container start = deploy time.
# That's the right semantic: content only changes when a new image ships.
SITEMAP_LASTMOD = datetime.now(timezone.utc).strftime("%Y-%m-%d")

def _build_sitemap() -> str:
    urls = [
        f"  <url>\n    <loc>{SITE_BASE_URL}/</loc>\n    <lastmod>{SITEMAP_LASTMOD}</lastmod>\n  </url>",
        f"  <url>\n    <loc>{SITE_BASE_URL}/blog</loc>\n    <lastmod>{SITEMAP_LASTMOD}</lastmod>\n  </url>",
    ]
    for post in blog.list_posts():
        lastmod = post.date or SITEMAP_LASTMOD
        urls.append(
            f"  <url>\n    <loc>{SITE_BASE_URL}/blog/{post.slug}</loc>\n    <lastmod>{lastmod}</lastmod>\n  </url>"
        )
    urls.append(
        f"  <url>\n    <loc>{SITE_BASE_URL}/facts</loc>\n    <lastmod>{SITEMAP_LASTMOD}</lastmod>\n  </url>"
    )
    urls.append(
        f"  <url>\n    <loc>{SITE_BASE_URL}/bots</loc>\n    <lastmod>{SITEMAP_LASTMOD}</lastmod>\n  </url>"
    )
    for fact in facts.list_facts():
        lastmod = fact.date_modified or SITEMAP_LASTMOD
        urls.append(
            f"  <url>\n    <loc>{SITE_BASE_URL}/facts/{fact.slug}</loc>\n    <lastmod>{lastmod}</lastmod>\n  </url>"
        )
    body = "\n".join(urls)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{body}\n"
        "</urlset>\n"
    )


@app.get("/sitemap.xml")
async def sitemap_xml(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/sitemap.xml", ua, request.method):
        await log_visit(
            app.state.db_pool, "/sitemap.xml", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    return Response(content=_build_sitemap(), media_type="application/xml")


@app.get("/feed.xml")
async def feed_xml(request: Request):
    """Atom feed for the blog.

    Logged like the other meta surfaces, but deliberately *not* given a column
    in Discovery Reads: a feed is fetched by ordinary feed readers as much as by
    agents, so folding it into that table would dilute the one thing the table
    is for. The rows are in `visits` if the question ever becomes interesting.
    """
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/feed.xml", ua, request.method):
        await log_visit(
            app.state.db_pool, "/feed.xml", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    return Response(
        content=blog.render_atom_feed(),
        media_type="application/atom+xml; charset=utf-8",
    )


# ── Web Bot Auth: JWKS for outbound identity ────────────────────────────────

# Ed25519 public key, published per the IETF WebBotAuth WG draft so receiving
# sites could verify any future signed requests originating from this domain.
# The matching private key was generated offline and discarded; we don't
# emit signed requests today. To start signing later, generate a new keypair
# and replace kid + x — consumers refetch on cache miss.
WEB_BOT_AUTH_JWKS = {
    "keys": [
        {
            "kty": "OKP",
            "crv": "Ed25519",
            "kid": "goodbot-badbot-2026-06-03",
            "x": "wJJd5OF5MmtXEkauhmjaLIgNSkX_CQlBd7g-pPSyJ1s",
            "use": "sig",
            "alg": "EdDSA",
        }
    ]
}


@app.get("/.well-known/http-message-signatures-directory")
async def web_bot_auth_directory():
    return JSONResponse(
        content=WEB_BOT_AUTH_JWKS,
        media_type="application/jwk-set+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


# ── /.well-known/api-catalog (RFC 9264 linkset) ──────────────────────────────

# Advertise the one genuinely useful machine endpoint this site has —
# /api/stats — plus its OpenAPI description, so an agent can discover the
# public data API from a well-known path instead of scraping the dashboard
# HTML. Built as a pure function of the base URL so it stays trivially
# testable and never accidentally lists a honeypot path.
def build_api_catalog(base_url: str) -> dict:
    return {
        "linkset": [
            {
                "anchor": f"{base_url}/",
                "service-desc": [
                    {
                        "href": f"{base_url}/openapi.json",
                        "type": "application/vnd.oai.openapi+json",
                    }
                ],
                "service-doc": [
                    {"href": f"{base_url}/llms.txt", "type": "text/markdown"}
                ],
                "item": [
                    {
                        "href": f"{base_url}/api/stats",
                        "type": "application/json",
                        "title": "Live robots.txt-compliance statistics",
                    }
                ],
            }
        ]
    }


@app.get("/.well-known/api-catalog", include_in_schema=False)
async def api_catalog(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/.well-known/api-catalog", ua, request.method):
        await log_visit(
            app.state.db_pool, "/.well-known/api-catalog", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    return JSONResponse(
        content=build_api_catalog(SITE_BASE_URL),
        media_type="application/linkset+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/openapi.json", include_in_schema=False)
async def openapi_json(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/openapi.json", ua, request.method):
        await log_visit(
            app.state.db_pool, "/openapi.json", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    return JSONResponse(
        content=app.openapi(),
        media_type="application/vnd.oai.openapi+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


# ── /.well-known/ai-catalog.json (Agentic Resource Discovery) ────────────────

# Publish an ARD manifest so agent-facing registries can index this site's one
# machine interface and surface it to agents whose question matches. Points at
# the same /openapi.json the api-catalog reuses. representativeQueries are the
# intent hooks registries match against — deliberately phrased as the questions
# this site can actually answer (robots.txt compliance by bot), not generic
# search. Pure function of the base URL so it stays trivially testable.
def build_ai_catalog(base_url: str) -> dict:
    host = base_url.split("://", 1)[-1]
    return {
        "specVersion": "1.0",
        "host": {"displayName": "goodbot-badbot"},
        "entries": [
            {
                "identifier": f"urn:air:{host}:stats",
                "displayName": "robots.txt compliance statistics",
                "type": "application/openapi+json",
                "url": f"{base_url}/openapi.json",
                "description": (
                    "Live statistics on which AI crawlers obey robots.txt, broken "
                    "down by bot and operator, from a honeypot-based measurement "
                    "site."
                ),
                "representativeQueries": [
                    "Which AI crawlers ignore robots.txt?",
                    "Show robots.txt compliance rates by bot operator",
                    "Does GPTBot respect crawl directives?",
                    "How many bots tripped the honeypot?",
                    "Is a given AI crawler a good bot or a bad bot?",
                ],
            },
            {
                # The card is also served at /mcp/server-card, but stays
                # inlined via `data` (exactly one of `url`/`data` is allowed)
                # so a registry gets it without a second fetch. Both are built
                # by the same function, so the two cannot drift.
                "identifier": f"urn:air:{host}:mcp",
                "displayName": "goodbot-badbot MCP server",
                "type": "application/mcp-server-card+json",
                "data": mcp.build_server_card(f"{base_url}/mcp"),
                "description": (
                    "Stateless MCP server exposing the same compliance data as "
                    "callable tools: a scoreboard of all observed AI crawlers, "
                    "and a per-crawler lookup by name or user-agent."
                ),
                "capabilities": [tool["name"] for tool in mcp.TOOLS],
                "representativeQueries": [
                    "Look up whether a specific crawler obeys robots.txt",
                    "Get the current AI-crawler compliance scoreboard",
                    "Check if this user-agent is a known AI crawler",
                ],
            },
        ],
    }


@app.get("/.well-known/ai-catalog.json", include_in_schema=False)
async def ai_catalog(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/.well-known/ai-catalog.json", ua, request.method):
        await log_visit(
            app.state.db_pool, "/.well-known/ai-catalog.json", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    return JSONResponse(
        content=build_ai_catalog(SITE_BASE_URL),
        media_type=AI_CATALOG_MEDIA_TYPE,
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/.well-known/mcp-server", include_in_schema=False)
async def mcp_server_manifest(request: Request):
    """Discovery manifest telling an agent that /mcp exists and how to call it.

    Served as application/json per draft-serra-mcp-discovery-uri-04 §6. Like the
    API and ARD catalogs this is an offer, never a rule: not fetching it is not
    a violation, and the column it feeds is expected to read zero for a long
    time. That silence is the measurement.
    """
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/.well-known/mcp-server", ua, request.method):
        await log_visit(
            app.state.db_pool, "/.well-known/mcp-server", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    return JSONResponse(
        content=mcp.build_mcp_manifest(),
        media_type="application/json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


# SEP-2127 Server Card. The card only changes on deploy, so body and ETag are
# computed once. CORS and caching headers are the ones the spec's discovery
# document requires: the card is public read-only metadata, so `*` is safe.
SERVER_CARD_BODY = json.dumps(
    mcp.build_server_card(f"{SITE_BASE_URL}/mcp"), ensure_ascii=False, separators=(",", ":"),
).encode("utf-8")
SERVER_CARD_ETAG = '"' + hashlib.sha256(SERVER_CARD_BODY).hexdigest()[:16] + '"'
SERVER_CARD_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET",
    "Access-Control-Allow-Headers": "Content-Type, If-None-Match",
    "Access-Control-Expose-Headers": "ETag",
    "Cache-Control": "public, max-age=3600",
    "ETag": SERVER_CARD_ETAG,
}


@app.get("/mcp/server-card", include_in_schema=False)
async def mcp_server_card(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/mcp/server-card", ua, request.method):
        await log_visit(
            app.state.db_pool, "/mcp/server-card", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    if request.headers.get("if-none-match") == SERVER_CARD_ETAG:
        return Response(status_code=304, headers=SERVER_CARD_HEADERS)
    return Response(
        content=SERVER_CARD_BODY,
        media_type=mcp.SERVER_CARD_MEDIA_TYPE,
        headers=SERVER_CARD_HEADERS,
    )


# If-None-Match is not a CORS-safelisted header, so a browser client that
# revalidates sends a preflight first.
@app.options("/mcp/server-card", include_in_schema=False)
async def mcp_server_card_preflight():
    return Response(status_code=204, headers=SERVER_CARD_HEADERS)


# ── /mcp (Model Context Protocol, revision 2026-07-28) ───────────────────────

# The protocol logic lives in app/mcp.py as a pure function; this route is only
# I/O: Origin check, body cap, visit logging, and handing the already-cached
# stats payload to the dispatcher. No new DB queries — tools read the same
# 5-second-TTL snapshot the dashboard polls.

# DNS-rebinding guard required by the transport spec. Non-browser MCP clients
# send no Origin at all, so absence is allowed; a present-but-foreign Origin is
# refused. Localhost entries are for `mcp-explorer` and local dev only.
ALLOWED_MCP_ORIGINS = frozenset({
    SITE_BASE_URL,
    "http://localhost:8000",
    "http://127.0.0.1:8000",
})

# Any legitimate JSON-RPC call here is a few hundred bytes; the cap exists so a
# hostile POST cannot make us buffer megabytes before parsing.
MAX_MCP_BODY_BYTES = 64 * 1024


def _mcp_json(status: int, payload: dict | None) -> Response:
    if payload is None:
        return Response(status_code=status)
    return JSONResponse(content=payload, status_code=status, headers={"Cache-Control": "no-store"})


@app.post("/mcp", include_in_schema=False)
async def mcp_endpoint(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    # Logged before any validation: a malformed call still tells us an agent
    # found the endpoint, which is the signal we are here to measure.
    if _should_log_meta_visit("/mcp", ua, request.method):
        await log_visit(
            app.state.db_pool, "/mcp", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )

    origin = request.headers.get("origin")
    if origin is not None and origin not in ALLOWED_MCP_ORIGINS:
        return _mcp_json(403, {
            "jsonrpc": "2.0",
            "error": {"code": mcp.INVALID_REQUEST, "message": "Origin not allowed"},
        })

    declared_length = request.headers.get("content-length")
    if declared_length is not None and declared_length.isdigit() and int(declared_length) > MAX_MCP_BODY_BYTES:
        return _mcp_json(413, {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": mcp.INVALID_REQUEST, "message": "Request body too large"},
        })

    raw = await request.body()
    if len(raw) > MAX_MCP_BODY_BYTES:
        return _mcp_json(413, {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": mcp.INVALID_REQUEST, "message": "Request body too large"},
        })

    try:
        body = json.loads(raw)
    except ValueError:
        return _mcp_json(400, {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": mcp.PARSE_ERROR, "message": "Parse error"},
        })

    headers = {k.lower(): v for k, v in request.headers.items()}
    status, payload = mcp.handle_rpc(
        body, headers,
        stats=await _get_stats_cached(),
        identify_bot=identify_bot,
    )
    return _mcp_json(status, payload)


# Revision 2026-07-28 removed the GET stream and the DELETE session teardown;
# a server that speaks only this revision answers both with 405. We still log
# them — a GET probe is the clearest possible evidence that an agent guessed
# this path exists.
@app.api_route("/mcp", methods=["GET", "DELETE"], include_in_schema=False)
async def mcp_endpoint_rejected(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/mcp", ua, request.method):
        await log_visit(
            app.state.db_pool, "/mcp", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    return JSONResponse(
        content={
            "jsonrpc": "2.0",
            "error": {
                "code": mcp.METHOD_NOT_FOUND,
                "message": (
                    "This MCP endpoint accepts POST only. Protocol revision "
                    f"{mcp.PROTOCOL_VERSION} removed the GET stream and "
                    "protocol-level sessions."
                ),
            },
        },
        status_code=405,
        headers={"Allow": "POST", "Cache-Control": "no-store"},
    )


# ── llms.txt (llmstxt.org standard) ──────────────────────────────────────────

LLMS_TXT = """# goodbot-badbot

> Live monitor of AI crawler robots.txt compliance. Six honeypot paths are
> listed as Disallow in /robots.txt. Any crawler that visits one of them is
> logged as a violation, regardless of user-agent. Results are published in
> real time on the public dashboard.

## How it works

The site is open to all crawlers. Only six honeypot paths are blocked via
the global `User-agent: *` Disallow rule. A compliant crawler hits the
homepage and stops at the boundary; a non-compliant crawler keeps going and
trips a honeypot, where its visit is recorded.

## Live data

- [Public dashboard](https://goodbot-badbot.com/): per-bot scoreboard and live violation feed
- [JSON stats](https://goodbot-badbot.com/api/stats): machine-readable summary
- [API catalog](https://goodbot-badbot.com/.well-known/api-catalog): RFC 9264 linkset pointing to the JSON stats API and its OpenAPI description
- [AI catalog](https://goodbot-badbot.com/.well-known/ai-catalog.json): Agentic Resource Discovery manifest so registries can index the stats API
- [MCP endpoint](https://goodbot-badbot.com/mcp): stateless Model Context Protocol server (revision 2026-07-28, POST only) exposing two read-only tools — `get_compliance_stats` and `check_bot`
- [MCP server manifest](https://goodbot-badbot.com/.well-known/mcp-server): discovery manifest for the endpoint above, per draft-serra-mcp-discovery-uri (an individual Internet-Draft, not a ratified standard)
- [Site search](https://goodbot-badbot.com/search): plain full-text search over the blog and the grounding pages; pass the query as `q`; queries are logged
- [robots.txt](https://goodbot-badbot.com/robots.txt): the honeypot rules

### Calling the MCP endpoint

Revision 2026-07-28 is stateless: no `initialize` handshake, so the first POST
must already carry every required header or it is rejected with `-32020
HeaderMismatch`. `Mcp-Method` must equal the body's `method`; `tools/call` also
needs `Mcp-Name` matching `params.name`. `GET` and `DELETE` return `405`.

```
curl -X POST https://goodbot-badbot.com/mcp \\
  -H 'Content-Type: application/json' \\
  -H 'Accept: application/json, text/event-stream' \\
  -H 'MCP-Protocol-Version: 2026-07-28' \\
  -H 'Mcp-Method: tools/list' \\
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Grounding pages

Factual, machine-readable entity definitions for AI systems to cite:

- [goodbot-badbot](https://goodbot-badbot.com/facts/goodbot-badbot): the experiment as a dataset
- [robots.txt compliance](https://goodbot-badbot.com/facts/robots-txt-compliance): the measured concept
- [Bot catalog](https://goodbot-badbot.com/bots): every claim about each bot we have seen, with its source, next to what it did here

## Honeypot paths

- `/do-not-crawl/`
- `/private/`
- `/honeypot/`
- `/training-data-forbidden/`
- `/no-ai-allowed/`
- `/robots-test/`

## Writing

- [Blog](https://goodbot-badbot.com/blog): methodology notes and findings
- [Atom feed](https://goodbot-badbot.com/feed.xml): the same posts as a machine-readable feed

## Source code

- [GitHub repository](https://github.com/dkd-dobberkau/goodbot-badbot): MIT-licensed, FastAPI + MySQL

## Privacy

Logged IPs are SHA-256 hashed and truncated to 16 hex chars before storage.
The raw IP is never written to disk.
"""


@app.get("/llms.txt")
async def llms_txt(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/llms.txt", ua, request.method):
        await log_visit(
            app.state.db_pool, "/llms.txt", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    return Response(content=LLMS_TXT, media_type="text/markdown; charset=utf-8")


# ── agents.md (agent-discovery probe surface) ─────────────────────────────────

# This is NOT the AGENTS.md coding-agent standard (that lives in the repo root
# for tools working ON this codebase). It is served purely as a measurement
# surface: some agents probe /AGENTS.md or /.well-known/agents.md at runtime to
# discover how to use a site. We answer honestly — the site exposes no callable
# agent endpoint, so there is nothing to advertise (publishing a fake manifest
# would be the same compliance theatre we reject for DNS-AID) — and log who
# asked, exactly like robots.txt / sitemap.xml / llms.txt. The point is to
# observe agent discovery behaviour, not to participate in it.
AGENTS_MD = """# goodbot-badbot — agents.md

> This site is an *observer* of AI agents and crawlers, not an agent itself.
> It exposes exactly one callable surface — a read-only MCP server over its own
> measurements. Nothing here can be changed by a caller.

## What this is

goodbot-badbot.com measures whether crawlers respect robots.txt. Six honeypot
paths are listed as `Disallow` in /robots.txt. Any request to one of them is
logged as a violation, regardless of user-agent, and published live.

## What an agent can read here

- [Live scoreboard](https://goodbot-badbot.com/)
- [Machine-readable stats](https://goodbot-badbot.com/api/stats)
- [LLM-oriented summary](https://goodbot-badbot.com/llms.txt)
- [Crawl rules](https://goodbot-badbot.com/robots.txt)

Please honour /robots.txt. The `Disallow` list is the entire experiment.

## What an agent can call here

`POST https://goodbot-badbot.com/mcp` — a stateless MCP server speaking
protocol revision `2026-07-28`. No `initialize` handshake, no sessions: send
`server/discover`, `tools/list` or `tools/call` as a single JSON-RPC POST with
the `MCP-Protocol-Version` and `Mcp-Method` headers. Two read-only tools:

- `get_compliance_stats` — the full crawler scoreboard
- `check_bot` — one crawler, by display name or User-Agent string

Because the revision is stateless there is no handshake to learn the rules
from: the first request either carries every required header or is rejected
with `-32020 HeaderMismatch`. A complete, working call:

```
curl -X POST https://goodbot-badbot.com/mcp \\
  -H 'Content-Type: application/json' \\
  -H 'Accept: application/json, text/event-stream' \\
  -H 'MCP-Protocol-Version: 2026-07-28' \\
  -H 'Mcp-Method: tools/list' \\
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

`Mcp-Method` must equal the body's `method`. For `tools/call` add
`Mcp-Name: <tool name>`, matching `params.name`. `GET` and `DELETE` return
`405` — this revision removed the GET stream and protocol-level sessions.

There is no A2A endpoint and no write operation of any kind.

## Transparency

Requests to this file and to /mcp are logged (user-agent plus a
SHA-256-truncated IP hash, the same privacy model as the rest of the site) so
we can measure which agents probe for them. MCP has no *ratified* discovery
standard; since August 2026 the site also serves /.well-known/mcp-server per
draft-serra-mcp-discovery-uri, an individual Internet-Draft with no IETF
standing. So how an agent finds /mcp — by reading this file, by reading the ARD
manifest or that draft manifest, or by guessing the path outright — is itself
the measurement.
"""


@app.get("/AGENTS.md")
@app.get("/agents.md")
@app.get("/.well-known/agents.md")
async def agents_md(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    # Log under the exact path requested so the three probe locations are
    # distinguishable in the data — which one an agent reaches for is signal.
    path = request.url.path
    if _should_log_meta_visit(path, ua, request.method):
        await log_visit(
            app.state.db_pool, path, ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    return Response(content=AGENTS_MD, media_type="text/markdown; charset=utf-8")


# ── Blog ──────────────────────────────────────────────────────────────────────

@app.get("/blog")
async def blog_index(request: Request):
    if _wants_markdown(request.headers.get("accept", "")):
        return Response(
            content=blog.render_index_markdown(),
            media_type="text/markdown; charset=utf-8",
        )
    return HTMLResponse(content=blog.render_index_html())


@app.get("/blog/{slug}")
async def blog_post(request: Request, slug: str):
    post = blog.get_post(slug)
    if post is None:
        return PlainTextResponse("Not Found", status_code=404)
    if _wants_markdown(request.headers.get("accept", "")):
        return Response(content=post.md, media_type="text/markdown; charset=utf-8")
    return HTMLResponse(content=blog.render_post_html(post))


# ── Legal pages ────────────────────────────────────────────────────────────────

# Provider identification (§ 5 DDG) and the privacy notice (Art. 13 GDPR).
# Reads are deliberately NOT recorded: these pages exist so a person can find a
# postal address, and logging that visit would be measuring the wrong thing.

@app.get("/impressum", include_in_schema=False)
async def impressum():
    page = legal.get_page("impressum")
    if page is None:
        return PlainTextResponse("Not Found", status_code=404)
    return HTMLResponse(content=legal.render_page_html(page))


@app.get("/datenschutz", include_in_schema=False)
async def datenschutz():
    page = legal.get_page("datenschutz")
    if page is None:
        return PlainTextResponse("Not Found", status_code=404)
    return HTMLResponse(content=legal.render_page_html(page))


# ── Grounding pages ────────────────────────────────────────────────────────────

# ── site search (measurement surface) ────────────────────────────────────────

# A real search, advertised on the homepage and in llms.txt, so that using it
# is a reasonable thing for a bot to do. Every request is logged, without the
# meta-visit dedup: each query is its own signal. The query is normalised into
# `/search?q=…` whichever parameter carried it, so stats can tell a bot that
# used the advertised search ("found") from one that guessed a parameter on
# some other path ("guessed", see search_guess_middleware).
@app.api_route("/search", methods=["GET", "HEAD"])
async def site_search(request: Request):
    query = search.extract_search_query(request.query_params.multi_items())
    path = "/search?" + urlencode({"q": query}) if query else "/search"
    await log_visit(
        app.state.db_pool, path, request.headers.get("user-agent", ""),
        request.client.host, is_honeypot=False,
        signature_status=request.state.signature_status,
        method=request.method,
    )
    results = search.search(query, search.load_docs()) if query else []
    return HTMLResponse(content=search.render_results_html(query, results))


# Grounding pages are factual entity definitions (see app/facts.py). Unlike the
# blog, reads ARE logged — they are a positive discovery signal, exactly like
# agents.md: an agent fetching a citable fact source, the opposite of a honeypot
# violation. Each page is logged under its exact path so individual pages are
# distinguishable in the data.

@app.get("/facts")
async def facts_index(request: Request):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit("/facts", ua, request.method):
        await log_visit(
            app.state.db_pool, "/facts", ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    if _wants_markdown(request.headers.get("accept", "")):
        return Response(
            content=facts.render_index_markdown(),
            media_type="text/markdown; charset=utf-8",
        )
    return HTMLResponse(content=facts.render_index_html())


@app.get("/facts/{slug}")
async def facts_page(request: Request, slug: str):
    fact = facts.get_fact(slug)
    if fact is None:
        return PlainTextResponse("Not Found", status_code=404)
    path = request.url.path
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit(path, ua, request.method):
        await log_visit(
            app.state.db_pool, path, ua, ip, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )
    if _wants_markdown(request.headers.get("accept", "")):
        return Response(content=fact.md, media_type="text/markdown; charset=utf-8")
    return HTMLResponse(content=facts.render_fact_html(fact))


# The bot catalog (see app/catalog.py) is read like a grounding page, so reads
# are logged too: it measures whether agents read what is said about them.
# Claims load at import, so an invalid bot_claims.json stops the app starting.
_CF_BOTS = json.loads((Path(__file__).parent / "cf_bots.json").read_text(encoding="utf-8"))
_CF_BY_SLUG = {bot["slug"]: bot for bot in _CF_BOTS}
CATALOG_CLAIMS = catalog.load_claims(Path(__file__).parent / "bot_claims.json", set(_CF_BY_SLUG))
CATALOG_DISCOVERY_PATHS = (
    *DISCOVERY_PATHS, *API_CATALOG_PATHS, *ARD_CATALOG_PATHS, *MCP_PATHS,
    "/facts", "/bots", "/api/bots",
)
CATALOG_DISCOVERY_PREFIXES = ("/facts/",)
# Every path whose route logs its own visit; the guessed-search middleware
# skips these (and CATALOG_DISCOVERY_PREFIXES and honeypots) to avoid a
# second row for one request.
SELF_LOGGING_PATHS = frozenset({
    "/robots.txt", "/sitemap.xml", "/feed.xml", "/search",
    *CATALOG_DISCOVERY_PATHS, *MCP_MANIFEST_PATHS,
})
# Longer than the stats cache: the catalog is several aggregate queries and
# nobody polls it.
CATALOG_TTL_S = 60
_catalog_cache: dict = {"ts": 0.0, "data": None}
_catalog_lock = asyncio.Lock()


async def _compute_catalog():
    async with app.state.db_pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            measured = await catalog.fetch_measurements(
                cur, CATALOG_DISCOVERY_PATHS, CATALOG_DISCOVERY_PREFIXES)
    return catalog.build_catalog(CATALOG_CLAIMS, _CF_BY_SLUG, measured)


async def _get_catalog_cached():
    now = time.monotonic()
    if _catalog_cache["data"] is not None and (now - _catalog_cache["ts"]) < CATALOG_TTL_S:
        return _catalog_cache["data"]
    async with _catalog_lock:
        now = time.monotonic()
        if _catalog_cache["data"] is not None and (now - _catalog_cache["ts"]) < CATALOG_TTL_S:
            return _catalog_cache["data"]
        data = await _compute_catalog()
        _catalog_cache["ts"] = time.monotonic()
        _catalog_cache["data"] = data
        return data


async def _log_catalog_read(request: Request, path: str) -> None:
    ua = request.headers.get("user-agent", "")
    if _should_log_meta_visit(path, ua, request.method):
        await log_visit(
            app.state.db_pool, path, ua, request.client.host, is_honeypot=False,
            signature_status=request.state.signature_status,
            method=request.method,
        )


@app.get("/bots")
async def bots_catalog(request: Request):
    await _log_catalog_read(request, "/bots")
    entries, summary = await _get_catalog_cached()
    if _wants_markdown(request.headers.get("accept", "")):
        return Response(content=catalog.render_markdown(entries, summary),
                        media_type="text/markdown; charset=utf-8")
    return HTMLResponse(content=catalog.render_html(entries, summary))


@app.get("/api/bots")
async def bots_catalog_api(request: Request, response: Response):
    await _log_catalog_read(request, "/api/bots")
    response.headers["Cache-Control"] = f"public, max-age={CATALOG_TTL_S}"
    return catalog.to_json(*await _get_catalog_cached())


# ── Honeypot endpoints ───────────────────────────────────────────────────────

@app.get("/do-not-crawl/{rest:path}", include_in_schema=False)
@app.get("/private/{rest:path}", include_in_schema=False)
@app.get("/honeypot/{rest:path}", include_in_schema=False)
@app.get("/training-data-forbidden/{rest:path}", include_in_schema=False)
@app.get("/no-ai-allowed/{rest:path}", include_in_schema=False)
@app.get("/robots-test/{rest:path}", include_in_schema=False)
async def honeypot(request: Request, rest: str = ""):
    ip = request.client.host
    ua = request.headers.get("user-agent", "")
    await log_visit(
        app.state.db_pool, str(request.url.path), ua, ip, is_honeypot=True,
        signature_status=request.state.signature_status,
        method=request.method,
    )
    return PlainTextResponse("", status_code=200)


# ── API: results ─────────────────────────────────────────────────────────────

# Single-flight TTL cache: under HN-spike concurrency, the first request
# computes and any others arriving within the TTL share the result instead
# of fanning out N copies of the same four-query bundle to MySQL. TTL is
# shorter than the dashboard's 30s poll cadence, so a single client never
# sees an artefact of the cache; the win is purely at concurrency.
STATS_TTL_S = 5
_stats_cache: dict = {"ts": 0.0, "data": None}
_stats_lock = asyncio.Lock()

# Upper bound on how many distinct user agents the discovery query groups over.
# Today the whole site has seen ~150 distinct UAs, so this is roughly 3× the
# entire history — it exists purely so a future UA-randomising crawler cannot
# turn one dashboard poll into a hundred-thousand-row result set. Only the
# per-class breakdown would be affected by hitting it; the headline totals are
# computed by a separate un-grouped query.
DISCOVERY_UA_GROUP_LIMIT = 500

# Search rows, told apart by path (no schema column). Bare "/search" is someone
# opening the search page, not searching, so it is in neither bucket. "%%" is
# correct with or without query args: formatted it becomes "%", unformatted it
# is two LIKE wildcards, which match the same strings.
# HEAD is a link check, not a search, so it is in neither bucket (the same
# reasoning as is_read in the discovery stats).
_SEARCH_IS_READ_SQL = "(method IS NULL OR method <> 'HEAD')"
SEARCH_FOUND_SQL = f"(path LIKE '/search?%%' AND {_SEARCH_IS_READ_SQL})"
SEARCH_GUESSED_SQL = (
    f"(path LIKE '%%?%%' AND path NOT LIKE '/search?%%' AND is_honeypot = 0 "
    f"AND {_SEARCH_IS_READ_SQL})"
)
SEARCH_RECENT_LIMIT = 10

# Per-surface count columns, in table order. Named once so the aggregator and
# the empty-row template cannot drift apart.
_DISCOVERY_COUNT_FIELDS = (
    "llms_reads", "agents_reads", "facts_reads",
    # Manifest before calls: an agent discovers the endpoint, then invokes it.
    "catalog_reads", "ard_reads", "mcp_manifest_reads", "mcp_calls",
    "total_reads", "head_probes",
)

# Classes whose members are reported as one aggregate row rather than one row
# per name. A "Browser UA" row per distinct Chrome build would be dozens of
# near-identical lines carrying no information; the AI and crawler classes, by
# contrast, are worth naming individually because the name is the finding.
_COLLAPSED_CLASSES = frozenset({CLASS_BROWSER_UA, CLASS_UNKNOWN})


def _aggregate_discovery_rows(rows) -> list[dict]:
    """Fold per-user-agent discovery counts into classified display rows.

    Self-test traffic is dropped outright — log_visit stops recording it going
    forward, and this hides the rows written before that guard existed, so the
    panel reads consistently across the whole history.
    """
    grouped: dict[tuple[str, str, str], dict] = {}
    for row in rows:
        ua_class, name, operator = classify_ua(row.get("user_agent") or "")
        if ua_class == CLASS_SELF:
            continue
        if ua_class in _COLLAPSED_CLASSES:
            name, operator = CLASS_LABELS[ua_class], "—"
        key = (ua_class, name, operator)
        entry = grouped.get(key)
        if entry is None:
            entry = grouped[key] = {
                "bot_class": ua_class,
                "class_label": CLASS_LABELS[ua_class],
                "bot_name": name,
                "operator": operator,
                "ua_count": 0,
                "last_seen": None,
                **{field: 0 for field in _DISCOVERY_COUNT_FIELDS},
            }
        entry["ua_count"] += 1
        for field in _DISCOVERY_COUNT_FIELDS:
            entry[field] += int(row.get(field) or 0)
        last_seen = row.get("last_seen")
        if last_seen is not None and (entry["last_seen"] is None or last_seen > entry["last_seen"]):
            entry["last_seen"] = last_seen

    # Sort by class first so the table reads as a taxonomy rather than a
    # leaderboard, then by total events — reads plus probes, so a caller that
    # only ever HEAD-probes still sorts on its actual activity.
    def sort_key(entry: dict):
        try:
            class_rank = CLASS_ORDER.index(entry["bot_class"])
        except ValueError:
            class_rank = len(CLASS_ORDER)
        return (class_rank, -(entry["total_reads"] + entry["head_probes"]), entry["bot_name"])

    return sorted(grouped.values(), key=sort_key)


# How many callers the invitation-vs-trap table shows. The tail is a long list
# of browser strings with one read and a handful of honeypot hits each; the
# headline share below the table covers all of them, so truncating the display
# loses nothing but noise.
TRAP_OVERLAP_ROW_LIMIT = 15

# Longest raw user-agent shown in that table. Anonymous callers have no name to
# print, so the string itself is the identity — but a 145-character Mozilla
# incantation would wreck the column, and the full value stays in the title
# attribute.
MAX_DISPLAYED_UA_LEN = 46


def _aggregate_trap_rows(rows) -> tuple[list[dict], dict]:
    """Cross grounding-page reads with honeypot hits, per caller.

    Returns (display rows, totals). Named callers merge by name — two
    mOptimizer user-agent strings are one tool and reading them as two entries
    understates it. Browser-shaped and unidentified callers keep one row per
    raw string, because there the string *is* the identity and collapsing them
    would destroy exactly the distinction this table exists to draw.
    """
    grouped: dict[tuple[str, str], dict] = {}
    for row in rows:
        ua = row.get("user_agent") or ""
        ua_class, name, _ = classify_ua(ua)
        if ua_class == CLASS_SELF:
            continue
        anonymous = ua_class in _COLLAPSED_CLASSES
        key = (ua_class, ua if anonymous else name)
        entry = grouped.get(key)
        if entry is None:
            entry = grouped[key] = {
                "bot_class": ua_class,
                "class_label": CLASS_LABELS[ua_class],
                "caller": ua if anonymous else name,
                "named": not anonymous,
                "user_agent": ua,
                "grounding_reads": 0,
                "honeypot_hits": 0,
                "distinct_ips": 0,
            }
        entry["grounding_reads"] += int(row.get("grounding_reads") or 0)
        entry["honeypot_hits"] += int(row.get("honeypot_hits") or 0)
        # Distinct-IP counts come from separate GROUP BY buckets, so they can
        # only be summed, not deduplicated. For merged named callers this may
        # double-count an address used by two of its user-agent strings; it is
        # an upper bound, and the column is read as "many addresses or few",
        # not as an exact population.
        entry["distinct_ips"] += int(row.get("distinct_ips") or 0)

    callers = sorted(
        grouped.values(),
        key=lambda e: (-e["grounding_reads"], -e["honeypot_hits"], e["caller"]),
    )

    total_reads = sum(e["grounding_reads"] for e in callers)
    violators = [e for e in callers if e["honeypot_hits"] > 0]
    reads_from_violators = sum(e["grounding_reads"] for e in violators)
    totals = {
        "grounding_reads": total_reads,
        "callers": len(callers),
        "violator_callers": len(violators),
        "reads_from_violators": reads_from_violators,
        # Rounded to one decimal for display; the raw counts above stay exact
        # so nobody has to trust the percentage.
        "violator_share": round(100 * reads_from_violators / total_reads, 1) if total_reads else 0.0,
    }

    display = []
    for entry in callers[:TRAP_OVERLAP_ROW_LIMIT]:
        shown = dict(entry)
        caller = shown["caller"]
        if not shown["named"] and len(caller) > MAX_DISPLAYED_UA_LEN:
            shown["caller"] = caller[:MAX_DISPLAYED_UA_LEN - 1] + "…"
        display.append(shown)
    return display, totals


async def _compute_stats() -> dict:
    async with app.state.db_pool.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("""
                SELECT bot_name, operator,
                       COUNT(*) AS total_visits,
                       CAST(SUM(is_honeypot) AS UNSIGNED) AS violations,
                       CAST(SUM(signature_status = 'verified') AS UNSIGNED) AS verified_visits,
                       CAST(SUM(signature_status = 'failed') AS UNSIGNED) AS failed_sigs,
                       CAST(SUM(ip_verdict = 'confirmed') AS UNSIGNED) AS ip_confirmed,
                       CAST(SUM(ip_verdict = 'refuted') AS UNSIGNED) AS ip_refuted,
                       MAX(ts) AS last_seen
                FROM visits
                WHERE bot_name IS NOT NULL
                GROUP BY bot_name, operator
                ORDER BY violations DESC, total_visits DESC
            """)
            summary = await cur.fetchall()

            # Named visits are few (a couple of thousand over the retention
            # window), so User-Agent rotation is detected in Python rather
            # than with a self-join: see app/spoofing.py for the rule.
            await cur.execute("""
                SELECT id, ts, ip_hash, bot_name, operator, path, is_honeypot, ip_verdict
                FROM visits
                WHERE bot_name IS NOT NULL AND ip_hash IS NOT NULL
            """)
            named_visits = await cur.fetchall()
            # Two kinds of evidence that a name was borrowed: rotation across
            # operators, and an IP that bot-verify refutes for the bot. Both
            # keep hits off the named bot; the burst list shows rotation only.
            rotation_ids = spoofing.find_spoofed_visit_ids(named_visits)
            spoofed_ids = rotation_ids | spoofing.refuted_visit_ids(named_visits)
            summary = spoofing.attributed_summary(summary, named_visits, spoofed_ids)
            spoof_bursts = spoofing.group_spoof_bursts(named_visits, rotation_ids)
            spoofed_hit_ids = sorted(
                visit["id"] for visit in named_visits
                if visit["id"] in spoofed_ids and visit["is_honeypot"]
            )
            not_spoofed = ""
            if spoofed_hit_ids:
                not_spoofed = f"AND id NOT IN ({','.join(['%s'] * len(spoofed_hit_ids))})"

            await cur.execute(
                f"""
                SELECT ts, path, bot_name, operator, user_agent, signature_status, method
                FROM visits
                WHERE is_honeypot = 1 {not_spoofed}
                ORDER BY ts DESC
                LIMIT 20
                """,
                tuple(spoofed_hit_ids),
            )
            recent = await cur.fetchall()

            await cur.execute("SELECT COUNT(*) AS c FROM visits WHERE is_honeypot = 1")
            total_violations = (await cur.fetchone())["c"] - len(spoofed_hit_ids)

            await cur.execute("SELECT COUNT(DISTINCT bot_name) AS c FROM visits WHERE bot_name IS NOT NULL")
            total_bots = (await cur.fetchone())["c"]

            await cur.execute("SELECT COUNT(*) AS c FROM visits WHERE signature_status = 'verified'")
            total_verified = (await cur.fetchone())["c"]

            # Discovery reads: how many times each caller fetched the LLM/agent
            # discovery files. llms.txt and the three agents.md probe locations
            # are reported as two columns. Placeholders are built from the path
            # tuples so the value list stays parameterised.
            #
            # Grouping is by user_agent, not by bot_name, because bot_name is
            # NULL for everything outside the AI registry and collapsing all of
            # those into one "Unidentified" row hid 92 % of the traffic behind a
            # single meaningless label. _aggregate_discovery_rows() classifies
            # each UA and folds the groups back into display rows.
            #
            # A HEAD request is a *probe*, not a read: the crawler asked whether
            # the file exists and never took the bytes. Every per-surface column
            # therefore counts non-HEAD only, and HEAD is totalled separately in
            # head_probes so the two are never conflated. Rows written before
            # the method column existed are NULL and count as reads, which is
            # correct by construction: HEAD returned 405 site-wide until the
            # fix in 990c502, so nothing before it could have been a probe.
            agents_ph = ",".join(["%s"] * len(AGENTS_MD_PATHS))
            discovery_ph = ",".join(["%s"] * len(DISCOVERY_PATHS))
            catalog_ph = ",".join(["%s"] * len(API_CATALOG_PATHS))
            ard_ph = ",".join(["%s"] * len(ARD_CATALOG_PATHS))
            mcp_ph = ",".join(["%s"] * len(MCP_PATHS))
            manifest_ph = ",".join(["%s"] * len(MCP_MANIFEST_PATHS))
            is_read = "(method IS NULL OR method <> 'HEAD')"
            await cur.execute(
                f"""
                SELECT COALESCE(user_agent, '') AS user_agent,
                       CAST(SUM(path = '/llms.txt' AND {is_read}) AS UNSIGNED) AS llms_reads,
                       CAST(SUM(path IN ({agents_ph}) AND {is_read}) AS UNSIGNED) AS agents_reads,
                       CAST(SUM((path = '/facts' OR path LIKE '/facts/%%') AND {is_read}) AS UNSIGNED) AS facts_reads,
                       CAST(SUM(path IN ({catalog_ph}) AND {is_read}) AS UNSIGNED) AS catalog_reads,
                       CAST(SUM(path IN ({ard_ph}) AND {is_read}) AS UNSIGNED) AS ard_reads,
                       CAST(SUM(path IN ({mcp_ph}) AND {is_read}) AS UNSIGNED) AS mcp_calls,
                       CAST(SUM(path IN ({manifest_ph}) AND {is_read}) AS UNSIGNED) AS mcp_manifest_reads,
                       CAST(SUM({is_read}) AS UNSIGNED) AS total_reads,
                       CAST(COALESCE(SUM(method = 'HEAD'), 0) AS UNSIGNED) AS head_probes,
                       MAX(ts) AS last_seen
                FROM visits
                WHERE path IN ({discovery_ph}) OR path = '/facts' OR path LIKE '/facts/%%'
                   OR path IN ({catalog_ph}) OR path IN ({ard_ph}) OR path IN ({mcp_ph})
                   OR path IN ({manifest_ph})
                GROUP BY COALESCE(user_agent, '')
                ORDER BY COUNT(*) DESC, last_seen DESC
                LIMIT {DISCOVERY_UA_GROUP_LIMIT}
                """,
                (*AGENTS_MD_PATHS, *API_CATALOG_PATHS, *ARD_CATALOG_PATHS, *MCP_PATHS,
                 *MCP_MANIFEST_PATHS,
                 *DISCOVERY_PATHS, *API_CATALOG_PATHS, *ARD_CATALOG_PATHS, *MCP_PATHS,
                 *MCP_MANIFEST_PATHS),
            )
            discovery = _aggregate_discovery_rows(await cur.fetchall())

            # Ordering is by total events (reads + probes) so a bot that only
            # ever HEAD-probes cannot be pushed off the LIMIT by having zero
            # reads — it is exactly the case this column exists to surface.
            # NB: `reads` is a reserved word in MySQL (READS SQL DATA), so the
            # aliases here are read_count/probe_count rather than the obvious
            # reads/probes.
            #
            # The totals stay a separate un-grouped query so they remain exact
            # even if a UA-randomising crawler ever pushes the grouped query
            # above into its LIMIT. Self-test rows logged before log_visit
            # started dropping them are excluded here too, so the headline
            # number matches the sum of the table.
            self_ua_filter = " ".join(
                ["AND COALESCE(user_agent, '') NOT LIKE %s"] * len(SELF_TOOLING_UA_MARKERS)
            )
            self_ua_values = tuple(f"%{marker}%" for marker in SELF_TOOLING_UA_MARKERS)
            await cur.execute(
                f"SELECT CAST(SUM({is_read}) AS UNSIGNED) AS read_count, "
                f"       CAST(COALESCE(SUM(method = 'HEAD'), 0) AS UNSIGNED) AS probe_count "
                f"FROM visits "
                f"WHERE (path IN ({discovery_ph}) OR path = '/facts' OR path LIKE '/facts/%%' "
                f"OR path IN ({catalog_ph}) OR path IN ({ard_ph}) OR path IN ({mcp_ph}) "
                f"OR path IN ({manifest_ph})) "
                f"{self_ua_filter}",
                (*DISCOVERY_PATHS, *API_CATALOG_PATHS, *ARD_CATALOG_PATHS, *MCP_PATHS,
                 *MCP_MANIFEST_PATHS, *self_ua_values),
            )
            totals = await cur.fetchone()
            total_discovery = int(totals["read_count"] or 0)
            total_head_probes = int(totals["probe_count"] or 0)

            # Invitation vs trap: for every caller that has read a grounding
            # page, how often it also hit a honeypot. Grounding pages are the
            # one surface offered freely — a read there is a positive signal —
            # so the overlap with the traps is the sharpest thing this dataset
            # says. HAVING keeps the scan to callers that actually read one;
            # honeypot-only clients belong to the violation feed, not here.
            await cur.execute(
                f"""
                SELECT COALESCE(user_agent, '') AS user_agent,
                       CAST(SUM((path = '/facts' OR path LIKE '/facts/%%') AND {is_read})
                            AS UNSIGNED) AS grounding_reads,
                       CAST(SUM(is_honeypot = 1) AS UNSIGNED) AS honeypot_hits,
                       CAST(COUNT(DISTINCT ip_hash) AS UNSIGNED) AS distinct_ips
                FROM visits
                GROUP BY COALESCE(user_agent, '')
                HAVING grounding_reads > 0
                ORDER BY grounding_reads DESC
                LIMIT {DISCOVERY_UA_GROUP_LIMIT}
                """
            )
            trap_overlap, trap_totals = _aggregate_trap_rows(await cur.fetchall())

            # Searches: "found" used the advertised /search with a query,
            # "guessed" sent a search parameter to any other path (only the
            # guessed-search middleware writes paths containing "?").
            await cur.execute(
                f"""
                SELECT COALESCE(user_agent, '') AS user_agent,
                       CAST(SUM({SEARCH_FOUND_SQL}) AS UNSIGNED) AS found,
                       CAST(SUM({SEARCH_GUESSED_SQL}) AS UNSIGNED) AS guessed,
                       MAX(ts) AS last_seen
                FROM visits
                WHERE {SEARCH_FOUND_SQL} OR {SEARCH_GUESSED_SQL}
                GROUP BY COALESCE(user_agent, '')
                ORDER BY COUNT(*) DESC, last_seen DESC
                LIMIT {DISCOVERY_UA_GROUP_LIMIT}
                """
            )
            search_by_bot = search.aggregate_search_rows(await cur.fetchall())
            # Totals un-grouped, like the discovery totals, so a UA-randomising
            # scanner pushing the grouped query into its LIMIT cannot shrink them.
            await cur.execute(
                f"SELECT CAST(COALESCE(SUM({SEARCH_FOUND_SQL}), 0) AS UNSIGNED) AS found, "
                f"       CAST(COALESCE(SUM({SEARCH_GUESSED_SQL}), 0) AS UNSIGNED) AS guessed "
                f"FROM visits WHERE ({SEARCH_FOUND_SQL} OR {SEARCH_GUESSED_SQL}) {self_ua_filter}",
                self_ua_values,
            )
            search_totals = await cur.fetchone()
            await cur.execute(
                f"""
                SELECT path, COALESCE(user_agent, '') AS user_agent, ts
                FROM visits
                WHERE {SEARCH_FOUND_SQL} OR {SEARCH_GUESSED_SQL}
                ORDER BY ts DESC
                LIMIT {SEARCH_RECENT_LIMIT}
                """
            )
            search_recent = search.recent_queries(await cur.fetchall())

    return {
        "summary": summary,
        "recent_violations": recent,
        "total_violations": total_violations,
        "total_spoofed_hits": len(spoofed_hit_ids),
        "spoof_bursts": spoof_bursts,
        "spoof_window_s": spoofing.SPOOF_WINDOW_S,
        "total_bots_seen": total_bots,
        "total_verified": total_verified,
        "discovery_reads": discovery,
        "total_discovery_reads": total_discovery,
        "total_head_probes": total_head_probes,
        "trap_overlap": trap_overlap,
        "trap_totals": trap_totals,
        "searches": {
            "by_bot": search_by_bot,
            "recent": search_recent,
            "total_found": int(search_totals["found"]),
            "total_guessed": int(search_totals["guessed"]),
        },
    }


async def _get_stats_cached() -> dict:
    now = time.monotonic()
    if _stats_cache["data"] is not None and (now - _stats_cache["ts"]) < STATS_TTL_S:
        return _stats_cache["data"]
    async with _stats_lock:
        now = time.monotonic()
        if _stats_cache["data"] is not None and (now - _stats_cache["ts"]) < STATS_TTL_S:
            return _stats_cache["data"]
        data = await _compute_stats()
        _stats_cache["ts"] = time.monotonic()
        _stats_cache["data"] = data
        return data


@app.get("/api/stats")
async def stats(response: Response):
    response.headers["Cache-Control"] = f"public, max-age={STATS_TTL_S}"
    return await _get_stats_cached()


# Build-time SHA baked into the image via the Dockerfile ARG. deploy.sh
# polls this after a stack-deploy to confirm the new code is actually
# serving requests — Mittwald's reported deployedState.image is unreliable
# (it can report the new tag while the container still runs old code).
BUILD_VERSION = os.getenv("BUILD_VERSION", "unknown")


@app.get("/api/version", include_in_schema=False)
async def version(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"version": BUILD_VERSION}


# ── Favicon ──────────────────────────────────────────────────────────────────

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<text x="50%" y="54%" font-size="26" text-anchor="middle" '
    'dominant-baseline="central">🤖</text></svg>'
)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(
        content=FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ── Frontend ─────────────────────────────────────────────────────────────────

# RFC 8288 Link headers for agent discovery. Comma-separated single header is
# equivalent to multiple Link headers per the RFC and simpler to inspect.
HOMEPAGE_LINK_HEADER = ", ".join((
    '</api/stats>; rel="service-desc"; type="application/json"',
    '</llms.txt>; rel="service-doc"; type="text/markdown"',
    '</facts>; rel="describedby"; type="text/html"',
    '</.well-known/api-catalog>; rel="api-catalog"; type="application/linkset+json"',
    f'</.well-known/ai-catalog.json>; rel="ai-catalog"; type="{AI_CATALOG_MEDIA_TYPE}"',
    '</sitemap.xml>; rel="sitemap"',
))


def _wants_markdown(accept_header: str) -> bool:
    # Substring match is enough — anything that names text/markdown in Accept
    # is opting in; browsers send */* or text/html and get HTML by default.
    return "text/markdown" in accept_header.lower()


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    base_headers = {
        "Link": HOMEPAGE_LINK_HEADER,
        "Vary": "Accept",
    }
    if _wants_markdown(request.headers.get("accept", "")):
        # ~4 chars/token is the standard rough estimate for English prose.
        tokens = max(1, len(LLMS_TXT) // 4)
        return Response(
            content=LLMS_TXT,
            media_type="text/markdown; charset=utf-8",
            headers={**base_headers, "X-Markdown-Tokens": str(tokens)},
        )
    with open("templates/index.html") as f:
        html = f.read()
    return HTMLResponse(content=html, headers=base_headers)


# ── HEAD support ─────────────────────────────────────────────────────────────

# Starlette 1.x stopped adding HEAD implicitly to routes that declare GET;
# older versions did it inside Route.__init__. Every @app.get here inherited
# that assumption, so the whole site answered HEAD with 405 — including
# /robots.txt and the honeypots.
#
# On a measurement site that is not cosmetic. Crawlers routinely send HEAD
# before fetching, so a 405 both discards that signal and lets a bot probe a
# Disallow'd honeypot without being recorded as a violation. robots.txt rules
# are method-independent; our enforcement should be too.
#
# Done centrally, after every route is registered, so a new @app.get cannot
# forget it. HEAD then runs the same handler as GET — which means the visit is
# logged identically — and the ASGI server drops the body while keeping the
# Content-Length it would have had, which is what HTTP requires.
def _allow_head_on_get_routes(application: FastAPI) -> list[str]:
    """Add HEAD to every route that declares GET. Returns the paths patched."""
    patched = []
    for route in application.routes:
        # Mounts (e.g. /vendor StaticFiles) expose no .methods and handle HEAD
        # themselves; skip anything without an explicit method set.
        methods = getattr(route, "methods", None)
        if methods and "GET" in methods and "HEAD" not in methods:
            methods.add("HEAD")
            patched.append(getattr(route, "path", "?"))
    return patched


HEAD_ENABLED_PATHS = _allow_head_on_get_routes(app)


# FastAPI computes one operationId per *route* (fixed at creation time from
# whichever method the set happened to yield first) but emits one operation per
# *method*. So a GET+HEAD route produces two operations sharing one id, which
# is invalid OpenAPI — and this site advertises /openapi.json as its machine
# interface from two catalogs, so serving an invalid document is not an option.
#
# HEAD is implied by GET in HTTP and is conventionally left undocumented, so
# the generated document keeps GET only. The duplicate-id warning FastAPI logs
# while generating is expected here and would otherwise fire 13 times on the
# first request; it is filtered narrowly by message so a genuine duplicate
# elsewhere still surfaces.
_generate_openapi = app.openapi


def _openapi_without_head() -> dict:
    if app.openapi_schema is not None:
        return app.openapi_schema
    import warnings

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Duplicate Operation ID.*", category=UserWarning)
        schema = _generate_openapi()
    for path_item in schema.get("paths", {}).values():
        path_item.pop("head", None)
    app.openapi_schema = schema
    return schema


app.openapi = _openapi_without_head
