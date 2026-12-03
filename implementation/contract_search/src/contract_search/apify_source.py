"""Fetch listings from configured Apify actors and map them to JobListing.

Opt-in and failure-tolerant: a missing token, an Apify refusal (credit used up, permissions) or a bad
response becomes a recorded skip for that actor, never an aborted run.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import yaml

from ai_job_seeker.ingest.schema import JobListing

from contract_search.config import CONFIG_DIR, ConfigError, Profile
from contract_search.sources import Counts, SourceTag

DEFAULT_APIFY_CFG = CONFIG_DIR / "apify.yaml"
TOKEN_ENV = "APIFY_API_TOKEN"
_TOP_KEYS = {"base_url", "request_timeout_s", "poll_interval_s", "max_wait_s", "max_queries", "actors"}
_ACTOR_KEYS = {"actor", "query_field", "query_suffix", "location_field", "input", "fields"}
_ACTOR_OPTIONAL = {"enabled", "query_as", "location_as", "skip_reason"}
_QUERY_AS = {"list", "scalar"}
_LOCATION_AS = {"string", "list"}
_FIELD_KEYS = {"id", "title", "company", "location", "description", "url", "posted_at", "contract_type", "rate", "ir35"}


@dataclass(frozen=True)
class ApifyActor:
    name: str
    actor: str
    query_field: str
    query_suffix: str
    location_field: str
    input: dict[str, Any]
    fields: dict[str, str]
    enabled: bool = True
    query_as: str = "list"
    location_as: str = "string"
    skip_reason: str = ""


@dataclass(frozen=True)
class ApifyConfig:
    base_url: str
    request_timeout_s: int
    poll_interval_s: int
    max_wait_s: int
    max_queries: int
    actors: tuple[ApifyActor, ...]


def load_apify_config(path: str | Path = DEFAULT_APIFY_CFG) -> ApifyConfig:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    if not isinstance(raw, dict) or set(raw) != _TOP_KEYS:
        raise ConfigError(f"{path}: top-level keys must be exactly {sorted(_TOP_KEYS)}")
    actors = []
    for name, block in (raw["actors"] or {}).items():
        if not isinstance(block, dict) or not _ACTOR_KEYS <= set(block) <= _ACTOR_KEYS | _ACTOR_OPTIONAL:
            raise ConfigError(f"{path} actors.{name}: keys must be {sorted(_ACTOR_KEYS)} plus optional {sorted(_ACTOR_OPTIONAL)}")
        enabled, query_as = block.get("enabled", True), block.get("query_as", "list")
        location_as, skip_reason = block.get("location_as", "string"), str(block.get("skip_reason") or "")
        if not isinstance(enabled, bool) or query_as not in _QUERY_AS or location_as not in _LOCATION_AS:
            raise ConfigError(f"{path} actors.{name}: enabled is a boolean, query_as one of {sorted(_QUERY_AS)}, "
                              f"location_as one of {sorted(_LOCATION_AS)}")
        if not enabled and not skip_reason:
            raise ConfigError(f"{path} actors.{name}: enabled: false needs a skip_reason")
        fields = block["fields"]
        if not isinstance(fields, dict) or set(fields) != _FIELD_KEYS:
            raise ConfigError(f"{path} actors.{name}.fields: keys must be exactly {sorted(_FIELD_KEYS)}")
        actors.append(ApifyActor(name, block["actor"], block["query_field"], block["query_suffix"],
                                 block["location_field"], dict(block["input"]), dict(fields),
                                 enabled, query_as, location_as, skip_reason))
    return ApifyConfig(str(raw["base_url"]).rstrip("/"), int(raw["request_timeout_s"]), int(raw["poll_interval_s"]),
                       int(raw["max_wait_s"]), int(raw["max_queries"]), tuple(actors))


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _get_path(item: dict[str, Any], key: str) -> Any:
    """Read an output field: the whole key first, else a dotted path (location.raw); a miss gives None."""
    if key in item:
        return item[key]
    cur: Any = item
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def to_listing(actor: ApifyActor, item: dict[str, Any]) -> JobListing:
    f = actor.fields
    get = lambda key: _get_path(item, f[key])  # noqa: E731
    rate = str(get("rate") or "").strip()
    desc = str(get("description") or "").strip()
    contract = str(get("contract_type") or "").strip().lower() or None
    return JobListing(
        source=SourceTag(actor.name),
        source_id=str(get("id") or get("url") or ""),
        title=str(get("title") or "").strip(),
        company=str(get("company") or "").strip(),
        location=str(get("location") or "").strip(),
        description=(f"Rate: {rate}\n{desc}" if rate else desc),
        url=str(get("url") or "").strip(),
        posted_at=_parse_dt(get("posted_at")),
        contract_type=contract,
        raw={"ir35": str(get("ir35") or "").strip().lower() or None},
    )


_TERMINAL = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}


def _api_error(resp: requests.Response) -> str:
    try:
        err = resp.json().get("error", {})  # a non-dict body raises AttributeError, caught by gather_apify
        return f"HTTP {resp.status_code} {err.get('type', '')}: {str(err.get('message', ''))[:160]}".strip()
    except ValueError:
        return f"HTTP {resp.status_code}"


def _run_bodies(cfg: ApifyConfig, actor: ApifyActor, profile: Profile) -> list[tuple[str, dict[str, Any]]]:
    """(label, request body) per run: one run with every query for a list actor, one run per query for a scalar actor."""
    queries = [q + actor.query_suffix for q in profile.queries[: cfg.max_queries]]
    base = dict(actor.input)
    if profile.locations:
        loc = profile.locations[0].title()
        base[actor.location_field] = [loc] if actor.location_as == "list" else loc
    if actor.query_as == "list":
        return [(", ".join(queries), {**base, actor.query_field: queries})]
    return [(q, {**base, actor.query_field: q}) for q in queries]


def fetch_actor(cfg: ApifyConfig, actor: ApifyActor, body: dict[str, Any], token: str) -> list[JobListing]:
    """Start a run, poll until it ends, then read its dataset. A run that outlives max_wait_s is aborted."""
    headers = {"Authorization": f"Bearer {token}"}
    resp = requests.post(f"{cfg.base_url}/acts/{actor.actor}/runs", json=body, headers=headers,
                         timeout=cfg.request_timeout_s)
    if resp.status_code not in (200, 201):
        raise RuntimeError(_api_error(resp))
    run = resp.json()["data"]
    run_id, dataset_id = run["id"], run["defaultDatasetId"]
    deadline = time.monotonic() + cfg.max_wait_s
    status = run.get("status")
    while status not in _TERMINAL:
        if time.monotonic() > deadline:
            try:
                requests.post(f"{cfg.base_url}/actor-runs/{run_id}/abort", headers=headers, timeout=cfg.request_timeout_s)
            except requests.RequestException:
                raise RuntimeError(f"run exceeded {cfg.max_wait_s}s; abort request failed, check the Apify console") from None
            raise RuntimeError(f"run exceeded {cfg.max_wait_s}s and was aborted")
        time.sleep(cfg.poll_interval_s)
        st = requests.get(f"{cfg.base_url}/actor-runs/{run_id}", headers=headers, timeout=cfg.request_timeout_s)
        if st.status_code != 200:
            raise RuntimeError(_api_error(st))
        status = st.json()["data"]["status"]
    if status != "SUCCEEDED":
        raise RuntimeError(f"run ended {status}")
    items = requests.get(f"{cfg.base_url}/datasets/{dataset_id}/items", params={"clean": "true", "format": "json"},
                         headers=headers, timeout=cfg.request_timeout_s)
    if items.status_code != 200:
        raise RuntimeError(_api_error(items))
    data = items.json()
    if not isinstance(data, list):
        raise RuntimeError("unexpected response shape")
    return [to_listing(actor, it) for it in data if isinstance(it, dict)]


def gather_apify(cfg: ApifyConfig, profile: Profile) -> tuple[list[JobListing], list[tuple[str, str]], Counts]:
    token = os.environ.get(TOKEN_ENV, "").strip()
    skips: list[tuple[str, str]] = [(a.name, a.skip_reason) for a in cfg.actors if not a.enabled]
    active = [a for a in cfg.actors if a.enabled]
    if not token:
        return [], skips + [(a.name, f"{TOKEN_ENV} not set") for a in active], {}
    listings: list[JobListing] = []
    counts: Counts = {}
    for actor in active:
        seen: set[str] = set()
        c = counts[actor.name] = {"runs": 0, "fetched": 0, "dropped_duplicate": 0, "kept": 0}
        for label, body in _run_bodies(cfg, actor, profile):
            c["runs"] += 1
            try:
                found = fetch_actor(cfg, actor, body, token)
            except (requests.RequestException, RuntimeError) as e:
                skips.append((actor.name, f"{label}: {str(e)[:200]}" if actor.query_as == "scalar" else str(e)[:200]))
                continue
            except (KeyError, TypeError, AttributeError) as e:
                skips.append((actor.name, f"unexpected response shape ({type(e).__name__})"))
                continue
            c["fetched"] += len(found)
            for lst in found:  # a scalar actor's queries overlap; keep one row per source_id
                if lst.source_id and lst.source_id in seen:
                    c["dropped_duplicate"] += 1
                    continue
                seen.add(lst.source_id)
                listings.append(lst)
                c["kept"] += 1
    return listings, skips, counts


class ApifySource:
    """JobSource adapter over `gather_apify`."""

    name = "apify"

    def __init__(self, config: ApifyConfig) -> None:
        self.config = config

    def gather(self, profile: Profile) -> tuple[list[JobListing], list[tuple[str, str]], Counts]:
        return gather_apify(self.config, profile)
