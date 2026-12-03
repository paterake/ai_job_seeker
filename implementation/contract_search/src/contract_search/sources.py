"""The source contract and its facade, generic over the item a source yields.

In:      a `Profile` (queries, locations) per source.
Out:     `(items, [(name, reason)], counts)`: JobListings (job sources) or Tenders (tender sources), recorded skips,
         and `counts`, the per-source funnel `{source label: {stage name: count}}`. Each adapter names its own stages
         (for example fetched, kept, dropped_exclude); `gather_sources` only merges them. A job source's label equals
         the `source` tag on its listings, so `run.py` can add the scoring outcomes under the same label.
         `run.py` gets tenders only through this contract, never from a concrete adapter.
Policy:  a source never aborts the run. A disabled, refused or failing source becomes a skip, and
         `gather_sources` turns an exception from any source into a skip as well.
Binding: one adapter per source, selected by a CLI flag and that source's YAML config. `run.py` knows
         only this contract, never a concrete adapter.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, TypeVar

from ai_job_seeker.ingest.schema import JobListing

from contract_search.config import Profile


class SourceTag(str):
    """Source label that quacks like ListingSource (`.value`) without editing the shared enum."""

    @property
    def value(self) -> str:
        return str(self)


T = TypeVar("T")
Skips = list[tuple[str, str]]
Counts = dict[str, dict[str, int]]


class Source(Protocol[T]):
    name: str

    def gather(self, profile: Profile) -> tuple[list[T], Skips, Counts]: ...


JobSource = Source[JobListing]


def gather_sources(sources: Sequence[Source[T]], profile: Profile) -> tuple[list[T], Skips, Counts]:
    items: list[T] = []
    skips: Skips = []
    counts: Counts = {}
    for source in sources:
        try:
            found, found_skips, found_counts = source.gather(profile)
        except Exception as e:  # noqa: BLE001 - the policy is that no source aborts the run
            skips.append((source.name, f"{type(e).__name__}: {str(e)[:160]}"))
            continue
        items.extend(found)
        skips.extend(found_skips)
        counts.update(found_counts)
    return items, skips, counts
