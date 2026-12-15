"""Tests for the pure parts of app.search.

Run with: python test_search.py
Exit 0 if all assertions pass, 1 otherwise.
"""
import sys

from app import search
from app.search import Doc, extract_search_query, query_from_path


def main() -> int:
    failures = 0

    def check(label, got, want):
        nonlocal failures
        ok = got == want
        print(("PASS " if ok else "FAIL ") + f"{label}: got {got!r}, want {want!r}")
        if not ok:
            failures += 1

    check("extract_basic", extract_search_query([("q", "foo")]), "foo")
    check("extract_priority", extract_search_query([("q", "b"), ("s", "a")]), "a")
    check("extract_skips_empty", extract_search_query([("q", ""), ("q", "foo")]), "foo")
    check("extract_blank_is_none", extract_search_query([("q", "  ")]), None)
    check("extract_trims", len(extract_search_query([("q", "x" * 5000)])), 200)
    check("extract_none", extract_search_query([("page", "2")]), None)

    check("query_from_path", query_from_path("/?s=hello%20world"), "hello world")
    check("query_from_path_none", query_from_path("/search"), None)

    docs = [Doc("/a", "Zeta", "robots here"), Doc("/b", "Robots", "x")]
    check("search_title_first", [d.url for d in search.search("ROBOTS", docs)], ["/b", "/a"])
    many = [Doc(f"/{i}", f"t{i}", "match") for i in range(30)]
    check("search_limit", len(search.search("match", many)), 20)
    check("search_no_match", search.search("nothing-like-this", docs), [])

    # The base template ships its own <script>, so probe with a unique tag.
    page = search.render_results_html("<xss-probe>", [])
    check("render_escapes_query", ("&lt;xss-probe&gt;" in page, "<xss-probe>" in page), (True, False))
    check("render_has_form", 'name="q"' in search.render_results_html(None, []), True)

    loaded = search.load_docs()
    check("load_docs_nonempty", len(loaded) > 0, True)
    check("load_docs_urls",
          all(d.url.startswith(("/blog/", "/facts/")) for d in loaded), True)

    print(f"\n{'OK' if failures == 0 else 'FAILED'}: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
