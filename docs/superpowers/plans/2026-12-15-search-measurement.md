# Search Measurement Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Log which bots use a site search: either the advertised `/search` ("found") or a common search parameter on any other path ("guessed"), and show both per bot in `/api/stats` and on the dashboard.

**Architecture:** A new module, `app/search.py`, holds the pure parts: the parameter parsing, the in-memory index over `content/blog` and `content/facts`, the matching, the results page and the stats aggregation. `app/main.py` adds the `/search` route, an HTTP middleware for guessed searches, and a `searches` block in `_compute_stats`. Searches are ordinary `visits` rows, told apart by path, so there is no schema change.

**Tech Stack:** Python 3.12, FastAPI, aiomysql, and vanilla JS in `templates/index.html`. Tests are plain scripts in the repo root (`python test_x.py`, exit 0 means all PASS) that use the `check()` helper pattern from `test_catalog_route.py`.

**Spec:** `docs/superpowers/specs/2026-12-15-search-measurement-design.md`

## Global Constraints

- No new dependencies; `requirements.txt` stays as it is.
- No change to `robots.txt`, `HONEYPOT_PATHS` or IP hashing.
- Search rows are always `is_honeypot=False`.
- Search parameters, in priority order: `("s", "q", "search", "query")`.
- The query is trimmed to 200 characters (`MAX_QUERY_LEN = 200`). The stored path is still cut to `MAX_PATH_LEN` (500) inside `log_visit`.
- At most 20 results (`MAX_RESULTS = 20`). Title matches rank before body-only matches.
- Searches are not deduplicated: do not call `_should_log_meta_visit` for them.
- Every logged row goes through `log_visit` (self-tooling filter, bot-verify).
- Query text on the dashboard is HTML-escaped with the template's existing `esc()`.
- Async only, parameterised SQL only (`%s`), and no `utcnow()`.

## Review Focus

1. **Query containing HTML or script** (`q=<script>alert(1)</script>`): the results page and the dashboard both show it escaped. → Task 1 test `render_escapes_query`; Task 4 uses `esc()`.
2. **Very long or repeated parameters** (`?q=` with 5,000 characters, `?q=&q=foo`): the stored query is at most 200 characters, and the first non-empty value wins. → Task 1 tests `extract_trims`, `extract_skips_empty`.
3. **Guessed search on a path that logs itself** (`/llms.txt?q=x`, `/honeypot/a?s=x`, `/facts/foo?q=x`): exactly one row, the route's own; the middleware adds nothing. → Task 3 tests.
4. **HEAD and POST requests** to `/search` and to `/?s=`: the method is recorded, and the route does not crash on HEAD. → Task 2 test `head_search_logged`.
5. **Middleware failing to log** (DB down): the request is still answered normally. → Task 3 test `middleware_survives_log_error`.

---

### Task 1: Pure search module

**Files:**
- Create: `app/search.py`
- Test: `test_search.py`

**Interfaces:**
- Produces:
  - `SEARCH_PARAMS: tuple[str, ...] = ("s", "q", "search", "query")`
  - `MAX_QUERY_LEN = 200`, `MAX_RESULTS = 20`
  - `extract_search_query(params: Mapping[str, str] | Iterable[tuple[str, str]]) -> str | None`: takes a list of `(key, value)` pairs (what `request.query_params.multi_items()` and `urllib.parse.parse_qsl` both return). Returns the first non-empty, stripped value whose key is in `SEARCH_PARAMS`, trimmed to `MAX_QUERY_LEN`. Parameter order in `SEARCH_PARAMS` decides between keys; for the same key, the first value wins. Returns `None` if there is none.
  - `query_from_path(path: str) -> str | None`: `extract_search_query(parse_qsl(urlsplit(path).query))`.
  - `@dataclass(frozen=True) class Doc: url: str; title: str; text: str`
  - `load_docs() -> list[Doc]`: blog posts (`/blog/<slug>`, from `blog.list_posts()`) and facts (`/facts/<slug>`, from `facts.list_facts()`). For `text`, use the raw Markdown body. Cache it lazily in a module-level variable, like `blog._registry`.
  - `search(query: str, docs: list[Doc]) -> list[Doc]`: case-insensitive substring match, titles first, at most `MAX_RESULTS`.
  - `render_results_html(query: str | None, results: list[Doc]) -> str`: a page with a `<form action="/search" method="get">` that has an input `name="q"`, the escaped query as its value, and a list of result links. With no query, show the form only. Reuse the `_page`/base-template pattern from `app/blog.py`.

