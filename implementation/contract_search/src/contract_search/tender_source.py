"""UK public-sector tenders (OCDS release packages) as a Source of `Tender` items.

Endpoints (Contracts Finder, Find a Tender) are public JSON APIs that return OCDS release packages; both give
`links.next` for the next page (checked live 2026-12-03). Which endpoints, their query parameters, paging mode, and
every filter live in `config/tenders.yaml`; no code path names an endpoint.

Library check (2026-12-03): `ocdskit` (Open Contracting Partnership, PyPI) packages, merges and upgrades OCDS data
and is a command-line toolkit; it neither fetches from these APIs nor filters releases, and the six fields read here
(title, buyer, value, end date, CPV, notice URL) are plain JSON keys of the OCDS schema. Rejected: it would add a
dependency without replacing any code. No maintained OCDS client library for these two endpoints was found; the
fetch is `requests`, the same dependency the agency source uses.

Tender text is untrusted data: it is parsed into fields and never followed or executed. Any failure is a recorded skip.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import requests
import yaml

from contract_search.config import CONFIG_DIR, ConfigError, Profile
from contract_search.sources import Counts

DEFAULT_TENDER_CFG = CONFIG_DIR / "tenders.yaml"
_TOP_KEYS = {"user_agent", "request_timeout_s", "request_delay_s", "max_pages", "max_results", "filters", "endpoints"}
_FILTER_KEYS = {"stages", "min_tender_end_days", "cpv_prefixes", "keywords", "title_exclude"}
_ENDPOINT_KEYS = {"url", "paging", "since_param", "params"}
_ENDPOINT_OPTIONAL = {"enabled", "skip_reason", "notice_url"}
_PAGING_MODES = {"links_next"}


@dataclass(frozen=True)
class Endpoint:
    name: str
    url: str
    paging: str
    since_param: str
    params: dict[str, Any]
    notice_url: str = ""
    enabled: bool = True
    skip_reason: str = ""


@dataclass(frozen=True)
class TenderFilters:
    stages: tuple[str, ...]
    min_tender_end_days: int
    cpv_prefixes: tuple[str, ...]
    keywords: tuple[str, ...]
    title_exclude: tuple[str, ...]


@dataclass(frozen=True)
class TenderConfig:
    user_agent: str
    request_timeout_s: int
    request_delay_s: float
    max_pages: int
    max_results: int
    filters: TenderFilters
    endpoints: tuple[Endpoint, ...]


@dataclass(frozen=True)
class Tender:
    source: str
    title: str
    buyer: str
    value: str
    end_date: datetime
    url: str
    matched: str
    ocid: str = ""
    published: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "title": self.title, "buyer": self.buyer, "value": self.value,
                "end_date": self.end_date.isoformat(), "url": self.url, "matched": self.matched,
                "ocid": self.ocid, "published": self.published.isoformat() if self.published else None}


def _str_list(path: Path, key: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{path} filters.{key}: must be a list of non-empty strings")
    return tuple(value)


def load_tender_config(path: str | Path = DEFAULT_TENDER_CFG) -> TenderConfig:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    if not isinstance(raw, dict) or set(raw) != _TOP_KEYS:
        raise ConfigError(f"{path}: top-level keys must be exactly {sorted(_TOP_KEYS)}")
    f = raw["filters"]
    if not isinstance(f, dict) or set(f) != _FILTER_KEYS:
        raise ConfigError(f"{path}: filters keys must be exactly {sorted(_FILTER_KEYS)}")
    filters = TenderFilters(_str_list(path, "stages", f["stages"]), int(f["min_tender_end_days"]),
                            _str_list(path, "cpv_prefixes", f["cpv_prefixes"]), _str_list(path, "keywords", f["keywords"]),
                            _str_list(path, "title_exclude", f["title_exclude"]))
    endpoints = []
    for name, block in (raw["endpoints"] or {}).items():
        if not isinstance(block, dict) or not _ENDPOINT_KEYS <= set(block) <= _ENDPOINT_KEYS | _ENDPOINT_OPTIONAL:
            raise ConfigError(f"{path} endpoints.{name}: keys must be {sorted(_ENDPOINT_KEYS)} plus optional {sorted(_ENDPOINT_OPTIONAL)}")
        if block["paging"] not in _PAGING_MODES:
            raise ConfigError(f"{path} endpoints.{name}: paging must be one of {sorted(_PAGING_MODES)}")
        if not isinstance(block["params"], dict):
            raise ConfigError(f"{path} endpoints.{name}: params is a mapping")
        enabled, skip_reason = block.get("enabled", True), str(block.get("skip_reason") or "")
        if not isinstance(enabled, bool):
            raise ConfigError(f"{path} endpoints.{name}: enabled is a boolean")
        if not enabled and not skip_reason:
            raise ConfigError(f"{path} endpoints.{name}: enabled: false needs a skip_reason")
        endpoints.append(Endpoint(name, str(block["url"]), block["paging"], str(block["since_param"]), dict(block["params"]),
                                  str(block.get("notice_url") or ""), enabled, skip_reason))
    return TenderConfig(str(raw["user_agent"]), int(raw["request_timeout_s"]), float(raw["request_delay_s"]),
                        int(raw["max_pages"]), int(raw["max_results"]), filters, tuple(endpoints))


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _cpv_codes(tender: dict[str, Any]) -> list[str]:
    nodes: list[Any] = [tender.get("classification"), *(tender.get("additionalClassifications") or [])]
    for item in tender.get("items") or []:
        nodes.append(item.get("classification"))
        nodes.extend(item.get("additionalClassifications") or [])
    return [str(n["id"]) for n in nodes if isinstance(n, dict) and n.get("scheme") == "CPV" and n.get("id")]


def _value(tender: dict[str, Any]) -> str:
    v = tender.get("value")
    if isinstance(v, dict) and v.get("amount") is not None:
        amount = v["amount"]
        amount = f"{amount:,.0f}" if isinstance(amount, (int, float)) else amount
        return f"{v.get('currency', '')} {amount}".strip()
    return ""


def _notice_url(release: dict[str, Any], endpoint: Endpoint) -> str:
    for doc in (release.get("tender") or {}).get("documents") or []:
        if doc.get("documentType") == "tenderNotice" and doc.get("url"):
            return str(doc["url"])
    return endpoint.notice_url.format(id=release.get("id", "")) if endpoint.notice_url else ""


def parse_release(release: dict[str, Any], endpoint: Endpoint) -> tuple[Tender, str, list[str]] | None:
    """One OCDS release to (Tender with empty `matched`, title text for keywords, CPV codes); None if it has no usable end date."""
    tender = release.get("tender") or {}
    end = _parse_dt((tender.get("tenderPeriod") or {}).get("endDate"))
    if end is None or not tender.get("title"):
        return None
    t = Tender(
        source=endpoint.name,
        title=_clean(tender["title"]),
        buyer=_clean((release.get("buyer") or {}).get("name")),
        value=_value(tender),
        end_date=end,
        url=_notice_url(release, endpoint),
        matched="",
        ocid=str(release.get("ocid") or ""),
        published=_parse_dt(tender.get("datePublished") or release.get("date")),
    )
    return t, str(tender["title"]), _cpv_codes(tender)


def _has_word(text: str, word: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.I) is not None


def apply_filters(release: dict[str, Any], endpoint: Endpoint, filters: TenderFilters, now: datetime) -> Tender | str:
    """The Tender if the release is in a kept stage, closes far enough ahead, has a title keyword and no excluded
    title word; else the funnel stage that dropped it (dropped_filter, dropped_date or dropped_exclude).
    A CPV prefix is only a supporting reason: the title keyword is mandatory."""
    if str((release.get("tender") or {}).get("status")) not in filters.stages:
        return "dropped_filter"
    parsed = parse_release(release, endpoint)
    if parsed is None:
        return "dropped_date"  # no usable end date or title
    t, text, cpvs = parsed
    if t.end_date < now + timedelta(days=filters.min_tender_end_days):
        return "dropped_date"
    words = [f"keyword {k}" for k in filters.keywords if _has_word(text, k)][:3]
    if not words:
        return "dropped_filter"
    if any(_has_word(text, x) for x in filters.title_exclude):
        return "dropped_exclude"
    why = [f"cpv {c}" for c in cpvs if c.startswith(filters.cpv_prefixes)][:2] + words
    return Tender(**{**t.__dict__, "matched": ", ".join(why)})


class OcdsTenderSource:
    """Source adapter: reads the enabled OCDS endpoints. `max_age_days` is the shared ingest age cut-off."""

    name = "tenders"

    def __init__(self, config: TenderConfig, max_age_days: int, *, session: requests.Session | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.config, self.max_age_days, self._sleep, self._now = config, max_age_days, sleep, now
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = config.user_agent

    def gather(self, profile: Profile) -> tuple[list[Tender], list[tuple[str, str]], Counts]:
        found: dict[tuple[str, str], Tender] = {}
        skips: list[tuple[str, str]] = []
        counts: Counts = {}
        for ep in self.config.endpoints:
            label = f"tenders:{ep.name}"
            if not ep.enabled:
                skips.append((label, ep.skip_reason))
                continue
            counts[label] = ep_counts = {}
            try:
                read, note = self._read_endpoint(ep, ep_counts)
                if note:
                    skips.append((label, note))
                for t in read:
                    key = (t.source, t.ocid or t.url or t.title)
                    found[key] = t
            except Exception as e:  # noqa: BLE001 - an endpoint failure is a skip, never an aborted run
                skips.append((label, f"{type(e).__name__}: {str(e)[:160]}"))
        tenders = sorted(found.values(), key=lambda t: (t.end_date, t.title.lower()))[: self.config.max_results]
        return tenders, skips, counts

    def _read_endpoint(self, ep: Endpoint, counts: dict[str, int]) -> tuple[list[Tender], str]:
        """Returns the tenders read and a note (empty unless a later page failed and the result is partial)."""
        cfg, now = self.config, self._now()
        since = (now - timedelta(days=self.max_age_days)).strftime("%Y-%m-%dT%H:%M:%S")
        url: str | None = ep.url
        params: dict[str, Any] | None = {**ep.params, ep.since_param: since}
        out: list[Tender] = []
        counts.update(pages=0, seen=0, dropped_date=0, dropped_filter=0, dropped_exclude=0, kept=0)
        for page in range(cfg.max_pages):
            if page:
                self._sleep(cfg.request_delay_s)
            resp = self.session.get(url, params=params, timeout=cfg.request_timeout_s)
            if resp.status_code != 200:
                if page == 0:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                return out, f"partial: HTTP {resp.status_code} on page {page + 1}"  # keep what was read, say so
            body = resp.json()
            counts["pages"] += 1
            for release in body.get("releases") or []:
                counts["seen"] += 1
                t = apply_filters(release, ep, cfg.filters, now)
                if isinstance(t, str):
                    counts[t] += 1
                else:
                    out.append(t)
                    counts["kept"] += 1
            url, params = (body.get("links") or {}).get("next"), None  # the next link carries its own query
            if not url:
                break
        return out, ""
