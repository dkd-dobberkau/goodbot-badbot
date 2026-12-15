"""Site search: a real, deliberately simple search over the blog and facts.

The search exists to be measured, not to be clever. Every query is logged by
the caller (main.py), so the matching only has to be good enough that a
search here is a reasonable thing for a bot to do: substring match, titles
first. Imports stay stdlib-only; blog/facts are loaded lazily on first use.
"""

from __future__ import annotations

import html as _html
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

from app.bots import (
    CLASS_BROWSER_UA, CLASS_LABELS, CLASS_ORDER, CLASS_SELF, CLASS_UNKNOWN, classify_ua,
)

# Order is priority: `s` is WordPress's parameter and the one probes guess most.
SEARCH_PARAMS: tuple[str, ...] = ("s", "q", "search", "query")
MAX_QUERY_LEN = 200
MAX_RESULTS = 20


@dataclass(frozen=True)
class Doc:
    url: str
    title: str
    text: str
    summary: str = ""
    kind: str = ""  # "Blog" or "Fact", shown on the results page


def extract_search_query(params: Iterable[tuple[str, str]]) -> str | None:
    """First non-blank search value from (key, value) pairs, trimmed."""
    values: dict[str, str] = {}
    for key, value in params:
        value = (value or "").strip()
        if key in SEARCH_PARAMS and value and key not in values:
            values[key] = value
    for key in SEARCH_PARAMS:
        if key in values:
            return values[key][:MAX_QUERY_LEN]
    return None


def query_from_path(path: str) -> str | None:
    return extract_search_query(parse_qsl(urlsplit(path).query))


_DOCS: list[Doc] | None = None


def load_docs() -> list[Doc]:
    global _DOCS
    if _DOCS is None:
        from app import blog, facts
        docs = [Doc(f"/blog/{p.slug}", p.title, blog.parse_frontmatter(p.md)[1],
                    p.summary, "Blog")
                for p in blog.list_posts()]
        docs += [Doc(f"/facts/{f.slug}", f.title, blog.parse_frontmatter(f.md)[1],
                     f.summary, "Fact")
                 for f in facts.list_facts()]
        _DOCS = docs
    return _DOCS


def search(query: str, docs: list[Doc]) -> list[Doc]:
    needle = query.casefold()
    in_title = [d for d in docs if needle in d.title.casefold()]
    in_body = [d for d in docs if d not in in_title and needle in d.text.casefold()]
    return (in_title + in_body)[:MAX_RESULTS]


def render_results_html(query: str | None, results: list[Doc]) -> str:
    """Results page in the blog's layout (blog.css styles every class used)."""
    from app import blog
    value = _html.escape(query or "", quote=True)
    form = (
        '<form class="site-search" action="/search" method="get" role="search">'
        '<label for="q">Search the blog and facts</label>'
        f'<input id="q" type="search" name="q" value="{value}" maxlength="{MAX_QUERY_LEN}">'
        '<button type="submit">Search</button></form>'
    )
    if query is None:
        body = ""
    elif not results:
        body = f'<p class="empty">No results for “{value}”.</p>'
    else:
        rows = "".join(
            '<li class="post-link">'
            f'<a href="{_html.escape(d.url, quote=True)}">'
            f'<span class="post-title">{_html.escape(d.title)}</span></a>'
            f'<div class="post-meta">{_html.escape(d.kind)}</div>'
            + (f'<p class="post-summary">{_html.escape(d.summary)}</p>' if d.summary else "")
            + "</li>"
            for d in results
        )
        noun = "result" if len(results) == 1 else "results"
        body = (f'<p class="search-count">{len(results)} {noun} for “{value}”</p>'
                f'<ul class="post-list search-results">{rows}</ul>')
    content = (f'<main class="article" id="main"><h1 class="article-title">Search</h1>'
               f"{form}{body}</main>")
    return blog._page("Search", content)


# ── stats ────────────────────────────────────────────────────────────────────

# Same taxonomy as the Discovery Reads table: one row per named bot, one row
# each for the anonymous classes, our own probes dropped.
_COLLAPSED_CLASSES = frozenset({CLASS_BROWSER_UA, CLASS_UNKNOWN})


def aggregate_search_rows(rows: list[dict]) -> list[dict]:
    """Fold per-user-agent found/guessed counts into classified display rows."""
    grouped: dict[tuple[str, str, str], dict] = {}
    for row in rows:
        ua_class, name, operator = classify_ua(row.get("user_agent") or "")
        if ua_class == CLASS_SELF:
            continue
        if ua_class in _COLLAPSED_CLASSES:
            name, operator = CLASS_LABELS[ua_class], "—"
        entry = grouped.setdefault((ua_class, name, operator), {
            "bot_class": ua_class, "class_label": CLASS_LABELS[ua_class],
            "bot_name": name, "operator": operator,
            "ua_count": 0, "found": 0, "guessed": 0, "last_seen": None,
        })
        entry["ua_count"] += 1
        entry["found"] += int(row.get("found") or 0)
        entry["guessed"] += int(row.get("guessed") or 0)
        last_seen = row.get("last_seen")
        if last_seen is not None and (entry["last_seen"] is None or last_seen > entry["last_seen"]):
            entry["last_seen"] = last_seen
    return sorted(grouped.values(), key=lambda e: (
        CLASS_ORDER.index(e["bot_class"]), -(e["found"] + e["guessed"]), e["bot_name"]))


def recent_queries(rows: list[dict]) -> list[dict]:
    """Recent search rows as (query, found|guessed, bot); empty searches dropped."""
    out = []
    for row in rows:
        path = row.get("path") or ""
        query = query_from_path(path)
        ua_class, name, _ = classify_ua(row.get("user_agent") or "")
        if query is None or ua_class == CLASS_SELF:
            continue
        out.append({
            "query": query,
            "kind": "found" if path.startswith("/search?") else "guessed",
            "bot_name": name,
            "ts": row.get("ts"),
        })
    return out
