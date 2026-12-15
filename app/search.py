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

# Order is priority: `s` is WordPress's parameter and the one probes guess most.
SEARCH_PARAMS: tuple[str, ...] = ("s", "q", "search", "query")
MAX_QUERY_LEN = 200
MAX_RESULTS = 20


@dataclass(frozen=True)
class Doc:
    url: str
    title: str
    text: str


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
        docs = [Doc(f"/blog/{p.slug}", p.title, blog.parse_frontmatter(p.md)[1])
                for p in blog.list_posts()]
        docs += [Doc(f"/facts/{f.slug}", f.title, blog.parse_frontmatter(f.md)[1])
                 for f in facts.list_facts()]
        _DOCS = docs
    return _DOCS


def search(query: str, docs: list[Doc]) -> list[Doc]:
    needle = query.casefold()
    in_title = [d for d in docs if needle in d.title.casefold()]
    in_body = [d for d in docs if d not in in_title and needle in d.text.casefold()]
    return (in_title + in_body)[:MAX_RESULTS]


def render_results_html(query: str | None, results: list[Doc]) -> str:
    from app import blog
    value = _html.escape(query or "", quote=True)
    form = (
        '<form action="/search" method="get" role="search">'
        '<label for="q">Search this site</label> '
        f'<input id="q" type="search" name="q" value="{value}" maxlength="{MAX_QUERY_LEN}"> '
        '<button type="submit">Search</button></form>'
    )
    if query is None:
        body = ""
    elif not results:
        body = f'<p class="empty">No results for “{value}”.</p>'
    else:
        items = "".join(
            f'<li><a href="{_html.escape(d.url, quote=True)}">{_html.escape(d.title)}</a></li>'
            for d in results
        )
        body = f"<p>{len(results)} result(s) for “{value}”:</p><ul>{items}</ul>"
    return blog._page("Search", f"<h1>Search</h1>{form}{body}")