- [ ] **Step 1: Write the failing tests** in `test_search.py`, using the `check()` pattern:
  - `extract_basic`: `extract_search_query([("q", "foo")]) == "foo"`
  - `extract_priority`: `[("q", "b"), ("s", "a")]` gives `"a"`
  - `extract_skips_empty`: `[("q", ""), ("q", "foo")]` gives `"foo"`, and `[("q", "  ")]` gives `None`
  - `extract_trims`: `[("q", "x" * 5000)]` gives a string of length 200
  - `extract_none`: `[("page", "2")]` gives `None`
  - `query_from_path`: `"/?s=hello%20world"` gives `"hello world"`, and `"/search"` gives `None`
  - `search_title_first`: with docs `[Doc("/a", "Zeta", "robots here"), Doc("/b", "Robots", "x")]`, `search("ROBOTS", docs)` returns urls `["/b", "/a"]`
  - `search_limit`: 30 matching docs give 20 results
  - `search_no_match`: returns `[]`
  - `render_escapes_query`: the output of `render_results_html("<script>", [])` contains `&lt;script&gt;` and not `<script>`
  - `load_docs_nonempty`: `load_docs()` is non-empty, and every `url` starts with `/blog/` or `/facts/`

- [ ] **Step 2: Run `.venv/bin/python test_search.py`.** Expected: an ImportError, `app.search` does not exist yet.

- [ ] **Step 3: Implement `app/search.py`** with the interfaces above. Keep it stdlib-only at import time, as `blog.py` does.

- [ ] **Step 4: Run `.venv/bin/python test_search.py`.** Expected: every line PASS, exit 0.

- [ ] **Step 5: Commit** `feat(search): add pure search module`

---

### Task 2: `/search` route, form and llms.txt link

**Files:**
- Modify: `app/main.py`: add the route next to the blog/facts routes, add one line to `LLMS_TXT` (around line 1126, under "Live data" or a new "Search" line), and add `/search` to `sitemap.xml` if static pages are listed there.
- Modify: `templates/index.html`: add a small search form in the `.hero` section (around line 732).
- Test: `test_search_route.py`

**Interfaces:**
- Consumes: `search.extract_search_query`, `search.load_docs`, `search.search`, `search.render_results_html` (Task 1).
- Produces: `@app.api_route("/search", methods=["GET", "HEAD"])`. When a query is present it logs path `"/search?" + urlencode({"q": query})`, otherwise `"/search"`. It reads the query from `extract_search_query(request.query_params.multi_items())`, so `/search?s=x` counts as found too.

- [ ] **Step 1: Write the failing tests** in `test_search_route.py`. Copy the setup from `test_catalog_route.py`: a fake `log_visit` that appends `(path, is_honeypot, method)`, plus `main.app.state.db_pool = None`.
  - `search_ok`: `GET /search?q=robots` returns 200 with text/html, and exactly one row is logged, `("/search?q=robots", False, "GET")`.
  - `search_empty`: `GET /search` returns 200, the body contains `name="q"`, and the logged path is `"/search"`.
  - `search_space`: `GET /search?q=a b` logs `"/search?q=a+b"`, and `search.query_from_path` of that path gives `"a b"`.
  - `head_search_logged`: `HEAD /search?q=x` returns 200, and the logged method is `"HEAD"`.
  - `llms_mentions_search`: `"/search" in main.LLMS_TXT`.
  - `index_has_form`: `GET /` has `action="/search"` in its body.

