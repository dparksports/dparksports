#!/usr/bin/env python3
"""Collect GitHub account & repository stats (downloads, clones, views, referrers, engagement).

Uses GitHub's GraphQL API for bulk repository + release metadata and the REST API for
14-day traffic metrics (clones, views, popular referrers, popular paths).
Persists results to JSON, CSV, and an append/upsert SQLite database so traffic history
is preserved beyond GitHub's rolling 14-day window.

Zero external dependencies (Python 3.9+ standard library only).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

API_BASE = "https://api.github.com"
GRAPHQL_URL = f"{API_BASE}/graphql"
PUSH_PERMISSIONS = {"ADMIN", "MAINTAIN", "WRITE"}

REPO_FIELDS_FRAGMENT = """
fragment RepoFields on Repository {
  nameWithOwner
  url
  isPrivate
  isArchived
  isFork
  isTemplate
  viewerPermission
  diskUsage
  stargazerCount
  forkCount
  watchers { totalCount }
  openIssues: issues(states: OPEN) { totalCount }
  closedIssues: issues(states: CLOSED) { totalCount }
  openPRs: pullRequests(states: OPEN) { totalCount }
  mergedPRs: pullRequests(states: MERGED) { totalCount }
  closedPRs: pullRequests(states: CLOSED) { totalCount }
  discussions { totalCount }
  primaryLanguage { name }
  licenseInfo { spdxId }
  createdAt
  updatedAt
  pushedAt
  defaultBranchRef {
    name
    target {
      ... on Commit {
        history { totalCount }
      }
    }
  }
  releases(first: 50, orderBy: {field: CREATED_AT, direction: DESC}) {
    totalCount
    pageInfo { hasNextPage }
    nodes {
      tagName
      name
      isDraft
      isPrerelease
      publishedAt
      releaseAssets(first: 50) {
        totalCount
        pageInfo { hasNextPage }
        nodes {
          name
          downloadCount
          size
        }
      }
    }
  }
}
"""

VIEWER_QUERY = (
    REPO_FIELDS_FRAGMENT
    + """
query($cursor: String, $affiliations: [RepositoryAffiliation!], $privacy: RepositoryPrivacy) {
  viewer {
    login
    name
    followers { totalCount }
    following { totalCount }
    contributionsCollection {
      totalCommitContributions
      totalIssueContributions
      totalPullRequestContributions
      totalPullRequestReviewContributions
      restrictedContributionsCount
      contributionCalendar {
        totalContributions
      }
    }
    repositories(
      first: 25
      after: $cursor
      ownerAffiliations: $affiliations
      privacy: $privacy
      orderBy: {field: UPDATED_AT, direction: DESC}
    ) {
      totalCount
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        ...RepoFields
      }
    }
  }
}
"""
)

ORG_QUERY = (
    REPO_FIELDS_FRAGMENT
    + """
