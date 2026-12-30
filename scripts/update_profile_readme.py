#!/usr/bin/env python3
"""Update a GitHub profile README.md with public repository stats (Option 1).

Strictly collects PUBLIC repositories only (`privacy: PUBLIC`) so no private
repository names or metrics are ever fetched, stored, or exposed in a public
profile repository.

Persists daily clone/view buckets to a public-only SQLite database so cumulative
tracked totals grow beyond GitHub's rolling 14-day traffic window, and renders
a weekly traffic trend chart (SVG) from the same database via weekly_chart.py.
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import fetch_github_stats as stats_mod
import weekly_chart

START_MARKER = "<!-- GITHUB-STATS:START -->"
END_MARKER = "<!-- GITHUB-STATS:END -->"
MARKER_PATTERN = re.compile(
    re.escape(START_MARKER) + r".*?" + re.escape(END_MARKER),
    flags=re.DOTALL,
)
TIMESTAMP_LINE_RE = re.compile(r"Last updated: \d{4}-\d{2}-\d{2} UTC")
EST_TOKENS_PER_LOC = 1500


def fmt_int(value: int) -> str:
    return f"{int(value):,}"


def fmt_tokens(loc_additions: int) -> str:
    tokens = int(loc_additions) * EST_TOKENS_PER_LOC
    if tokens >= 1_000_000_000:
        return f"~{tokens / 1_000_000_000:.1f}B"
    if tokens >= 1_000_000:
        return f"~{tokens / 1_000_000:.1f}M"
    if tokens >= 1_000:
        return f"~{tokens / 1_000:.1f}K"
    return f"~{tokens:,}"


def _format_rank_cell(curr_rank: int, prev_rank: int | None) -> str:
    if prev_rank is None:
        return f"{curr_rank} (NEW)"
    diff = prev_rank - curr_rank
    if diff > 0:
        return f"{curr_rank} (▲{diff})"
    if diff < 0:
        return f"{curr_rank} (▼{-diff})"
    return f"{curr_rank} (—)"


def _format_delta(current: int, previous: int | None) -> str:
    if previous is None:
        return ""
    diff = current - previous
    if diff > 0:
        return f" (+{fmt_int(diff)})"
    return ""


def render_stats_block(
    snapshot: dict[str, Any],
    *,
    top_n: int = 10,
    new_top: int = 10,
    exclude_repos: set[str] | None = None,
    chart_src: str | None = None,
    baseline: dict[str, Any] | None = None,
) -> str:
    totals = snapshot["totals"]
    repos = snapshot["repositories"]
    login = snapshot["account"]["login"]
    captured_date = snapshot["captured_at"][:10]
    tracking_since = totals.get("tracking_since") or captured_date

    excluded = {r.lower() for r in (exclude_repos or set())}
    excluded.add(f"{login}/{login}".lower())

    project_repos = [
        r
        for r in repos
        if not r["is_private"]
        and r["repo"].lower() not in excluded
        and (
            r["release_downloads"] > 0
            or r.get("clones_tracked", r["clones_14d"]) > 0
            or r.get("views_tracked", r["views_14d"]) > 0
            or r["stars"] > 0
        )
    ]
    dl_sort_key = lambda r: (
        -r["release_downloads"],
        -r.get("clones_tracked", r["clones_14d"]),
        -r.get("views_tracked", r["views_14d"]),
        -r["stars"],
        r["repo"].lower(),
    )
    clones_sort_key = lambda r: (
        -r.get("clones_tracked", r["clones_14d"]),
        -r["release_downloads"],
        -r.get("views_tracked", r["views_14d"]),
        -r["stars"],
        r["repo"].lower(),
    )

    project_repos.sort(key=dl_sort_key)

    base_repos = (baseline or {}).get("repos") or {}
    base_date = (baseline or {}).get("baseline_date")
    prev_candidates: list[dict[str, Any]] = []
    if base_repos:
        for r in project_repos:
            prev = base_repos.get(r["repo"])
            if not prev:
                continue
            if (
                prev["release_downloads"] > 0
                or prev["clones_tracked"] > 0
                or prev["views_tracked"] > 0
                or prev["stars"] > 0
            ):
                prev_candidates.append(
                    {
                        "repo": r["repo"],
                        "release_downloads": prev["release_downloads"],
                        "clones_14d": prev["clones_tracked"],
                        "clones_tracked": prev["clones_tracked"],
                        "views_14d": prev["views_tracked"],
                        "views_tracked": prev["views_tracked"],
                        "stars": prev["stars"],
                    }
                )

    prev_dl_ranks = {
        r["repo"]: i + 1 for i, r in enumerate(sorted(prev_candidates, key=dl_sort_key))
    }
    prev_clones_ranks = {
        r["repo"]: i + 1 for i, r in enumerate(sorted(prev_candidates, key=clones_sort_key))
    }

    lines = [
        START_MARKER,
        "## Open-Source Activity",
        "",
        "| All Repos | Release Downloads | Clones (14d / Tracked) | Commits | Cumulative LOC |",
        "|---:|---:|---:|---:|---:|",
        (
            f"| {fmt_int(totals['repos_total'])} "
            f"| {fmt_int(totals['release_downloads'])} "
            f"| {fmt_int(totals['clones_14d'])} / {fmt_int(totals.get('clones_tracked', totals['clones_14d']))} "
            f"| {fmt_int(totals['commits_total'])} "
            f"| {fmt_int(totals.get('loc_additions', 0))} |"
        ),
    ]

    def append_project_table(
        title: str, rows: list[dict[str, Any]], prev_ranks: dict[str, int]
    ) -> None:
        lines.extend(
            [
                "",
                f"### {title}",
                "",
                "| # | Repository | Created | Downloads | Clones (14d / Tracked) | LOC Added | Est. Token Burn |",
                "|---:|---|---|---:|---:|---:|---:|",
            ]
        )
        for idx, r in enumerate(rows, start=1):
            short_name = r["repo"].split("/", 1)[-1]
            url = r["url"]
            created_date = (r.get("created_at") or "")[:10]
            c14 = fmt_int(r["clones_14d"])
            ctrk_val = r.get("clones_tracked", r["clones_14d"])
            ctrk = fmt_int(ctrk_val)
            loc_val = r.get("loc_additions", 0)
            loc = fmt_int(loc_val)
            tok = fmt_tokens(loc_val)

            prev = base_repos.get(r["repo"])
            is_new_repo = bool(base_date and created_date and created_date > base_date)
            prev_rank = None if is_new_repo else prev_ranks.get(r["repo"])
            rank_cell = _format_rank_cell(idx, prev_rank) if base_repos else str(idx)
            dl_delta = _format_delta(
                r["release_downloads"], prev["release_downloads"] if prev else None
            )
            cl_delta = _format_delta(
                ctrk_val, prev["clones_tracked"] if prev else None
            )

            lines.append(
                f"| {rank_cell} | [{short_name}]({url}) | {created_date} "
                f"| {fmt_int(r['release_downloads'])}{dl_delta} "
                f"| {c14} / {ctrk}{cl_delta} | {loc} | {tok} |"
            )

    if project_repos and top_n > 0:
        append_project_table("Top Public Projects", project_repos[:top_n], prev_dl_ranks)

    by_clones = sorted(project_repos, key=clones_sort_key)

    if by_clones and new_top > 0:
        append_project_table(
            "Top Public Projects (by Clones)", by_clones[:new_top], prev_clones_ranks
        )

    if chart_src:
        lines.extend(
            [
                "",
                "### Weekly Traffic Trend",
                "",
                f"![Weekly clones and release downloads across repositories]({chart_src})",
            ]
        )

    lines.extend(
        [
            "",
            f"<sub>Auto-updated weekly · Traffic tracked since {tracking_since} · Est. token burn ≈ {fmt_int(EST_TOKENS_PER_LOC)} tokens/LOC added · Last updated: {captured_date} UTC</sub>",
            END_MARKER,
        ]
    )
    return "\n".join(lines)


def inject_stats_block(
    readme_text: str,
    new_block: str,
    *,
    force_timestamp: bool = False,
) -> tuple[str, bool]:
    """Return (updated_text, changed). Preserves all content outside markers."""
    existing_match = MARKER_PATTERN.search(readme_text)
    if existing_match:
        old_block = existing_match.group(0)
        if not force_timestamp:
            norm_old = TIMESTAMP_LINE_RE.sub("Last updated: <DATE>", old_block)
            norm_new = TIMESTAMP_LINE_RE.sub("Last updated: <DATE>", new_block)
            if norm_old == norm_new:
                return readme_text, False
        updated = (
            readme_text[: existing_match.start()]
            + new_block
            + readme_text[existing_match.end() :]
        )
        return updated, updated != readme_text

    # Insert cleanly above a trailing horizontal rule + footer if one exists.
    footer_match = re.search(r"\n+---\s*\n[^\n]+\s*\Z", readme_text)
    if footer_match:
        prefix = readme_text[: footer_match.start()].rstrip()
        footer = readme_text[footer_match.start() :].lstrip("\n")
        updated = f"{prefix}\n\n---\n\n{new_block}\n\n{footer}"
        if not updated.endswith("\n"):
            updated += "\n"
        return updated, True

    base = readme_text.rstrip()
    updated = f"{base}\n\n---\n\n{new_block}\n" if base else f"{new_block}\n"
    return updated, True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Collect public-only GitHub stats and update a profile README.md."
    )
    parser.add_argument(
        "--readme",
        type=Path,
        default=Path("README.md"),
        help="Path to the profile README.md file (default: ./README.md).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("stats"),
        help="Directory for public_stats.db (default: ./stats).",
    )
    parser.add_argument(
        "--db-name",
        default="public_stats.db",
        help="SQLite filename inside --out-dir (default: public_stats.db).",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=15,
        help="Number of top public projects to display (default: 15).",
    )
    parser.add_argument(
        "--new-top",
        type=int,
        default=15,
        help="Number of newest public projects to display (default: 15).",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Repository full name (owner/repo) to exclude from the Top Projects table. Repeatable.",
    )
    parser.add_argument(
        "--token",
        help="GitHub PAT (defaults to GITHUB_TOKEN, GH_TOKEN, or `gh auth token`).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=6,
        help="Concurrent workers for REST traffic queries (default: 6).",
    )
    parser.add_argument(
        "--write-json-csv",
        action="store_true",
        help="Also write latest_stats.json and latest_stats.csv (public repos only) into --out-dir.",
    )
    parser.add_argument(
        "--force-timestamp",
        action="store_true",
        help="Update the README timestamp even when no metrics changed.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes and diff without modifying README.md or the persistent SQLite DB.",
    )
    parser.add_argument(
        "--no-chart",
        action="store_true",
        help="Skip generating/embedding the weekly traffic trend SVG.",
    )
    parser.add_argument(
        "--chart-weeks",
        type=int,
        default=12,
        help="Number of weeks shown in the trend chart (default: 12).",
    )
    args = parser.parse_args()

    if not args.readme.exists():
        raise SystemExit(f"Error: README not found at {args.readme}")

    token = stats_mod.resolve_token(args.token)

    if args.dry_run:
        with tempfile.TemporaryDirectory(prefix="gh-profile-stats-dryrun-") as tmp:
            tmp_dir = Path(tmp)
            existing_db = args.out_dir / args.db_name
            if existing_db.exists():
                shutil.copy2(existing_db, tmp_dir / args.db_name)
            snapshot, _ = stats_mod.collect_stats(
                token=token,
                public_only=False,
                anonymize_private=True,
                out_dir=tmp_dir,
                db_name=args.db_name,
                workers=args.workers,
                write_json_csv=False,
            )
    else:
        snapshot, db_path = stats_mod.collect_stats(
            token=token,
            public_only=False,
            anonymize_private=True,
            out_dir=args.out_dir,
            db_name=args.db_name,
            workers=args.workers,
            write_json_csv=args.write_json_csv,
        )
        print(f"Updated SQLite database (private repos anonymized): {db_path}", file=sys.stderr)

    if args.dry_run:
        chart_src = "stats/traffic_trend.svg"
    elif args.no_chart:
        chart_src = None
    else:
        svg_path = args.out_dir / "traffic_trend.svg"
        generated = weekly_chart.generate_chart(db_path, svg_path, weeks=args.chart_weeks)
        chart_src = Path(os.path.relpath(svg_path, args.readme.parent)).as_posix()
        if generated:
            print(f"Generated weekly traffic chart: {svg_path}", file=sys.stderr)
        else:
            print("No traffic data in DB; chart skipped.", file=sys.stderr)
            chart_src = None

    baseline_db = (args.out_dir / args.db_name) if args.dry_run else db_path
    baseline = stats_mod.load_weekly_baseline(
        baseline_db, snapshot["captured_at"], days=7
    )

    new_block = render_stats_block(
        snapshot,
        top_n=args.top,
        new_top=args.new_top,
        exclude_repos=set(args.exclude),
        chart_src=chart_src,
        baseline=baseline,
    )

    original = args.readme.read_text(encoding="utf-8")
    updated, changed = inject_stats_block(
        original,
        new_block,
        force_timestamp=args.force_timestamp,
    )

    if args.dry_run:
        print("=== Rendered README Section ===")
        print(new_block)
        print("\n=== Unified Diff ===")
        diff = difflib.unified_diff(
            original.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=f"a/{args.readme.name}",
            tofile=f"b/{args.readme.name}",
        )
        diff_text = "".join(diff)
        print(diff_text if diff_text else "(no changes)")
        return

    if changed:
        args.readme.write_text(updated, encoding="utf-8")
        print(f"Updated {args.readme}")
    else:
        print(f"No metric changes; left {args.readme} unchanged.")


if __name__ == "__main__":
    main()
