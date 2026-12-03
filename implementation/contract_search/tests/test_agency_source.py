from datetime import datetime, timezone

import requests

from contract_search.agency_source import AgencyConfig, AgencySite, AgencySource
from contract_search.config import Profile
from contract_search.sources import gather_sources

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)
PROFILE = Profile(name="T", queries=("data",), title_weights={"data": 1, "data architect": 100}, locations=("london",),
                  remote="hybrid_or_remote_ok", skills=("python",))


class Resp:
    def __init__(self, status=200, text=""):
        self.status_code, self.text = status, text
        self.content = text.encode("utf-8")


class FakeSession:
    def __init__(self, routes):
        self.routes, self.headers, self.calls = routes, {}, []

    def get(self, url, timeout=None):
        self.calls.append(url)
        r = self.routes.get(url, Resp(404))
        if isinstance(r, Exception):
            raise r
        return r


def urlset(*entries):
    body = "".join(f"<url><loc>{u}</loc>{f'<lastmod>{d}</lastmod>' if d else ''}</url>" for u, d in entries)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'


def page(title):
    return ('<html><script type="application/ld+json">{"@type":"WebPage","mainEntity":{"@type":"JobPosting","title":"%s",'
            '"hiringOrganization":{"name":"Acme"},"description":"<p>Contract</p>"}}</script></html>' % title)


def cfg(sites, delay=3.0, pages=10, children=15):
    return AgencyConfig("ua", 5, delay, pages, children, tuple(sites))


def source(config, routes, max_age=30):
    sleeps = []
    sess = FakeSession(routes)
    src = AgencySource(config, max_age, session=sess, sleep=sleeps.append, clock=lambda: 0.0, now=lambda: NOW)
    return src, sess, sleeps


SITE = AgencySite("a", "https://a.test/sitemap.xml", "/job/", slug_filter=False)


def _delays(robots_delay, default):
    sm = urlset(("https://a.test/job/x", "2026-12-02"))
    routes = {"https://a.test/robots.txt": Resp(200, f"User-agent: *\nCrawl-delay: {robots_delay}\n"),
              "https://a.test/sitemap.xml": Resp(200, sm), "https://a.test/job/x": Resp(200, page("x"))}
    src, _, sleeps = source(cfg([SITE], delay=default), routes)
    src.gather(PROFILE)
    return sleeps


def test_effective_delay_is_max_of_robots_and_default():
    assert max(_delays(10, 3)) == 10
    assert max(_delays(10, 20)) == 20


def test_dated_newest_first_undated_last_and_old_skipped_before_fetch():
    sm = urlset(("https://a.test/job/old", "2026-01-01"), ("https://a.test/job/undated", None),
                ("https://a.test/job/new", "2026-12-02"), ("https://a.test/job/mid", "2026-11-20"))
    routes = {"https://a.test/robots.txt": Resp(200, "User-agent: *\nAllow: /\n"),
              "https://a.test/sitemap.xml": Resp(200, sm),
              **{f"https://a.test/job/{k}": Resp(200, page(k)) for k in ("old", "undated", "new", "mid")}}
    src, sess, _ = source(cfg([SITE], pages=3), routes)
    listings, skips, _ = src.gather(PROFILE)
    assert [x.title for x in listings] == ["new", "mid", "undated"]
    assert "https://a.test/job/old" not in sess.calls and skips == []
    assert listings[0].source.value == "agency:a"


def test_child_sitemap_overflow_is_a_skip():
    idx = ('<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           + "".join(f"<sitemap><loc>https://a.test/c{i}.xml</loc></sitemap>" for i in range(3)) + "</sitemapindex>")
    routes = {"https://a.test/robots.txt": Resp(200, ""), "https://a.test/sitemap.xml": Resp(200, idx)}
    src, _, _ = source(cfg([SITE], children=2), routes)
    listings, skips, _ = src.gather(PROFILE)
    assert listings == [] and skips == [("agency:a", "sitemap index exceeds 2 children (3)")]


def test_page_failure_does_not_drop_the_site_and_disabled_is_a_skip():
    sm = urlset(("https://a.test/job/bad", "2026-12-02"), ("https://a.test/job/ok", "2026-12-01"))
    routes = {"https://a.test/robots.txt": Resp(200, ""), "https://a.test/sitemap.xml": Resp(200, sm),
              "https://a.test/job/bad": requests.ConnectionError("boom"), "https://a.test/job/ok": Resp(200, page("ok"))}
    off = AgencySite("b", "https://b.test/s.xml", "/job/", enabled=False, skip_reason="off")
    src, _, _ = source(cfg([SITE, off]), routes)
    listings, skips, _ = src.gather(PROFILE)
    assert [x.title for x in listings] == ["ok"] and skips == [("agency:b", "off")]


def test_robots_disallow_is_a_site_skip():
    routes = {"https://a.test/robots.txt": Resp(200, "User-agent: *\nDisallow: /\n")}
    src, sess, _ = source(cfg([SITE]), routes)
    _, skips, _ = src.gather(PROFILE)
    assert skips and "robots.txt disallows" in skips[0][1] and sess.calls == ["https://a.test/robots.txt"]


def test_facade_turns_a_raising_source_into_a_skip():
    class Boom:
        name = "boom"

        def gather(self, profile):
            raise RuntimeError("x")

    listings, skips, counts = gather_sources([Boom()], PROFILE)
    assert listings == [] and skips == [("boom", "RuntimeError: x")] and counts == {}


def _slug_routes(slugs):
    sm = urlset(*[(f"https://a.test/job/{s}", "2026-12-02") for s in slugs])
    return {"https://a.test/robots.txt": Resp(200, ""), "https://a.test/sitemap.xml": Resp(200, sm),
            **{f"https://a.test/job/{s}": Resp(200, page(s)) for s in slugs}}


def test_slug_filter_spends_the_page_budget_on_candidates_and_counts_the_funnel():
    slugs = ["nurse-1", "data-architect-2", "data-architect-ni-3", "cook-4"]
    site = AgencySite("a", "https://a.test/sitemap.xml", "/job/", title_slug_exclude=("ni",))
    src, sess, _ = source(cfg([site], pages=2), _slug_routes(slugs))
    listings, skips, counts = src.gather(PROFILE)
    assert [x.title for x in listings] == ["data-architect-2"] and skips == []
    assert counts == {"agency:a": {"urls": 4, "dropped_exclude": 1, "dropped_slug": 2, "fetched": 1, "kept": 1}}
    assert not any("nurse" in c or "cook" in c for c in sess.calls)


def test_no_slug_match_is_its_own_skip_and_slug_filter_false_disables_it():
    site = AgencySite("a", "https://a.test/sitemap.xml", "/job/")
    src, _, _ = source(cfg([site]), _slug_routes(["nurse-1"]))
    _, skips, _ = src.gather(PROFILE)
    assert skips == [("agency:a", "no job URL matches slug filter")]
    src, _, _ = source(cfg([AgencySite("a", "https://a.test/sitemap.xml", "/job/", slug_filter=False)]), _slug_routes(["nurse-1"]))
    listings, skips, _ = src.gather(PROFILE)
    assert len(listings) == 1 and skips == []
