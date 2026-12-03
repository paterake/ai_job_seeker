# BUILD-TIME SCAFFOLDING: offline fixtures that guard the tenders source while it is built.
# Retirement condition: the five live-provable tests were retired once the live run was accepted; the three kept below retire when the tenders source is removed or the repo's test catalogue covers these behaviours.
# Keep (behaviour a live run cannot reveal):
#   test_later_page_failure_is_a_partial_skip: a live run cannot force page 2 to fail.
#   test_dry_run_skips_tenders_without_network: a live run cannot prove that no call is made.
#   test_shipped_config_loads_and_unknown_keys_fail: a live run with a valid config never shows bad keys rejected.
# Deleted (a live run shows them): test_filters_keep_active_future_matching, test_filters_drop,
#   test_keyword_is_whole_word_in_title, test_paging_follows_links_next_and_stops_at_max_pages,
#   test_refusing_endpoint_is_a_skip.
from datetime import datetime, timezone

import pytest

from contract_search.config import ConfigError, Profile
from contract_search.run import run_search
from contract_search import config as cfg_mod
from contract_search.sources import gather_sources
from contract_search.tender_source import (DEFAULT_TENDER_CFG, Endpoint, OcdsTenderSource, TenderConfig, TenderFilters,
                                           apply_filters, load_tender_config)
from ai_job_seeker.ingest import load_search_config

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)
PROFILE = Profile(name="T", queries=("data",), title_weights={"data": 1}, locations=("london",),
                  remote="hybrid_or_remote_ok", skills=("python",))
FILTERS = TenderFilters(("active",), 1, ("72", "73"), ("data", "AI"), ("Data Centre", "Data Centres", "Maintenance"))
EP = Endpoint("ep", "http://x/ocds", "links_next", "since", {"limit": 2}, "http://x/Notice/{id}")


def release(title="Data platform build", status="active", end="2027-01-01T12:00:00Z", cpv="72000000", rid="r1", ocid="o1"):
    return {"ocid": ocid, "id": rid, "date": "2026-12-01T00:00:00Z", "buyer": {"name": "Council"},
            "tender": {"title": title, "status": status, "tenderPeriod": {"endDate": end},
                       "classification": {"scheme": "CPV", "id": cpv}, "value": {"amount": 1500, "currency": "GBP"}}}


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, pages):
        self.pages, self.headers, self.calls = pages, {}, []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return self.pages.get(url, Resp(404))


def cfg(max_pages=5, endpoints=(EP,)):
    return TenderConfig("ua", 5, 0, max_pages, 10, FILTERS, tuple(endpoints))


def test_later_page_failure_is_a_partial_skip():
    pages = {"http://x/ocds": Resp(200, {"releases": [release()], "links": {"next": "http://x/p2"}})}  # p2 -> 404
    src = OcdsTenderSource(cfg(), 14, sleep=lambda s: None, now=lambda: NOW, session=FakeSession(pages))
    tenders, skips, _ = gather_sources([src], PROFILE)
    assert len(tenders) == 1 and skips == [("tenders:ep", "partial: HTTP 404 on page 2")]


def test_dry_run_skips_tenders_without_network():
    src = OcdsTenderSource(cfg(), 14, session=FakeSession({}))
    result = run_search(load_search_config(cfg_mod.DEFAULT_SEARCH_CFG), PROFILE, cfg_mod.load_scoring(),
                        dry_run=True, tender_sources=[src])
    assert ("tenders", "dry-run (no API calls)") in result.skips and result.tenders == [] and src.session.calls == []


def test_shipped_config_loads_and_unknown_keys_fail(tmp_path):
    assert {e.name for e in load_tender_config(DEFAULT_TENDER_CFG).endpoints} == {"contracts_finder", "find_a_tender"}
    bad = tmp_path / "t.yaml"
    bad.write_text(DEFAULT_TENDER_CFG.read_text().replace("paging: links_next", "paging: offset", 1))
    with pytest.raises(ConfigError):
        load_tender_config(bad)
    bad.write_text(DEFAULT_TENDER_CFG.read_text() + "extra: 1\n")
    with pytest.raises(ConfigError):
        load_tender_config(bad)


def test_title_keyword_is_mandatory_and_exclusions_win_and_the_funnel_counts_them():
    pages = {"http://x/ocds": Resp(200, {"releases": [
        release("Managed Maintenance Service for Data Centres", ocid="o1"),
        release("AI assurance platform", ocid="o2"),
        release("Research services", cpv="73000000", ocid="o3"),          # CPV alone no longer qualifies
        release("Data platform", end="2026-01-01T00:00:00Z", ocid="o4"),   # already closed
    ]})}
    src = OcdsTenderSource(cfg(), 14, sleep=lambda s: None, now=lambda: NOW, session=FakeSession(pages))
    tenders, skips, counts = gather_sources([src], PROFILE)
    assert [t.title for t in tenders] == ["AI assurance platform"] and "keyword AI" in tenders[0].matched
    assert counts == {"tenders:ep": {"pages": 1, "seen": 4, "dropped_date": 1, "dropped_filter": 1, "dropped_exclude": 1, "kept": 1}}
