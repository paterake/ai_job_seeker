"""Recruitment-agency sites as a JobSource: robots.txt, sitemap, then schema.org JobPosting JSON-LD.

Politeness and bounds: every request goes through one session with the configured user agent and timeout,
is checked against the site's robots.txt, and is spaced by max(robots Crawl-delay, default_crawl_delay_s).
Per site: at most max_pages_per_site job pages and max_child_sitemaps_per_site child sitemaps.
Page text is untrusted data: it is parsed, never executed or followed. Any failure is a recorded skip.
"""

from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import extruct
import requests
import yaml
from ai_job_seeker.ingest.schema import JobListing
from usp.objects.sitemap import AbstractIndexSitemap
from usp.tree import sitemap_from_str

from contract_search.config import CONFIG_DIR, ConfigError, Profile
from contract_search.sources import Counts, SourceTag

DEFAULT_AGENCY_CFG = CONFIG_DIR / "agencies.yaml"
_TOP_KEYS = {"user_agent", "request_timeout_s", "default_crawl_delay_s", "max_pages_per_site",
             "max_child_sitemaps_per_site", "sites"}
_SITE_KEYS = {"sitemap", "job_url_pattern"}
_SITE_OPTIONAL = {"enabled", "skip_reason", "title_slug_exclude", "slug_filter"}


@dataclass(frozen=True)
class AgencySite:
    name: str
    sitemap: str
    job_url_pattern: str
    enabled: bool = True
    skip_reason: str = ""
    title_slug_exclude: tuple[str, ...] = ()  # slug terms (hyphenated, lower case) that drop a URL
    slug_filter: bool = True                  # False: the site's slugs lack the title, so no include filter


@dataclass(frozen=True)
class AgencyConfig:
    user_agent: str
    request_timeout_s: int
    default_crawl_delay_s: float
    max_pages_per_site: int
    max_child_sitemaps_per_site: int
    sites: tuple[AgencySite, ...]


def load_agency_config(path: str | Path = DEFAULT_AGENCY_CFG) -> AgencyConfig:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    if not isinstance(raw, dict) or set(raw) != _TOP_KEYS:
        raise ConfigError(f"{path}: top-level keys must be exactly {sorted(_TOP_KEYS)}")
    sites = []
    for name, block in (raw["sites"] or {}).items():
        if not isinstance(block, dict) or not _SITE_KEYS <= set(block) <= _SITE_KEYS | _SITE_OPTIONAL:
            raise ConfigError(f"{path} sites.{name}: keys must be {sorted(_SITE_KEYS)} plus optional {sorted(_SITE_OPTIONAL)}")
        enabled, skip_reason = block.get("enabled", True), str(block.get("skip_reason") or "")
        if not isinstance(enabled, bool):
            raise ConfigError(f"{path} sites.{name}: enabled is a boolean")
        if not enabled and not skip_reason:
            raise ConfigError(f"{path} sites.{name}: enabled: false needs a skip_reason")
        exclude, slug_filter = block.get("title_slug_exclude", []), block.get("slug_filter", True)
        if not isinstance(exclude, list) or not all(isinstance(x, str) and x for x in exclude):
            raise ConfigError(f"{path} sites.{name}: title_slug_exclude is a list of non-empty strings")
        if not isinstance(slug_filter, bool):
            raise ConfigError(f"{path} sites.{name}: slug_filter is a boolean")
        try:
            re.compile(block["job_url_pattern"])
        except re.error as e:
            raise ConfigError(f"{path} sites.{name}: job_url_pattern is not a regex: {e}") from e
        sites.append(AgencySite(name, str(block["sitemap"]), str(block["job_url_pattern"]), enabled, skip_reason,
                                 tuple(_slugify(x) for x in exclude), slug_filter))
    return AgencyConfig(str(raw["user_agent"]), int(raw["request_timeout_s"]), float(raw["default_crawl_delay_s"]),
                        int(raw["max_pages_per_site"]), int(raw["max_child_sitemaps_per_site"]), tuple(sites))


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class _SiteSkip(Exception):
    """A whole-site failure that becomes one recorded skip."""


