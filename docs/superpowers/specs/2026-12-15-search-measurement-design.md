# Search measurement — design

Date: 2026-12-15 · Size: small change

## Intent

Measure which bots trigger a simple site search, so the numbers can be
compared with the measurement in another project. The measurement runs on
the server only. Searches count as a positive signal, like discovery
reads. They are not a trap.

## Goals

- A real, working `/search?q=…` that returns matches from the site's own
  content.
- Log every search, together with the query, so we know which bot searched
  for what.
- Separate two behaviours:
  - **found**: the bot used `/search`, the endpoint the page advertises.
  - **guessed**: the bot sent a common search parameter (`s`, `q`,
    `search`, `query`) to any other path, for example WordPress-style
    `/?s=`.

## Non-goals / anti-goals

- No client-side or WASM search engine, no new dependencies.
- No change to `robots.txt` and no change to the honeypot list.
- Searches never count as honeypot hits (`is_honeypot=0`).
- Search must not log the same request twice.

## Approaches

- **A**: only the `/search` endpoint.
- **B (chosen)**: A, plus logging of guessed search parameters on every
  other path.
- **C**: a separate search service, for example WASM through wasmtime.
  Rejected: a few dozen pages do not need a second process or a new
  dependency.

Olivier chose B, because it also shows bots that guess search URLs
without having seen the form.

## Design

- **New module `app/search.py`** (`main.py` is already over 4,000 lines).
  - Index: at startup, load the title and body of `content/blog/*.md` and
    `content/facts/*.md` into memory.
  - Matching: case-insensitive substring match on title and body. Results
    are ranked with title matches first, and show at most 20 hits.
  - `extract_search_query(query_params) -> str | None` reads the first
    non-empty value of `s`, `q`, `search` or `query`. This is a pure
    function, so it is easy to test.
- **`GET /search`** (HTML) returns a minimal results page in the site's
  style. It logs path `/search?q=<query>` through `log_visit`, with
  `is_honeypot=False`. The query is trimmed to 200 characters, and the
  whole path is cut to `MAX_PATH_LEN` as before. An empty `q` shows the
  form and is logged as plain `/search`.
- **Guessed searches** go through a small HTTP middleware. It logs the
  request, with path and query string, when all of these are true:
  - a search parameter is present,
  - the path is not `/search`,
  - the path is not a honeypot path or a discovery path, because those
    routes already log themselves.

  The request then goes on unchanged, and the middleware never alters the
  response.
- **Form**: a small `<form action="/search" method="get">` on the
  dashboard (`templates/index.html`), plus a link in `llms.txt`.
- **No schema change.** Searches are rows in `visits`, recognised by path:
  - `found`: the path starts with `/search`.
  - `guessed`: the path contains `?` and one of the search parameters,
    and is not a `/search` path.
- **Stats**: `/api/stats` gets a `searches` block with, for each bot,
  `found` and `guessed` counts and the most recent 10 queries. The
  dashboard gets a small "Searches" table next to Discovery Reads.

## My calls (correct me if wrong)

- Searches are not deduplicated: every query is its own signal. A rate
  limit of 30 per minute per IP protects the table: `/search` answers 429
  above it, and guessed searches above it are simply not logged.
- HEAD requests are logged but counted in neither bucket. They check a link;
  they do not search.
- The dashboard shows the raw query text, HTML-escaped. It comes from
  bots, but it could come from a person. If that is a privacy concern,
  show only the counts.
- The parameter list is `s`, `q`, `search` and `query`.

## Left to the builder

- Exact HTML of the results page.
- The SQL for the stats aggregation, which follows the existing
  `_aggregate_discovery_rows` pattern.
- Tests: `extract_search_query`, matching and ranking, the middleware's
  skip rules (`/search`, honeypot, discovery), and that the `/search`
  route logs one row.