- [ ] **Step 2: Run `.venv/bin/python test_search_route.py`.** Expected: FAIL on `/search` (404).

- [ ] **Step 3: Implement the route.** Take the IP from `request.client.host`, as the other routes do, and pass `signature_status=request.state.signature_status` and `method=request.method`. Add the form to the hero section, using the existing CSS variables and an accessible `<label>`. Add the `LLMS_TXT` line.

- [ ] **Step 4: Run both test files.** Expected: all PASS.

- [ ] **Step 5: Commit** `feat(search): serve /search and log every query`

---

### Task 3: Middleware for guessed searches

**Files:**
- Modify: `app/main.py`: add the middleware. Declare it **before** `signature_verification_middleware` (around line 600), so it runs inside it and `request.state.signature_status` is set. Add a short comment that explains this ordering.
- Test: `test_search_route.py` (extend it)

**Interfaces:**
- Consumes: `search.extract_search_query` (Task 1), `HONEYPOT_PATHS`, `CATALOG_DISCOVERY_PATHS`, `CATALOG_DISCOVERY_PREFIXES`, `MCP_MANIFEST_PATHS`.
- Produces:
  - `SELF_LOGGING_PATHS: frozenset[str]`: `/robots.txt`, `/sitemap.xml`, `/feed.xml`, `/search`, `*CATALOG_DISCOVERY_PATHS` and `*MCP_MANIFEST_PATHS`. Define it after `CATALOG_DISCOVERY_PATHS` exists; the middleware reads it at request time, so the order of definitions in the module does not matter for the middleware.
  - `def _is_self_logging(path: str) -> bool`: true if the path is in `SELF_LOGGING_PATHS`, starts with any `CATALOG_DISCOVERY_PREFIXES` entry, or matches a honeypot (`path == hp or path.startswith(hp + "/")`).
  - `search_guess_middleware`: if `extract_search_query(request.query_params.multi_items())` is truthy and `not _is_self_logging(path)`, it calls `await log_visit(pool, f"{path}?{request.url.query}", ua, ip, is_honeypot=False, signature_status=..., method=request.method)` inside `try/except Exception`, and logs the exception with `logging.getLogger(__name__).exception`. It then always `return await call_next(request)`, and never changes the response.

- [ ] **Step 1: Write the failing tests:**
  - `guess_root`: `GET /?s=wp` logs exactly one row, `("/?s=wp", False, "GET")`.
  - `guess_unknown_path`: `GET /wp-search.php?search=x` logs one row with that path and query (status 404 is fine).
  - `no_guess_without_param`: `GET /?page=2` logs nothing.
  - `no_double_llms`: `GET /llms.txt?q=x` logs only `"/llms.txt"`. Reset `main._meta_visit_cache` or the equivalent dedup state first, so the route actually logs.
  - `no_double_honeypot`: `GET /honeypot/a?s=x` logs exactly one row, with `is_honeypot=True`.
  - `no_double_facts`: `GET /facts/<any existing slug>?q=x` logs only the facts path.
  - `no_double_search`: `GET /search?q=x` logs exactly one row.
  - `middleware_survives_log_error`: with a fake `log_visit` that raises `RuntimeError` for paths containing `"?"`, `GET /?s=x` still returns 200.

- [ ] **Step 2: Run `.venv/bin/python test_search_route.py`.** Expected: the new tests FAIL.

- [ ] **Step 3: Implement `SELF_LOGGING_PATHS`, `_is_self_logging` and the middleware.**

- [ ] **Step 4: Run all test files** with `for t in test_*.py; do .venv/bin/python "${t}" || echo "FAILED ${t}"; done`. Expected: no `FAILED` line.

- [ ] **Step 5: Commit** `feat(search): log guessed search parameters on any path`

---

### Task 4: Stats block and dashboard table

