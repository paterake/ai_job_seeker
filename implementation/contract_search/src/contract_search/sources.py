"""The job-source contract and its facade.

In:      a `Profile` (queries, locations) per source.
Out:     `(listings, [(name, reason)])`: JobListings plus recorded skips.
Policy:  a source never aborts the run. A disabled, refused or failing source becomes a skip, and
         `gather_sources` turns an exception from any source into a skip as well.
Binding: one adapter per source, selected by a CLI flag and that source's YAML config. `run.py` knows
         only this contract, never a concrete adapter.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from ai_job_seeker.ingest.schema import JobListing

from contract_search.config import Profile


class SourceTag(str):
    """Source label that quacks like ListingSource (`.value`) without editing the shared enum."""

    @property
    def value(self) -> str:
        return str(self)


class JobSource(Protocol):
    name: str

    def gather(self, profile: Profile) -> tuple[list[JobListing], list[tuple[str, str]]]: ...


def gather_sources(sources: Sequence[JobSource], profile: Profile) -> tuple[list[JobListing], list[tuple[str, str]]]:
    listings: list[JobListing] = []
    skips: list[tuple[str, str]] = []
    for source in sources:
        try:
            found, found_skips = source.gather(profile)
        except Exception as e:  # noqa: BLE001 - the policy is that no source aborts the run
            skips.append((source.name, f"{type(e).__name__}: {str(e)[:160]}"))
            continue
        listings.extend(found)
        skips.extend(found_skips)
    return listings, skips
