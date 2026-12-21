#!/usr/bin/env python3
"""Update a GitHub profile README.md with public repository stats (Option 1).

Strictly collects PUBLIC repositories only (`privacy: PUBLIC`) so no private
repository names or metrics are ever fetched, stored, or exposed in a public
profile repository.

Persists daily clone/view buckets to a public-only SQLite database so cumulative
tracked totals grow beyond GitHub's rolling 14-day traffic window.

With --include-private-totals, a second pass fetches every owned repository and adds
an all-repository summary row. That pass writes only to a temporary directory, so
private repository names and per-repository traffic are never stored or displayed;
private repositories appear solely as aggregate counts.
"""

from __future__ import annotations

import argparse
import difflib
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

START_MARKER = "<!-- GITHUB-STATS:START -->"
END_MARKER = "<!-- GITHUB-STATS:END -->"
MARKER_PATTERN = re.compile(
    re.escape(START_MARKER) + r".*?" + re.escape(END_MARKER),
    flags=re.DOTALL,
)
TIMESTAMP_LINE_RE = re.compile(r"Last updated: \d{4}-\d{2}-\d{2} UTC")


def fmt_int(value: int) -> str:
    return f"{int(value):,}"


def render_stats_block(
    snapshot: dict[str, Any],
    *,
    top_n: int = 10,
    exclude_repos: set[str] | None = None,
    all_snapshot: dict[str, Any] | None = None,
) -> str:
    totals = snapshot["totals"]
    repos = snapshot["repositories"]
    login = snapshot["account"]["login"]
    captured_date = snapshot["captured_at"][:10]
    tracking_since = totals.get("tracking_since") or captured_date
    all_totals = (all_snapshot or {}).get("totals")
    private_repos = [
        r for r in (all_snapshot or {}).get("repositories", []) if r["is_private"]
    ]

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
    project_repos.sort(
        key=lambda r: (
            -r["release_downloads"],
            -r.get("clones_tracked", r["clones_14d"]),
            -r.get("views_tracked", r["views_14d"]),
            -r["stars"],
            r["repo"].lower(),
        )
    )

    public_cells = [
        fmt_int(totals["public_repos"]),
        fmt_int(totals["release_downloads"]),
        f"{fmt_int(totals['clones_14d'])} / {fmt_int(totals.get('clones_tracked', totals['clones_14d']))}",
        f"{fmt_int(totals['views_14d'])} / {fmt_int(totals.get('views_tracked', totals['views_14d']))}",
        fmt_int(totals["commits_total"]),
    ]

    if all_totals:
        # Private repositories have no persisted history (it is never stored), so the
        # all-repository row carries the native 14-day figures only.
        header = "| Scope | Repos | Release Downloads | Clones (14d / Tracked) | Views (14d / Tracked) | Commits |"
        alignment = "|---|---:|---:|---:|---:|---:|"
        rows = [
            "| Public | " + " | ".join(public_cells) + " |",
            (
                f"| All (public + {fmt_int(len(private_repos))} private) "
                f"| {fmt_int(all_totals['repos_total'])} "
                f"| {fmt_int(all_totals['release_downloads'])} "
                f"| {fmt_int(all_totals['clones_14d'])} / n/a "
                f"| {fmt_int(all_totals['views_14d'])} / n/a "
                f"| {fmt_int(all_totals['commits_total'])} |"
            ),
        ]
    else:
        header = "| Public Repos | Release Downloads | Clones (14d / Tracked) | Views (14d / Tracked) | Commits |"
        alignment = "|---:|---:|---:|---:|---:|"
        rows = ["| " + " | ".join(public_cells) + " |"]

    lines = [START_MARKER, "## Open-Source Activity", "", header, alignment, *rows]

    if project_repos and top_n > 0:
        lines.extend(
            [
                "",
                "### Top Public Projects",
                "",
                "| Repository | Downloads | Clones (14d / Tracked) | Views (14d / Tracked) |",
                "|---|---:|---:|---:|",
            ]
        )
        for r in project_repos[:top_n]:
            short_name = r["repo"].split("/", 1)[-1]
            url = r["url"]
            c14 = fmt_int(r["clones_14d"])
            ctrk = fmt_int(r.get("clones_tracked", r["clones_14d"]))
            v14 = fmt_int(r["views_14d"])
            vtrk = fmt_int(r.get("views_tracked", r["views_14d"]))
            lines.append(
                f"| [{short_name}]({url}) | {fmt_int(r['release_downloads'])} | {c14} / {ctrk} | {v14} / {vtrk} |"
            )
        if private_repos:
            lines.append(
                f"| _{len(private_repos)} private repositories (aggregate)_ "
                f"| {fmt_int(sum(r['release_downloads'] for r in private_repos))} "
                f"| {fmt_int(sum(r['clones_14d'] for r in private_repos))} / n/a "
                f"| {fmt_int(sum(r['views_14d'] for r in private_repos))} / n/a |"
            )

    lines.extend(
        [
            "",
            (
                f"<sub>Auto-updated weekly · Traffic tracked since {tracking_since} · "
                + ("Private repositories appear only as totals · " if all_totals else "")
                + f"Last updated: {captured_date} UTC</sub>"
            ),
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
        default=10,
        help="Number of top public projects to display (default: 10).",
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
        "--include-private-totals",
        action="store_true",
        help=(
            "Also fetch every owned repository (public and private) and add an "
            "all-repository summary row plus one aggregate private row. Private "
            "repositories are never stored or named."
        ),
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
                public_only=True,
                out_dir=tmp_dir,
                db_name=args.db_name,
                workers=args.workers,
                write_json_csv=False,
            )
    else:
        snapshot, db_path = stats_mod.collect_stats(
            token=token,
            public_only=True,
            out_dir=args.out_dir,
            db_name=args.db_name,
            workers=args.workers,
            write_json_csv=args.write_json_csv,
        )
        print(f"Updated public-only SQLite database: {db_path}", file=sys.stderr)

    all_snapshot: dict[str, Any] | None = None
    if args.include_private_totals:
        # Second pass over every owned repository. It writes only to a temporary
        # directory, so private repository names never reach this repository or the
        # public-only database; the README receives aggregate counts only.
        with tempfile.TemporaryDirectory(prefix="gh-profile-stats-all-") as all_tmp:
            all_snapshot, _ = stats_mod.collect_stats(
                token=token,
                public_only=False,
                out_dir=Path(all_tmp),
                db_name=args.db_name,
                workers=args.workers,
                write_json_csv=False,
            )

    # Extra defense-in-depth verification before touching a public profile README.
    private_leaks = [r["repo"] for r in snapshot["repositories"] if r.get("is_private")]
    if private_leaks:
        raise SystemExit(f"Safety abort: private repositories detected in public-only mode: {private_leaks}")

    new_block = render_stats_block(
        snapshot,
        top_n=args.top,
        exclude_repos=set(args.exclude),
        all_snapshot=all_snapshot,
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