**Files:**
- Modify: `app/search.py`: add the aggregation.
- Modify: `app/main.py`: add two queries in `_compute_stats` after the trap-overlap query, and a `"searches"` key in the returned dict.
- Modify: `templates/index.html`: add a new `<section class="discovery-section">` "Searches" after "Discovery Reads", and render it in `renderStats`.
- Test: `test_search.py` (extend it)

**Interfaces:**
- Consumes: `bots.classify_ua`, `CLASS_LABELS`, `CLASS_ORDER`, `CLASS_SELF` from `app/bots.py`, and `query_from_path` (Task 1).
- Produces:
  - `aggregate_search_rows(rows: list[dict]) -> list[dict]`. Input rows have the keys `user_agent`, `found`, `guessed` and `last_seen`. It groups like `_aggregate_discovery_rows` (drop `CLASS_SELF`, collapse browser and unknown, sort by class, then by `-(found+guessed)`). Output rows have the keys `bot_class`, `class_label`, `bot_name`, `operator`, `ua_count`, `found`, `guessed` and `last_seen`.
  - `recent_queries(rows: list[dict]) -> list[dict]`. Input rows have the keys `path`, `user_agent` and `ts`. Output rows have the keys `query` (from `query_from_path`; rows without a query are dropped), `kind` (`"found"` if the path starts with `/search`, otherwise `"guessed"`), `bot_name` (the second element of `classify_ua`) and `ts`.
  - The `/api/stats` key `"searches"` is `{"by_bot": [...], "recent": [...], "total_found": int, "total_guessed": int}`.
  - SQL predicates (MySQL, `%%` escaped):
    - found: `(path = '/search' OR path LIKE '/search?%%')`
    - guessed: `(path LIKE '%%?%%' AND path NOT LIKE '/search?%%' AND is_honeypot = 0)`
  - The by-bot query is `GROUP BY COALESCE(user_agent,'')` with `LIMIT DISCOVERY_UA_GROUP_LIMIT`. The recent query is `ORDER BY ts DESC LIMIT 10` over `found OR guessed`.

- [ ] **Step 1: Write the failing tests:**
  - `aggregate_groups`: two rows with GPTBot UAs (found 1/guessed 0, and found 0/guessed 2) fold into one row with `found == 1`, `guessed == 2` and `ua_count == 2`.
  - `aggregate_drops_self`: a row with a self-tooling UA (any marker from `SELF_TOOLING_UA_MARKERS`) is dropped.
  - `recent_kinds`: the paths `"/search?q=a"` and `"/?s=b"` give `kind` values `"found"` and `"guessed"`, with queries `"a"` and `"b"`.
  - `recent_drops_noquery`: the path `"/search"` is dropped.

- [ ] **Step 2: Run `.venv/bin/python test_search.py`.** Expected: the new tests FAIL.

- [ ] **Step 3: Implement both functions, the two SQL queries and the `"searches"` key.**

- [ ] **Step 4: Build the dashboard section.**
  - It has a heading "Searches — who uses the search box, who guesses one", and one intro paragraph explaining found versus guessed.
  - The table columns are Class, Bot, Operator, Found, Guessed and Last seen, reusing the discovery table's `cell()` and name-cell logic.
  - Below the table is a small list of the 10 most recent queries: query, kind, bot and time. Every value goes through `esc()`.
  - The empty state reads "No searches logged yet."

- [ ] **Step 5: Verify locally.**
  - Run `docker compose up -d --build`, then `curl -s "http://localhost:8000/search?q=robots" -A "GPTBot/1.0"` and `curl -s "http://localhost:8000/?s=test" -A "GPTBot/1.0"`. Then wait 6 s for the stats cache.
  - `curl -s http://localhost:8000/api/stats | python3 -c "import json,sys; print(json.load(sys.stdin)['searches'])"` should show GPTBot with `found 1, guessed 1` and two recent queries.
  - Open the dashboard in a browser and check the table in both themes.

- [ ] **Step 6: Run every test file** with the loop from Task 3. Expected: no `FAILED` line.

- [ ] **Step 7: Commit** `feat(search): show searches per bot in stats and dashboard`