class _Client:
    """One session, robots-checked and rate-limited per host."""

    def __init__(self, cfg: AgencyConfig, session: requests.Session, sleep: Callable[[float], None],
                 clock: Callable[[], float]) -> None:
        self.cfg, self.session, self._sleep, self._clock = cfg, session, sleep, clock
        self.session.headers["User-Agent"] = cfg.user_agent
        self._robots: dict[str, RobotFileParser] = {}
        self._last: dict[str, float] = {}

    @staticmethod
    def _host(url: str) -> str:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}"

    def delay_for(self, host: str) -> float:
        rp = self._robots.get(host)
        robots_delay = float(rp.crawl_delay(self.cfg.user_agent) or 0) if rp else 0.0
        return max(robots_delay, self.cfg.default_crawl_delay_s)

    def _throttled_get(self, url: str) -> requests.Response:
        host = self._host(url)
        last = self._last.get(host)
        if last is not None:
            wait = self.delay_for(host) - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)
        try:
            return self.session.get(url, timeout=self.cfg.request_timeout_s)
        finally:
            self._last[host] = self._clock()

    def _load_robots(self, host: str) -> RobotFileParser:
        if host not in self._robots:
            rp = RobotFileParser()
            resp = self._throttled_get(f"{host}/robots.txt")
            if resp.status_code in (401, 403):
                rp.disallow_all = True
            elif 400 <= resp.status_code < 500:
                rp.allow_all = True
            elif resp.status_code == 200:
                rp.parse(resp.text.splitlines())
            else:
                raise _SiteSkip(f"robots.txt HTTP {resp.status_code}")
            self._robots[host] = rp
        return self._robots[host]

    def get(self, url: str) -> requests.Response:
        """Fetch if robots allows; raises _SiteSkip on a robots refusal or unreadable robots.txt."""
        rp = self._load_robots(self._host(url))
        if not rp.can_fetch(self.cfg.user_agent, url):
            raise _SiteSkip(f"robots.txt disallows {urlsplit(url).path or '/'}")
        return self._throttled_get(url)


def _decode(resp: requests.Response) -> str:
    """Pages without a charset header come back as latin-1 from requests; the sites serve UTF-8."""
    raw = getattr(resp, "content", None)
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else resp.text


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, list) and value else value


def _text(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("name") or ""
    return html.unescape(str(value or "")).strip()


def _job_postings(data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for n in node:
                walk(n)
        elif isinstance(node, dict):
            types = node.get("@type")
            if "JobPosting" in (types if isinstance(types, list) else [types]):
                found.append(node)
            for child in node.values():  # @graph, mainEntity and other nesting
                if isinstance(child, (dict, list)):
                    walk(child)

    walk(data)
    return found


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _location(posting: dict[str, Any]) -> str:
    parts: list[str] = []
    for loc in posting.get("jobLocation") if isinstance(posting.get("jobLocation"), list) else [posting.get("jobLocation")]:
        addr = loc.get("address") if isinstance(loc, dict) else None
        if isinstance(addr, dict):
            parts.extend(_text(addr.get(k)) for k in ("addressLocality", "addressRegion", "addressCountry"))
        elif addr:
            parts.append(_text(addr))
    if str(posting.get("jobLocationType", "")).upper() == "TELECOMMUTE":
        parts.append("Remote")
    return ", ".join(dict.fromkeys(p for p in parts if p))


def _salary(posting: dict[str, Any]) -> str:
    base = posting.get("baseSalary")
    if not isinstance(base, dict):
        return _text(base)
    val = base.get("value")
    if isinstance(val, dict):
        lo, hi, one = val.get("minValue"), val.get("maxValue"), val.get("value")
        amount = f"{lo}-{hi}" if lo is not None and hi is not None else str(one if one is not None else (lo if lo is not None else hi or ""))
        unit = _text(val.get("unitText"))
    else:
        amount, unit = str(val or ""), ""
    if re.search(r"\bper\b|/\s*(day|hr|hour|yr|year)", amount, re.I):
        unit = ""  # the figure already carries its own unit; the structured unitText can disagree
    return " ".join(p for p in (_text(base.get("currency")), amount, f"per {unit.lower()}" if unit else "") if p).strip()


def to_listing(site: str, url: str, posting: dict[str, Any]) -> JobListing:
    rate = _salary(posting)
    desc = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(posting.get("description") or "")))).strip()
    employment = posting.get("employmentType")
    contract = ", ".join(str(e).lower() for e in employment) if isinstance(employment, list) else str(employment or "").lower()
    page_url = _text(posting.get("url")) or url
    return JobListing(
        source=SourceTag(f"agency:{site}"),
        source_id=page_url,
        title=_text(posting.get("title")),
        company=_text(posting.get("hiringOrganization")),
        location=_location(posting),
        description=f"Rate: {rate}\n{desc}" if rate else desc,
        url=page_url,
        posted_at=_parse_dt(posting.get("datePosted")),
        contract_type=contract or None,
        raw={"ir35": None},
    )


