"""Route-level tests for /search and guessed-search logging.

Run with: python test_search_route.py
Exit 0 if all assertions pass, 1 otherwise.

test_search.py covers matching and parsing as pure functions. This file
covers what only the ASGI stack can show: which rows get logged, and how
often. Only log_visit is stubbed.
"""
import sys

from fastapi.testclient import TestClient

from app import main, search

logged: list[tuple[str, bool, str | None]] = []


async def fake_log_visit(pool, path, ua, ip, is_honeypot=False, signature_status=None,
                         method=None):
    logged.append((path, is_honeypot, method))


main.log_visit = fake_log_visit
UA = {"User-Agent": "Mozilla/5.0 (compatible; GPTBot/1.2)"}


def main_() -> int:
    failures = 0
    total = 0

    def check(label, got, want):
        nonlocal failures, total
        total += 1
        ok = got == want
        print(("PASS " if ok else "FAIL ") + f"{label}: got {got!r}, want {want!r}")
        if not ok:
            failures += 1

    main.app.state.db_pool = None
    client = TestClient(main.app)

    def rows_for(method, url):
        logged.clear()
        resp = client.request(method, url, headers=UA)
        return resp, list(logged)

    resp, rows = rows_for("GET", "/search?q=robots")
    check("search_ok status", resp.status_code, 200)
    check("search_ok html", resp.headers["content-type"].startswith("text/html"), True)
    check("search_ok logged once", rows, [("/search?q=robots", False, "GET")])

    resp, rows = rows_for("GET", "/search")
    check("search_empty status", resp.status_code, 200)
    check("search_empty form", 'name="q"' in resp.text, True)
    check("search_empty logged", rows, [("/search", False, "GET")])

    resp, rows = rows_for("GET", "/search?q=a b")
    check("search_space logged", rows, [("/search?q=a+b", False, "GET")])
    check("search_space round-trips", search.query_from_path(rows[0][0]), "a b")

    resp, rows = rows_for("GET", "/search?s=wp")
    check("search_s_param counts as found", rows, [("/search?q=wp", False, "GET")])

    resp, rows = rows_for("HEAD", "/search?q=x")
    check("head_search status", resp.status_code, 200)
    check("head_search_logged", rows, [("/search?q=x", False, "HEAD")])

    check("llms_mentions_search", "/search" in main.LLMS_TXT, True)
    check("index_has_form", 'action="/search"' in client.get("/", headers=UA).text, True)

    # ── guessed searches (middleware) ──
    resp, rows = rows_for("GET", "/?s=wp")
    check("guess_root", rows, [("/?s=wp", False, "GET")])

    resp, rows = rows_for("GET", "/wp-search.php?search=x")
    check("guess_unknown_path", rows, [("/wp-search.php?search=x", False, "GET")])

    resp, rows = rows_for("GET", "/?page=2")
    check("no_guess_without_param", rows, [])

    main._visit_dedup.clear()
    resp, rows = rows_for("GET", "/llms.txt?q=x")
    check("no_double_llms", rows, [("/llms.txt", False, "GET")])

    resp, rows = rows_for("GET", "/honeypot/a?s=x")
    check("no_double_honeypot", [r[1] for r in rows], [True])

    main._visit_dedup.clear()
    resp, rows = rows_for("GET", "/facts/goodbot-badbot?q=x")
    check("no_double_facts", [r[0] for r in rows], ["/facts/goodbot-badbot"])

    resp, rows = rows_for("GET", "/search?q=x")
    check("no_double_search", len(rows), 1)

    async def failing_log_visit(pool, path, ua, ip, is_honeypot=False, signature_status=None,
                                method=None):
        if "?" in path:
            raise RuntimeError("db down")

    main.log_visit = failing_log_visit
    resp = client.get("/?s=x", headers=UA)
    check("middleware_survives_log_error", resp.status_code, 200)
    main.log_visit = fake_log_visit

    # ── review fixes ──
    check("llms_links_bare_search", "/search?q=" in main.LLMS_TXT, False)

    main._rate_windows.clear()
    logged.clear()
    codes = [client.get(f"/search?q=flood{i}", headers=UA).status_code for i in range(31)]
    check("search_rate_limited 31st is 429", codes[-1], 429)
    check("search_rate_limited logs 30", len(logged), 30)

    main._rate_windows.clear()
    logged.clear()
    codes = [client.get(f"/?s=flood{i}", headers=UA).status_code for i in range(31)]
    check("guess_rate_limited never blocks", set(codes), {200})
    check("guess_rate_limited logs 30", len(logged), 30)
    main._rate_windows.clear()

    print(f"\n{total - failures}/{total} passed")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main_())
