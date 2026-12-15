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

    styled = search.render_results_html(
        "robots", [Doc("/facts/x", "Robots", "body", summary="A <short> summary", kind="Fact")])
    check("render_uses_article_main", '<main class="article" id="main">' in styled, True)
    check("render_uses_post_list", 'class="post-list search-results"' in styled, True)
    check("render_shows_kind", '<div class="post-meta">Fact</div>' in styled, True)
    check("render_escapes_summary", "A &lt;short&gt; summary" in styled, True)

    loaded = search.load_docs()
    check("load_docs_has_summaries", any(d.summary for d in loaded), True)
    check("load_docs_kinds", {d.kind for d in loaded}, {"Blog", "Fact"})
    check("load_docs_nonempty", len(loaded) > 0, True)
    check("load_docs_urls",
          all(d.url.startswith(("/blog/", "/facts/")) for d in loaded), True)

    gpt_a = "Mozilla/5.0 (compatible; GPTBot/1.2)"
    gpt_b = "Mozilla/5.0 (compatible; GPTBot/1.3)"
    self_ua = "goodbot-badbot-deploy-check/1.0"
    agg = search.aggregate_search_rows([
        {"user_agent": gpt_a, "found": 1, "guessed": 0, "last_seen": "2026-12-01"},
        {"user_agent": gpt_b, "found": 0, "guessed": 2, "last_seen": "2026-12-02"},
        {"user_agent": self_ua, "found": 5, "guessed": 5, "last_seen": "2026-12-03"},
    ])
    check("aggregate_groups",
          [(r["bot_name"], r["found"], r["guessed"], r["ua_count"], r["last_seen"]) for r in agg],
          [("GPTBot", 1, 2, 2, "2026-12-02")])
    check("aggregate_drops_self", any(r["bot_name"] == "Self-test" for r in agg), False)

    recent = search.recent_queries([
        {"path": "/search?q=a", "user_agent": gpt_a, "ts": "t1"},
        {"path": "/?s=b", "user_agent": gpt_a, "ts": "t2"},
        {"path": "/search", "user_agent": gpt_a, "ts": "t3"},
        {"path": "/search?q=c", "user_agent": self_ua, "ts": "t4"},
    ])
    check("recent_kinds", [(r["query"], r["kind"], r["bot_name"]) for r in recent],
          [("a", "found", "GPTBot"), ("b", "guessed", "GPTBot")])

    print(f"\n{'OK' if failures == 0 else 'FAILED'}: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