class AgencySource:
    """JobSource adapter: reads the enabled agency sites. `max_age_days` is the shared ingest age cut-off."""

    name = "agency"

    def __init__(self, config: AgencyConfig, max_age_days: int, *, session: requests.Session | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.config, self.max_age_days, self._now = config, max_age_days, now
        self.client = _Client(config, session or requests.Session(), sleep, clock)

    def gather(self, profile: Profile) -> tuple[list[JobListing], list[tuple[str, str]], Counts]:
        listings: list[JobListing] = []
        skips: list[tuple[str, str]] = []
        counts: Counts = {}
        include = tuple(dict.fromkeys(_slugify(t) for t in profile.title_weights))
        for site in self.config.sites:
            label = f"agency:{site.name}"
            if not site.enabled:
                skips.append((label, site.skip_reason))
                continue
            counts[label] = site_counts = {}
            try:
                listings.extend(self._read_site(site, include, site_counts))
            except _SiteSkip as e:
                skips.append((label, str(e)[:200]))
            except Exception as e:  # noqa: BLE001 - a site failure is a skip, never an aborted run
                skips.append((label, f"{type(e).__name__}: {str(e)[:160]}"))
        return listings, skips, counts

    def _sitemap_pages(self, url: str) -> tuple[list[tuple[str, datetime | None]], list[str]]:
        resp = self.client.get(url)
        if resp.status_code != 200:
            raise _SiteSkip(f"sitemap HTTP {resp.status_code}")
        tree = sitemap_from_str(resp.text)
        children = [s.url for s in tree.sub_sitemaps] if isinstance(tree, AbstractIndexSitemap) else []
        pages = [(p.url, p.last_modified.replace(tzinfo=p.last_modified.tzinfo or timezone.utc) if p.last_modified else None)
                 for p in tree.all_pages()]
        return pages, children

    def _read_site(self, site: AgencySite, include: tuple[str, ...], counts: dict[str, int]) -> list[JobListing]:
        cfg = self.config
        pages, children = self._sitemap_pages(site.sitemap)
        if len(children) > cfg.max_child_sitemaps_per_site:
            raise _SiteSkip(f"sitemap index exceeds {cfg.max_child_sitemaps_per_site} children ({len(children)})")
        for child in children:
            try:
                pages.extend(self._sitemap_pages(child)[0])
            except (_SiteSkip, requests.RequestException):
                continue  # one bad child does not drop the site; no pages at all is reported below
        pattern = re.compile(site.job_url_pattern)
        jobs = [(u, d) for u, d in pages if pattern.search(u)]
        counts.update(urls=len(jobs), dropped_exclude=0, dropped_slug=0, fetched=0, kept=0)
        if not jobs:
            raise _SiteSkip("no sitemap URL matches job_url_pattern")
        # The slug filter runs before any page fetch, so max_pages_per_site is spent on candidate pages.
        slug = lambda u: f"-{_slugify(urlsplit(u).path)}-"  # noqa: E731  (hyphen-bounded: whole slug words only)
        candidates = [j for j in jobs if not any(f"-{x}-" in slug(j[0]) for x in site.title_slug_exclude)]
        counts["dropped_exclude"] = len(jobs) - len(candidates)
        if site.slug_filter:
            matched = [j for j in candidates if any(f"-{t}-" in slug(j[0]) for t in include)]
            counts["dropped_slug"] = len(candidates) - len(matched)
            candidates = matched
        if not candidates:
            raise _SiteSkip("no job URL matches slug filter")
        jobs = candidates
        cutoff = self._now() - timedelta(days=self.max_age_days)
        jobs = [(u, d) for u, d in jobs if d is None or d >= cutoff]
        dated = sorted((j for j in jobs if j[1] is not None), key=lambda j: j[1], reverse=True)
        chosen = (dated + [j for j in jobs if j[1] is None])[: cfg.max_pages_per_site]
        if not chosen:
            raise _SiteSkip(f"no job URL newer than {self.max_age_days} days")
        listings: list[JobListing] = []
        for url, _ in chosen:
            try:
                resp = self.client.get(url)
            except _SiteSkip as e:
                if "disallows" in str(e):
                    continue  # robots refusal of one page
                raise
            except requests.RequestException:
                continue
            counts["fetched"] += 1
            if resp.status_code != 200:
                continue
            try:
                data = extruct.extract(_decode(resp), base_url=url, syntaxes=["json-ld"], uniform=True).get("json-ld", [])
            except Exception:  # noqa: BLE001 - malformed markup on one page
                continue
            posting = next(iter(_job_postings(data)), None)
            if posting:
                listings.append(to_listing(site.name, url, posting))
                counts["kept"] += 1
        if not listings:
            raise _SiteSkip(f"no JobPosting JSON-LD read from {len(chosen)} pages fetched")
        return listings
