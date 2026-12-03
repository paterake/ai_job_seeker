"""Thin entry point: `contract-search run`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ai_job_seeker.ingest import load_search_config

from contract_search import config as cfg_mod
from contract_search.apify_source import DEFAULT_APIFY_CFG, ApifySource, load_apify_config
from contract_search.agency_source import DEFAULT_AGENCY_CFG, AgencySource, load_agency_config
from contract_search.run import run_search, write_outputs
from contract_search.sources import JobSource
from contract_search.tender_source import DEFAULT_TENDER_CFG, OcdsTenderSource, load_tender_config


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="contract-search", description="Contract-role search and shortlist.")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="Ingest live listings, score them, write the shortlist")
    r.add_argument("--profile", default=None, help="Candidate profile YAML (default: the only YAML in config/profile/)")
    r.add_argument("--search-config", default=str(cfg_mod.DEFAULT_SEARCH_CFG))
    r.add_argument("--scoring-config", default=str(cfg_mod.DEFAULT_SCORING_CFG))
    r.add_argument("--output-dir", default=str(cfg_mod.DEFAULT_OUTPUT_DIR))
    r.add_argument("--apify-config", default=str(DEFAULT_APIFY_CFG))
    r.add_argument("--apify", action="store_true", help="Also query the Apify actors in apify.yaml (uses Apify credit)")
    r.add_argument("--agencies-config", default=str(DEFAULT_AGENCY_CFG))
    r.add_argument("--agencies", action="store_true",
                   help="Also read the recruitment-agency sites in agencies.yaml (robots.txt, sitemap, JobPosting JSON-LD)")
    r.add_argument("--tenders-config", default=str(DEFAULT_TENDER_CFG))
    r.add_argument("--tenders", action="store_true",
                   help="Also read UK public-sector tenders (Contracts Finder, Find a Tender OCDS) into a separate Tenders section")
    r.add_argument("--top", type=int, default=25)
    r.add_argument("--dry-run", action="store_true", help="Synthetic listings, no API calls or keys")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        profile = cfg_mod.load_profile(args.profile or cfg_mod.default_profile_path())
        policy = cfg_mod.load_scoring(args.scoring_config)
        ingest_cfg = load_search_config(args.search_config)
        sources: list[JobSource] = []
        if args.apify:
            sources.append(ApifySource(load_apify_config(args.apify_config)))
        if args.agencies:
            sources.append(AgencySource(load_agency_config(args.agencies_config), max_age_days=ingest_cfg.max_age_days))
        tender_sources = [OcdsTenderSource(load_tender_config(args.tenders_config), max_age_days=ingest_cfg.max_age_days)] if args.tenders else []
        result = run_search(ingest_cfg, profile, policy, dry_run=args.dry_run, top=args.top, sources=sources,
                            tender_sources=tender_sources)
    except (cfg_mod.ConfigError, ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    md, js = write_outputs(result, profile, Path(args.output_dir))
    print(f"Fetched {result.fetched}; kept {len(result.shortlist)}; dropped {result.drops or 'none'}")
    for src, stages in result.funnel.items():
        print(f"FUNNEL {src}: " + ", ".join(f"{k}={v}" for k, v in stages.items()))
    for name, reason in result.skips:
        print(f"SKIP {name}: {reason}")
    print(f"Wrote {md}\nWrote {js}")
    if result.tenders:
        print(f"Tenders: {len(result.tenders)} in the Tenders section and latest_tenders.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