query($org: String!, $cursor: String, $privacy: RepositoryPrivacy) {
  organization(login: $org) {
    login
    name
    repositories(
      first: 25
      after: $cursor
      privacy: $privacy
      orderBy: {field: UPDATED_AT, direction: DESC}
    ) {
      totalCount
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        ...RepoFields
      }
    }
  }
}
"""
)


def resolve_token(cli_token: str | None) -> str:
    if cli_token:
        return cli_token.strip()
    for env_key in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            check=True,
        )
        token = proc.stdout.strip()
        if token:
            return token
    except (FileNotFoundError, subprocess.CalledProcessError):
        pass
    raise SystemExit(
        "Error: No GitHub token found. Run `gh auth login`, pass --token, or set GITHUB_TOKEN."
    )


class GitHubClient:
    def __init__(self, token: str, timeout: int = 30) -> None:
        self.token = token
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "github-account-stats-collector/1.0",
        }

    def request_json(
        self,
        url: str,
        method: str = "GET",
        body: dict[str, Any] | None = None,
        max_retries: int = 4,
    ) -> tuple[Any, dict[str, str]]:
        data, resp_headers, _ = self.request_json_with_status(
            url, method=method, body=body, max_retries=max_retries
        )
        return data, resp_headers

    def request_json_with_status(
        self,
        url: str,
        method: str = "GET",
        body: dict[str, Any] | None = None,
        max_retries: int = 4,
    ) -> tuple[Any, dict[str, str], int]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._headers()
        if data is not None:
            headers["Content-Type"] = "application/json"

        for attempt in range(max_retries + 1):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    return (json.loads(raw) if raw else None), resp_headers, resp.status
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                resp_headers = {k.lower(): v for k, v in exc.headers.items()}
                is_rate_limit = exc.code == 429 or (
                    exc.code == 403
                    and (
                        resp_headers.get("x-ratelimit-remaining") == "0"
                        or "retry-after" in resp_headers
                        or "secondary rate limit" in err_body.lower()
                        or "rate limit" in err_body.lower()
                    )
                )
                is_transient = exc.code in (500, 502, 503, 504)
                if (is_rate_limit or is_transient) and attempt < max_retries:
                    retry_after = resp_headers.get("retry-after")
                    if retry_after and retry_after.isdigit():
                        wait = min(int(retry_after), 60)
                    else:
                        wait = min(2 ** (attempt + 1), 30)
                    time.sleep(wait)
                    continue
                raise RuntimeError(f"HTTP {exc.code} for {url}: {err_body[:300]}") from exc
            except urllib.error.URLError as exc:
                if attempt < max_retries:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise RuntimeError(f"Network error for {url}: {exc}") from exc

        raise RuntimeError(f"Exhausted retries for {url}")

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        payload, _ = self.request_json(
            GRAPHQL_URL, method="POST", body={"query": query, "variables": variables}
        )
        if not isinstance(payload, dict):
            raise RuntimeError(f"Unexpected GraphQL response: {payload!r}")
        if payload.get("errors") and not payload.get("data"):
            raise RuntimeError(f"GraphQL error: {payload['errors']}")
        return payload["data"]

    def rest_get_paginated(self, path: str) -> list[Any]:
        url = f"{API_BASE}{path}" if path.startswith("/") else path
        results: list[Any] = []
        while url:
            data, headers = self.request_json(url)
            if isinstance(data, list):
                results.extend(data)
            else:
                break
            link = headers.get("link", "")
            next_match = re.search(r'<([^>]+)>;\s*rel="next"', link)
            url = next_match.group(1) if next_match else ""
        return results

    def rest_get_optional(self, path: str) -> tuple[Any | None, str | None]:
        url = f"{API_BASE}{path}"
        try:
            data, _ = self.request_json(url)
            return data, None
        except RuntimeError as exc:
            return None, str(exc)

    def rest_get_stats(
        self, path: str, max_202_retries: int = 5
    ) -> tuple[Any | None, int | None]:
        """GET a GitHub /stats/* endpoint, retrying on HTTP 202 while GitHub computes."""
        url = f"{API_BASE}{path}"
        for attempt in range(max_202_retries + 1):
            try:
                data, _, status = self.request_json_with_status(url)
            except RuntimeError:
                return None, None
            if status == 202:
                if attempt < max_202_retries:
                    time.sleep(min(2.0 + attempt * 1.5, 6.0))
                    continue
                return None, 202
            return data, status
        return None, None


def fetch_all_repos_graphql(
    client: GitHubClient,
    org: str | None,
    affiliations: list[str],
    public_only: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    repos: list[dict[str, Any]] = []
    account: dict[str, Any] = {}
    cursor: str | None = None
    privacy = "PUBLIC" if public_only else None

    while True:
        if org:
            data = client.graphql(
                ORG_QUERY, {"org": org, "cursor": cursor, "privacy": privacy}
            )
            root = data.get("organization")
            if not root:
                raise SystemExit(f"Error: Organization '{org}' not found or inaccessible.")
            if not account:
                account = {
                    "type": "organization",
                    "login": root["login"],
                    "name": root.get("name"),
                }
        else:
            data = client.graphql(
                VIEWER_QUERY,
                {"cursor": cursor, "affiliations": affiliations, "privacy": privacy},
            )
            root = data["viewer"]
            if not account:
                cc = root.get("contributionsCollection") or {}
                account = {
                    "type": "user",
                    "login": root["login"],
                    "name": root.get("name"),
                    "followers": (root.get("followers") or {}).get("totalCount", 0),
                    "following": (root.get("following") or {}).get("totalCount", 0),
                    "contributions_last_year": {
                        "total": (cc.get("contributionCalendar") or {}).get(
                            "totalContributions", 0
                        ),
                        "commits": cc.get("totalCommitContributions", 0),
                        "pull_requests": cc.get("totalPullRequestContributions", 0),
                        "issues": cc.get("totalIssueContributions", 0),
                        "reviews": cc.get("totalPullRequestReviewContributions", 0),
                        "restricted": cc.get("restrictedContributionsCount", 0),
                    },
                }

        conn = root["repositories"]
        for node in conn.get("nodes") or []:
            if not node:
                continue
            if public_only and node.get("isPrivate"):
                continue
            repos.append(node)

        page_info = conn["pageInfo"]
        if not page_info["hasNextPage"]:
            break
        cursor = page_info["endCursor"]

    return account, repos


def extract_releases(
    client: GitHubClient, repo_node: dict[str, Any]
) -> tuple[int, int, list[dict[str, Any]]]:
    """Return (releases_count, total_downloads, release_assets_list)."""
    full_name = repo_node["nameWithOwner"]
    rel_conn = repo_node.get("releases") or {}
    rel_nodes = rel_conn.get("nodes") or []
    needs_rest_fallback = bool((rel_conn.get("pageInfo") or {}).get("hasNextPage")) or any(
        ((r.get("releaseAssets") or {}).get("pageInfo") or {}).get("hasNextPage")
        for r in rel_nodes
        if r
    )

    assets_out: list[dict[str, Any]] = []
    if needs_rest_fallback:
        rest_releases = client.rest_get_paginated(
            f"/repos/{full_name}/releases?per_page=100"
        )
        releases_count = len(rest_releases)
        for rel in rest_releases:
            tag = rel.get("tag_name") or ""
            published_at = rel.get("published_at")
            for asset in rel.get("assets") or []:
                assets_out.append(
                    {
                        "tag_name": tag,
                        "published_at": published_at,
                        "name": asset.get("name") or "",
                        "download_count": int(asset.get("download_count") or 0),
                        "size_bytes": int(asset.get("size") or 0),
                    }
                )
    else:
        releases_count = int(rel_conn.get("totalCount") or 0)
        for rel in rel_nodes:
            if not rel:
                continue
            tag = rel.get("tagName") or ""
            published_at = rel.get("publishedAt")
            for asset in (rel.get("releaseAssets") or {}).get("nodes") or []:
                if not asset:
                    continue
                assets_out.append(
                    {
                        "tag_name": tag,
                        "published_at": published_at,
                        "name": asset.get("name") or "",
                        "download_count": int(asset.get("downloadCount") or 0),
                        "size_bytes": int(asset.get("size") or 0),
                    }
                )

    total_downloads = sum(a["download_count"] for a in assets_out)
    return releases_count, total_downloads, assets_out


def fetch_repo_traffic(client: GitHubClient, full_name: str) -> dict[str, Any]:
    encoded = "/".join(urllib.parse.quote(part, safe="") for part in full_name.split("/"))
    clones_data, clones_err = client.rest_get_optional(
        f"/repos/{encoded}/traffic/clones"
    )
    views_data, views_err = client.rest_get_optional(f"/repos/{encoded}/traffic/views")
    ref_data, ref_err = client.rest_get_optional(
        f"/repos/{encoded}/traffic/popular/referrers"
    )
    paths_data, paths_err = client.rest_get_optional(
        f"/repos/{encoded}/traffic/popular/paths"
    )

    errors = [e for e in (clones_err, views_err, ref_err, paths_err) if e]
    clones_daily = [
        {
            "date": (item.get("timestamp") or "")[:10],
            "count": int(item.get("count") or 0),
            "uniques": int(item.get("uniques") or 0),
        }
        for item in ((clones_data or {}).get("clones") or [])
    ]
    views_daily = [
        {
            "date": (item.get("timestamp") or "")[:10],
            "count": int(item.get("count") or 0),
            "uniques": int(item.get("uniques") or 0),
        }
        for item in ((views_data or {}).get("views") or [])
    ]

    return {
        "accessible": len(errors) < 4,
        "clones_14d": int((clones_data or {}).get("count") or 0),
        "unique_clones_14d": int((clones_data or {}).get("uniques") or 0),
        "clones_daily": clones_daily,
        "views_14d": int((views_data or {}).get("count") or 0),
        "unique_views_14d": int((views_data or {}).get("uniques") or 0),
        "views_daily": views_daily,
        "top_referrers": ref_data if isinstance(ref_data, list) else [],
        "top_paths": paths_data if isinstance(paths_data, list) else [],
        "errors": errors,
    }


def fetch_repo_loc_additions(client: GitHubClient, full_name: str) -> int | None:
    """Return cumulative LOC additions for a repo from /stats/code_frequency, or None if unavailable."""
    encoded = "/".join(urllib.parse.quote(part, safe="") for part in full_name.split("/"))
    data, status = client.rest_get_stats(f"/repos/{encoded}/stats/code_frequency")
    if status == 204:
        return 0
    if status == 200 and isinstance(data, list):
        return sum(
            int(week[1])
            for week in data
            if isinstance(week, list) and len(week) >= 2 and week[1] is not None
        )
    return None


def normalize_repo(
    client: GitHubClient,
    node: dict[str, Any],
    traffic: dict[str, Any] | None,
    loc_additions: int = 0,
) -> dict[str, Any]:
    releases_count, release_downloads, release_assets = extract_releases(client, node)
    default_branch = node.get("defaultBranchRef") or {}
    commits_total = (
        ((default_branch.get("target") or {}).get("history") or {}).get("totalCount")
        or 0
    )

    tr = traffic or {
        "accessible": False,
        "clones_14d": 0,
        "unique_clones_14d": 0,
        "clones_daily": [],
        "views_14d": 0,
        "unique_views_14d": 0,
        "views_daily": [],
        "top_referrers": [],
        "top_paths": [],
        "errors": [],
    }

    return {
        "repo": node["nameWithOwner"],
        "url": node["url"],
        "visibility": "private" if node["isPrivate"] else "public",
        "is_private": bool(node["isPrivate"]),
        "is_archived": bool(node["isArchived"]),
        "is_fork": bool(node["isFork"]),
        "permission": node.get("viewerPermission"),
        "language": (node.get("primaryLanguage") or {}).get("name") or "",
        "license": (node.get("licenseInfo") or {}).get("spdxId") or "",
        "size_kb": int(node.get("diskUsage") or 0),
        "default_branch": default_branch.get("name") or "",
        "commits_total": int(commits_total),
        "loc_additions": int(loc_additions),
        "stars": int(node.get("stargazerCount") or 0),
        "forks": int(node.get("forkCount") or 0),
        "watchers": int((node.get("watchers") or {}).get("totalCount") or 0),
        "open_issues": int((node.get("openIssues") or {}).get("totalCount") or 0),
        "closed_issues": int((node.get("closedIssues") or {}).get("totalCount") or 0),
        "open_prs": int((node.get("openPRs") or {}).get("totalCount") or 0),
        "merged_prs": int((node.get("mergedPRs") or {}).get("totalCount") or 0),
        "closed_prs": int((node.get("closedPRs") or {}).get("totalCount") or 0),
        "discussions": int((node.get("discussions") or {}).get("totalCount") or 0),
        "releases_count": releases_count,
        "release_downloads": release_downloads,
        "release_assets": release_assets,
        "clones_14d": tr["clones_14d"],
        "unique_clones_14d": tr["unique_clones_14d"],
        "views_14d": tr["views_14d"],
        "unique_views_14d": tr["unique_views_14d"],
        "traffic_accessible": tr["accessible"],
        "clones_daily": tr["clones_daily"],
        "views_daily": tr["views_daily"],
        "top_referrers": tr["top_referrers"],
        "top_paths": tr["top_paths"],
        "traffic_errors": tr["errors"],
        "created_at": node.get("createdAt"),
        "updated_at": node.get("updatedAt"),
        "pushed_at": node.get("pushedAt"),
    }


def write_csv(path: Path, repos: list[dict[str, Any]]) -> None:
    fields = [
        "repo",
        "visibility",
        "is_archived",
        "is_fork",
        "language",
        "license",
        "size_kb",
        "commits_total",
        "loc_additions",
        "stars",
        "forks",
        "watchers",
        "open_issues",
        "closed_issues",
        "open_prs",
        "merged_prs",
        "discussions",
        "releases_count",
        "release_downloads",
        "clones_14d",
        "unique_clones_14d",
        "views_14d",
        "unique_views_14d",
        "created_at",
        "pushed_at",
    ]
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for r in repos:
            writer.writerow({k: r.get(k, "") for k in fields})


def _db_repo_key(repo: dict[str, Any], anonymize_private: bool) -> str:
    if anonymize_private and repo.get("is_private"):
        digest = hashlib.sha256(repo["repo"].encode("utf-8")).hexdigest()[:12]
        return f"private/{digest}"
    return repo["repo"]


def persist_sqlite(
    db_path: Path,
    captured_at: str,
    account: dict[str, Any],
    totals: dict[str, Any],
    repos: list[dict[str, Any]],
    *,
    anonymize_private: bool = False,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS account_snapshots (
                captured_at TEXT NOT NULL,
                account_login TEXT NOT NULL,
                account_type TEXT NOT NULL,
                repos_total INTEGER,
                public_repos INTEGER,
                private_repos INTEGER,
                stars INTEGER,
                forks INTEGER,
                watchers INTEGER,
                commits_total INTEGER,
                release_downloads INTEGER,
                clones_14d INTEGER,
                unique_clones_14d INTEGER,
                views_14d INTEGER,
                unique_views_14d INTEGER,
                PRIMARY KEY (captured_at, account_login)
            );

            CREATE TABLE IF NOT EXISTS repo_snapshots (
                captured_at TEXT NOT NULL,
                repo TEXT NOT NULL,
                visibility TEXT,
                language TEXT,
                size_kb INTEGER,
                commits_total INTEGER,
                stars INTEGER,
                forks INTEGER,
                watchers INTEGER,
                open_issues INTEGER,
                closed_issues INTEGER,
                open_prs INTEGER,
                merged_prs INTEGER,
                releases_count INTEGER,
                release_downloads INTEGER,
                clones_14d INTEGER,
                unique_clones_14d INTEGER,
                views_14d INTEGER,
                unique_views_14d INTEGER,
                pushed_at TEXT,
                loc_additions INTEGER,
                created_at TEXT,
                PRIMARY KEY (captured_at, repo)
            );

            CREATE TABLE IF NOT EXISTS daily_clones (
                repo TEXT NOT NULL,
                date TEXT NOT NULL,
                count INTEGER NOT NULL,
                uniques INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (repo, date)
            );

            CREATE TABLE IF NOT EXISTS daily_views (
                repo TEXT NOT NULL,
                date TEXT NOT NULL,
                count INTEGER NOT NULL,
                uniques INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (repo, date)
            );

            CREATE TABLE IF NOT EXISTS release_asset_snapshots (
                captured_at TEXT NOT NULL,
                repo TEXT NOT NULL,
                tag_name TEXT NOT NULL,
                asset_name TEXT NOT NULL,
                download_count INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL,
                PRIMARY KEY (captured_at, repo, tag_name, asset_name)
            );
            """
        )

        # Migrate existing repo_snapshots tables that predate loc_additions / created_at.
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(repo_snapshots)").fetchall()
        }
        if "loc_additions" not in existing_cols:
            conn.execute("ALTER TABLE repo_snapshots ADD COLUMN loc_additions INTEGER")
        if "created_at" not in existing_cols:
            conn.execute("ALTER TABLE repo_snapshots ADD COLUMN created_at TEXT")

        conn.execute(
            """
            INSERT OR REPLACE INTO account_snapshots VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                captured_at,
                account.get("login", ""),
                account.get("type", "user"),
                totals["repos_total"],
                totals["public_repos"],
                totals["private_repos"],
                totals["stars"],
                totals["forks"],
                totals["watchers"],
                totals["commits_total"],
                totals["release_downloads"],
                totals["clones_14d"],
                totals["unique_clones_14d"],
                totals["views_14d"],
                totals["unique_views_14d"],
            ),
        )

        for r in repos:
            db_key = _db_repo_key(r, anonymize_private)
            is_anon = anonymize_private and r.get("is_private")
            conn.execute(
                """
                INSERT OR REPLACE INTO repo_snapshots (
                    captured_at, repo, visibility, language, size_kb, commits_total,
                    stars, forks, watchers, open_issues, closed_issues, open_prs,
                    merged_prs, releases_count, release_downloads, clones_14d,
                    unique_clones_14d, views_14d, unique_views_14d, pushed_at,
                    loc_additions, created_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    captured_at,
                    db_key,
                    r["visibility"],
                    "" if is_anon else r["language"],
                    r["size_kb"],
                    r["commits_total"],
                    r["stars"],
                    r["forks"],
                    r["watchers"],
                    r["open_issues"],
                    r["closed_issues"],
                    r["open_prs"],
                    r["merged_prs"],
                    r["releases_count"],
                    r["release_downloads"],
                    r["clones_14d"],
                    r["unique_clones_14d"],
                    r["views_14d"],
                    r["unique_views_14d"],
                    "" if is_anon else r["pushed_at"],
                    r["loc_additions"],
                    "" if is_anon else r["created_at"],
                ),
            )

            for day in r["clones_daily"]:
                if day["date"]:
                    conn.execute(
                        """
                        INSERT INTO daily_clones (repo, date, count, uniques, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(repo, date) DO UPDATE SET
                            count = MAX(daily_clones.count, excluded.count),
                            uniques = MAX(daily_clones.uniques, excluded.uniques),
                            updated_at = excluded.updated_at
                        """,
                        (db_key, day["date"], day["count"], day["uniques"], captured_at),
                    )

            for day in r["views_daily"]:
                if day["date"]:
                    conn.execute(
                        """
                        INSERT INTO daily_views (repo, date, count, uniques, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(repo, date) DO UPDATE SET
                            count = MAX(daily_views.count, excluded.count),
                            uniques = MAX(daily_views.uniques, excluded.uniques),
                            updated_at = excluded.updated_at
                        """,
                        (db_key, day["date"], day["count"], day["uniques"], captured_at),
                    )

            if not is_anon:
                for asset in r["release_assets"]:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO release_asset_snapshots VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            captured_at,
                            db_key,
                            asset["tag_name"],
                            asset["name"],
                            asset["download_count"],
                            asset["size_bytes"],
                        ),
                    )

        conn.commit()
    finally:
        conn.close()


def aggregate_referrers(repos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_ref: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "uniques": 0})
    for r in repos:
        for ref in r.get("top_referrers") or []:
            name = ref.get("referrer") or "unknown"
            by_ref[name]["count"] += int(ref.get("count") or 0)
            by_ref[name]["uniques"] += int(ref.get("uniques") or 0)
    return sorted(
        [{"referrer": k, **v} for k, v in by_ref.items()],
        key=lambda x: (-x["count"], -x["uniques"], x["referrer"]),
    )


def print_summary(
    captured_at: str,
    account: dict[str, Any],
    totals: dict[str, Any],
    repos: list[dict[str, Any]],
    top_referrers: list[dict[str, Any]],
    top_n: int,
) -> None:
    print(f"=== GitHub Account Stats ({account['login']}) — {captured_at} ===")
    print(
        f"Repos: {totals['repos_total']} "
        f"({totals['public_repos']} public, {totals['private_repos']} private, "
        f"{totals['archived_repos']} archived)"
    )
    if account.get("type") == "user":
        cc = account.get("contributions_last_year") or {}
        print(
            f"Followers: {account.get('followers', 0)} | Following: {account.get('following', 0)} | "
            f"Last-year contributions: {cc.get('total', 0)} "
            f"(commits: {cc.get('commits', 0)}, PRs: {cc.get('pull_requests', 0)}, "
            f"issues: {cc.get('issues', 0)}, reviews: {cc.get('reviews', 0)})"
        )
    print(
        f"Totals: {totals['stars']} stars | {totals['forks']} forks | "
        f"{totals['watchers']} watchers | {totals['commits_total']} commits | "
        f"{totals['releases_count']} releases | {totals['release_downloads']} asset downloads"
    )
    print(
        f"14-Day Traffic: {totals['clones_14d']} clones ({totals['unique_clones_14d']} unique sum) | "
        f"{totals['views_14d']} views ({totals['unique_views_14d']} unique sum)"
    )
    print()

    header = (
        f"{'Repository':<42} {'Vis':<4} {'Stars':>5} {'Forks':>5} "
        f"{'Dl(All)':>7} {'Clones':>6} {'UCln':>5} {'Views':>6} {'UVw':>5} {'Commits':>7}"
    )
    active_repos = [
        r
        for r in repos
        if (
            r["release_downloads"]
            or r["clones_14d"]
            or r["views_14d"]
            or r["stars"]
            or r["forks"]
        )
    ]
    active_repos.sort(
        key=lambda r: (
            -r["release_downloads"],
            -r["clones_14d"],
            -r["views_14d"],
            -r["stars"],
            r["repo"],
        )
    )
    print(f"--- Top Active Repositories (showing {min(len(active_repos), top_n)} of {len(active_repos)} with activity) ---")
    print(header)
    print("-" * len(header))
    for r in active_repos[:top_n]:
        vis = "priv" if r["is_private"] else "pub"
        print(
            f"{r['repo'][:42]:<42} {vis:<4} {r['stars']:>5} {r['forks']:>5} "
            f"{r['release_downloads']:>7} {r['clones_14d']:>6} {r['unique_clones_14d']:>5} "
            f"{r['views_14d']:>6} {r['unique_views_14d']:>5} {r['commits_total']:>7}"
        )

    if top_referrers:
        print("\n--- Top Referrers (14d, summed across repos) ---")
        for ref in top_referrers[:10]:
            print(f"  {ref['referrer']:<30} {ref['count']:>6} views ({ref['uniques']} unique sum)")


def load_previous_loc(db_path: Path) -> dict[str, int]:
    """Return the most recent non-null loc_additions per repo from SQLite."""
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(db_path)
    try:
        cols = {
            row[1] for row in conn.execute("PRAGMA table_info(repo_snapshots)").fetchall()
        }
        if "loc_additions" not in cols:
            return {}
        rows = conn.execute(
            """
            SELECT rs.repo, rs.loc_additions
            FROM repo_snapshots rs
            INNER JOIN (
                SELECT repo, MAX(captured_at) AS max_ts
                FROM repo_snapshots
                WHERE loc_additions IS NOT NULL
                GROUP BY repo
            ) latest ON rs.repo = latest.repo AND rs.captured_at = latest.max_ts
            """
        ).fetchall()
        return {repo: int(val) for repo, val in rows if val is not None}
    finally:
        conn.close()


def load_weekly_baseline(
    db_path: Path,
    captured_at: str,
    *,
    days: int = 7,
) -> dict[str, Any]:
    """Return per-repo baseline metrics from ~`days` ago for rank/delta comparison."""
    if not db_path.exists():
        return {"baseline_date": None, "repos": {}}

    cur_dt = datetime.datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    target_dt = cur_dt - datetime.timedelta(days=days)
    target_ts = target_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    target_date = target_dt.strftime("%Y-%m-%d")

    conn = sqlite3.connect(db_path)
    try:
        snap_rows = conn.execute(
            """
            SELECT rs.repo, rs.release_downloads, rs.stars
            FROM repo_snapshots rs
            INNER JOIN (
                SELECT repo, MAX(captured_at) AS max_ts
                FROM repo_snapshots
                WHERE captured_at <= ? AND visibility = 'public'
                GROUP BY repo
            ) latest ON rs.repo = latest.repo AND rs.captured_at = latest.max_ts
            """,
            (target_ts,),
        ).fetchall()

        clones_rows = conn.execute(
            """
            SELECT repo, COALESCE(SUM(count), 0)
            FROM daily_clones
            WHERE date <= ? AND repo NOT LIKE 'private/%'
            GROUP BY repo
            """,
            (target_date,),
        ).fetchall()

        views_rows = conn.execute(
            """
            SELECT repo, COALESCE(SUM(count), 0)
            FROM daily_views
            WHERE date <= ? AND repo NOT LIKE 'private/%'
            GROUP BY repo
            """,
            (target_date,),
        ).fetchall()
    finally:
        conn.close()

    repos_out: dict[str, dict[str, int]] = {}
    for repo, downloads, stars in snap_rows:
        repos_out[repo] = {
            "release_downloads": int(downloads or 0),
            "stars": int(stars or 0),
            "clones_tracked": 0,
            "views_tracked": 0,
        }
    for repo, clones in clones_rows:
        entry = repos_out.setdefault(
            repo,
            {"release_downloads": 0, "stars": 0, "clones_tracked": 0, "views_tracked": 0},
        )
        entry["clones_tracked"] = int(clones or 0)
    for repo, views in views_rows:
        entry = repos_out.setdefault(
            repo,
            {"release_downloads": 0, "stars": 0, "clones_tracked": 0, "views_tracked": 0},
        )
        entry["views_tracked"] = int(views or 0)

    return {
        "baseline_date": target_date if repos_out else None,
        "repos": repos_out,
    }


def load_tracked_traffic(
    db_path: Path, allowed_repos: set[str] | None = None
) -> dict[str, Any]:
    """Return cumulative tracked clones/views per repo and overall from SQLite."""
    clones_by_repo: dict[str, int] = {}
    views_by_repo: dict[str, int] = {}
    tracking_since: str | None = None

    if not db_path.exists():
        return {
            "clones_by_repo": clones_by_repo,
            "views_by_repo": views_by_repo,
            "clones_total": 0,
            "views_total": 0,
            "tracking_since": None,
        }

    conn = sqlite3.connect(db_path)
    try:
        for repo, total in conn.execute(
            "SELECT repo, COALESCE(SUM(count), 0) FROM daily_clones GROUP BY repo"
        ):
            if allowed_repos is None or repo in allowed_repos:
                clones_by_repo[repo] = int(total)

        for repo, total in conn.execute(
            "SELECT repo, COALESCE(SUM(count), 0) FROM daily_views GROUP BY repo"
        ):
            if allowed_repos is None or repo in allowed_repos:
                views_by_repo[repo] = int(total)

        dates: list[str] = []
        for tbl in ("daily_clones", "daily_views"):
            rows = conn.execute(
                f"SELECT repo, MIN(date) FROM {tbl} WHERE count > 0 GROUP BY repo"
            ).fetchall()
            for repo, min_date in rows:
                if min_date and (allowed_repos is None or repo in allowed_repos):
                    dates.append(min_date)
        if not dates:
            for tbl in ("daily_clones", "daily_views"):
                rows = conn.execute(
                    f"SELECT repo, MIN(date) FROM {tbl} GROUP BY repo"
                ).fetchall()
                for repo, min_date in rows:
                    if min_date and (allowed_repos is None or repo in allowed_repos):
                        dates.append(min_date)
        if dates:
            tracking_since = min(dates)
    finally:
        conn.close()

    return {
        "clones_by_repo": clones_by_repo,
        "views_by_repo": views_by_repo,
        "clones_total": sum(clones_by_repo.values()),
        "views_total": sum(views_by_repo.values()),
        "tracking_since": tracking_since,
    }


def collect_stats(
    *,
    token: str,
    org: str | None = None,
    include_collaborator: bool = False,
    public_only: bool = False,
    anonymize_private: bool = False,
    out_dir: Path,
    db_name: str = "github_stats.db",
    workers: int = 6,
    no_traffic: bool = False,
    write_json_csv: bool = True,
) -> tuple[dict[str, Any], Path]:
    client = GitHubClient(token)
    captured_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    affiliations = (
        ["OWNER", "COLLABORATOR", "ORGANIZATION_MEMBER"]
        if include_collaborator
        else ["OWNER"]
    )

    scope_label = "public repositories" if public_only else "repositories"
    print(f"Fetching {scope_label} & releases via GraphQL...", file=sys.stderr)
    account, raw_repos = fetch_all_repos_graphql(
        client, org, affiliations, public_only=public_only
    )
    print(f"Found {len(raw_repos)} {scope_label} for {account['login']}.", file=sys.stderr)

    traffic_by_repo: dict[str, dict[str, Any]] = {}
    if not no_traffic:
        eligible = [
            r["nameWithOwner"]
            for r in raw_repos
            if (r.get("viewerPermission") in PUSH_PERMISSIONS)
        ]
        print(
            f"Fetching 14-day traffic (clones, views, referrers, paths) for {len(eligible)} repos...",
            file=sys.stderr,
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            future_map = {
                pool.submit(fetch_repo_traffic, client, full_name): full_name
                for full_name in eligible
            }
            for fut in concurrent.futures.as_completed(future_map):
                full_name = future_map[fut]
                traffic_by_repo[full_name] = fut.result()

    loc_by_repo: dict[str, int | None] = {}
    all_repo_names = [r["nameWithOwner"] for r in raw_repos]
    print(
        f"Fetching cumulative LOC additions (/stats/code_frequency) for {len(all_repo_names)} repos...",
        file=sys.stderr,
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        future_map = {
            pool.submit(fetch_repo_loc_additions, client, full_name): full_name
            for full_name in all_repo_names
        }
        for fut in concurrent.futures.as_completed(future_map):
            full_name = future_map[fut]
            loc_by_repo[full_name] = fut.result()

    db_path = out_dir / db_name
    prev_loc = load_previous_loc(db_path)

    repos = [
        normalize_repo(
            client,
            node,
            traffic_by_repo.get(node["nameWithOwner"]),
            loc_additions=(
                loc_by_repo[node["nameWithOwner"]]
                if loc_by_repo.get(node["nameWithOwner"]) is not None
                else prev_loc.get(
                    _db_repo_key(
                        {"repo": node["nameWithOwner"], "is_private": bool(node["isPrivate"])},
                        anonymize_private,
                    ),
                    0,
                )
            ),
        )
        for node in raw_repos
    ]
    repos.sort(
        key=lambda r: (
            -r["release_downloads"],
            -r["clones_14d"],
            -r["views_14d"],
            -r["stars"],
            r["repo"],
        )
    )

    totals = {
        "repos_total": len(repos),
        "public_repos": sum(1 for r in repos if not r["is_private"]),
        "private_repos": sum(1 for r in repos if r["is_private"]),
        "archived_repos": sum(1 for r in repos if r["is_archived"]),
        "fork_repos": sum(1 for r in repos if r["is_fork"]),
        "size_kb": sum(r["size_kb"] for r in repos),
        "commits_total": sum(r["commits_total"] for r in repos),
        "loc_additions": sum(r["loc_additions"] for r in repos),
        "stars": sum(r["stars"] for r in repos),
        "forks": sum(r["forks"] for r in repos),
        "watchers": sum(r["watchers"] for r in repos),
        "open_issues": sum(r["open_issues"] for r in repos),
        "closed_issues": sum(r["closed_issues"] for r in repos),
        "open_prs": sum(r["open_prs"] for r in repos),
        "merged_prs": sum(r["merged_prs"] for r in repos),
        "discussions": sum(r["discussions"] for r in repos),
        "releases_count": sum(r["releases_count"] for r in repos),
        "release_downloads": sum(r["release_downloads"] for r in repos),
        "clones_14d": sum(r["clones_14d"] for r in repos),
        "unique_clones_14d": sum(r["unique_clones_14d"] for r in repos),
        "views_14d": sum(r["views_14d"] for r in repos),
        "unique_views_14d": sum(r["unique_views_14d"] for r in repos),
    }

    top_referrers = aggregate_referrers(repos)
    rate_limit, _ = client.rest_get_optional("/rate_limit")

    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / db_name
    persist_sqlite(
        db_path,
        captured_at,
        account,
        totals,
        repos,
        anonymize_private=anonymize_private,
    )

    allowed_repo_names = {_db_repo_key(r, anonymize_private) for r in repos}
    tracked = load_tracked_traffic(db_path, allowed_repos=allowed_repo_names)
    for r in repos:
        db_key = _db_repo_key(r, anonymize_private)
        r["clones_tracked"] = tracked["clones_by_repo"].get(db_key, r["clones_14d"])
        r["views_tracked"] = tracked["views_by_repo"].get(db_key, r["views_14d"])
    totals["clones_tracked"] = tracked["clones_total"]
    totals["views_tracked"] = tracked["views_total"]
    totals["tracking_since"] = tracked["tracking_since"]

    snapshot = {
        "captured_at": captured_at,
        "public_only": public_only,
        "account": account,
        "totals": totals,
        "top_referrers_14d": top_referrers,
        "rate_limit": (rate_limit or {}).get("resources", {}),
        "repositories": repos,
    }

    if write_json_csv:
        json_path = out_dir / "latest_stats.json"
        csv_path = out_dir / "latest_stats.csv"
        json_path.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
        write_csv(csv_path, repos)

    return snapshot, db_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch GitHub account downloads, clones, views, and repository stats."
    )
    parser.add_argument("--org", help="Fetch stats for a GitHub organization instead of the authenticated user.")
    parser.add_argument(
        "--include-collaborator",
        action="store_true",
        help="Include collaborator and organization-member repos in addition to owned repos.",
    )
    parser.add_argument(
        "--public-only",
        action="store_true",
        help="Only query and store public repositories (safe for public repos/profile READMEs).",
    )
    parser.add_argument("--token", help="GitHub personal access token (defaults to GITHUB_TOKEN or `gh auth token`).")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "data",
        help="Directory to write JSON, CSV, and SQLite outputs (default: ./data).",
    )
    parser.add_argument(
        "--db-name",
        default="github_stats.db",
        help="SQLite database filename inside --out-dir (default: github_stats.db).",
    )
    parser.add_argument("--workers", type=int, default=6, help="Concurrent workers for REST traffic calls (default: 6).")
    parser.add_argument("--no-traffic", action="store_true", help="Skip per-repo 14-day REST traffic queries.")
    parser.add_argument("--top", type=int, default=20, help="Number of top active repos to print (default: 20).")
    args = parser.parse_args()

    token = resolve_token(args.token)
    snapshot, db_path = collect_stats(
        token=token,
        org=args.org,
        include_collaborator=args.include_collaborator,
        public_only=args.public_only,
        out_dir=args.out_dir,
        db_name=args.db_name,
        workers=args.workers,
        no_traffic=args.no_traffic,
    )

    print_summary(
        snapshot["captured_at"],
        snapshot["account"],
        snapshot["totals"],
        snapshot["repositories"],
        snapshot["top_referrers_14d"],
        args.top,
    )
    print(f"\nSaved outputs:")
    print(f"  JSON:   {args.out_dir / 'latest_stats.json'}")
    print(f"  CSV:    {args.out_dir / 'latest_stats.csv'}")
    print(f"  SQLite: {db_path}")


if __name__ == "__main__":
    main()
