#!/usr/bin/env python3
"""Render a weekly clones and release downloads trend chart as a self-contained SVG.

Aggregates daily clone rows and account download snapshots in the stats SQLite
DB (public_stats.db) into ISO weeks (Monday start) and draws a two-panel bar
chart — one panel for weekly clones, one for cumulative release downloads —
using only the Python standard library. The output SVG is committed next to the
DB and embedded in the profile README, so GitHub renders it inline. Styling
adapts to GitHub's dark mode via a prefers-color-scheme media query.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path
from typing import Any

CLONES_COLOR = "#3D434E"     # Icon charcoal-slate
DOWNLOADS_COLOR = "#FF5A43"  # Icon coral-red bookmark

STYLE = """<style>
  text { fill: #7A7872; font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'Segoe UI', Helvetica, Arial, sans-serif; }
  .title { fill: #2F333B; }
  .grid { stroke: #D8D5CE; stroke-width: 1; }
</style>"""

THEME_DEFS = """<defs>
  <linearGradient id="slateBg" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%" stop-color="#616571"/>
    <stop offset="100%" stop-color="#2B2F37"/>
  </linearGradient>
  <linearGradient id="bookmarkGrad" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%" stop-color="#FF5E47"/>
    <stop offset="100%" stop-color="#FF4C36"/>
  </linearGradient>
  <filter id="paperShadow" x="-4%" y="-6%" width="108%" height="116%">
    <feDropShadow dx="0" dy="6" stdDeviation="7" flood-color="#000000" flood-opacity="0.32"/>
  </filter>
</defs>"""


def _week_start(day: dt.date) -> dt.date:
    """Return the Monday of the ISO week containing `day`."""
    return day - dt.timedelta(days=day.weekday())


def load_weekly_series(
    db_path: Path, max_weeks: int = 12
) -> tuple[list[dict[str, Any]], Any, Any]:
    """Aggregate daily clone rows and download snapshots into weekly buckets.

    Returns (weeks, first_data_date, last_data_date). Weeks with no data
    between the first and last observed weeks are filled with zeros, and only
    the last `max_weeks` are kept.
    """
    if not db_path.exists():
        return [], None, None

    weekly: dict[dt.date, dict[str, int]] = {}
    all_days: list[dt.date] = []
    conn = sqlite3.connect(db_path)
    try:
        for day, total in conn.execute(
            "SELECT date, SUM(count) FROM daily_clones GROUP BY date"
        ):
            d = dt.date.fromisoformat(day)
            all_days.append(d)
            ws = _week_start(d)
            bucket = weekly.setdefault(ws, {"clones": 0, "downloads": 0})
            bucket["clones"] += int(total or 0)

        for captured_at, downloads in conn.execute(
            "SELECT captured_at, COALESCE(release_downloads, 0) FROM account_snapshots ORDER BY captured_at ASC"
        ):
            d = dt.date.fromisoformat(captured_at[:10])
            all_days.append(d)
            ws = _week_start(d)
            bucket = weekly.setdefault(ws, {"clones": 0, "downloads": 0})
            bucket["downloads"] = int(downloads or 0)
    finally:
        conn.close()

    if not weekly:
        return [], None, None

    first_day, last_day = min(all_days), max(all_days)
    ordered: list[dict[str, Any]] = []
    cursor = _week_start(first_day)
    while cursor <= _week_start(last_day):
        entry = weekly.get(cursor)
        ordered.append(
            {
                "week_start": cursor,
                "clones": entry["clones"] if entry else 0,
                "downloads": entry["downloads"] if entry else 0,
            }
        )
        cursor += dt.timedelta(days=7)

    return ordered[-max(1, max_weeks):], first_day, last_day


def _nice_max(value: int) -> int:
    """Pick a rounded-up axis maximum so gridline halves stay tidy."""
    if value <= 0:
        return 10
    for candidate in (5, 10, 20, 25, 50, 100, 150, 200, 250, 300, 400, 500,
                      750, 1000, 1500, 2000, 2500, 3000, 4000, 5000, 7500, 10000):
        if candidate >= value * 1.08:
            return candidate
    return int(value * 1.2)


def _fmt(value: float) -> str:
    if value >= 1 or value == 0:
        return f"{int(value):,}"
    return f"{value:.1f}"


def _draw_panel(
    parts: list[str],
    *,
    x0: float,
    x1: float,
    title: str,
    weeks: list[dict[str, Any]],
    metric: str,
    color: str,
    plot_top: float,
    plot_bottom: float,
    show_every_label: bool,
    label_fn,
) -> None:
    plot_h = plot_bottom - plot_top
    ymax = _nice_max(max(w[metric] for w in weeks))

    parts.append(
        f'<text class="title" x="{x0:.0f}" y="{plot_top - 12:.0f}" '
        f'font-size="11" font-weight="600">{title}</text>'
    )

    for frac in (0.0, 0.5, 1.0):
        y = plot_bottom - frac * plot_h
        parts.append(
            f'<line class="grid" x1="{x0:.0f}" y1="{y:.1f}" x2="{x1:.0f}" y2="{y:.1f}"/>'
        )
        parts.append(
            f'<text x="{x0 - 6:.0f}" y="{y + 3:.1f}" font-size="9" '
            f'text-anchor="end">{_fmt(ymax * frac)}</text>'
        )

    n = len(weeks)
    slot = (x1 - x0) / n
    bar_w = max(3.0, min(slot * 0.36, 16.0))
    show_values = show_every_label or n <= 8

    for i, week in enumerate(weeks):
        value = week[metric]
        cx = x0 + slot * (i + 0.5)
        if value > 0:
            bar_h = max(1.0, value / ymax * plot_h)
            parts.append(
                f'<rect x="{cx - bar_w / 2:.1f}" y="{plot_bottom - bar_h:.1f}" '
                f'width="{bar_w:.1f}" height="{bar_h:.1f}" rx="1.5" fill="{color}"/>'
            )
        if show_values and value > 0:
            parts.append(
                f'<text x="{cx:.1f}" y="{plot_bottom - max(1.0, value / ymax * plot_h) - 3:.1f}" '
                f'font-size="7.5" text-anchor="middle">{value:,}</text>'
            )
        if show_every_label or i % 2 == 1 or i == n - 1:
            parts.append(
                f'<text x="{cx:.1f}" y="{plot_bottom + 14:.0f}" font-size="8" '
                f'text-anchor="middle">{label_fn(week)}</text>'
            )


def generate_chart(db_path: Path, out_path: Path, weeks: int = 12) -> Path | None:
    """Generate the trend SVG. Returns the output path, or None if no data."""
    series, first_day, last_day = load_weekly_series(db_path, max_weeks=weeks)
    if not series:
        return None

    width, height = 780.0, 294.0
    pad_x, pad_y = 18.0, 14.0
    left, right, gap = 64.0, 38.0, 36.0
    plot_top, plot_bottom = 86.0, 236.0
    panel_w = (width - left - right - gap) / 2
    p1_x0, p1_x1 = left, left + panel_w
    p2_x0, p2_x1 = left + panel_w + gap, width - right

    def week_label(week: dict[str, Any]) -> str:
        start: dt.date = week["week_start"]
        end = start + dt.timedelta(days=6)
        partial = start < first_day or end > last_day
        return start.strftime("%m-%d") + ("*" if partial else "")

    parts: list[str] = []
    for x0, x1, title, metric, color in (
        (p1_x0, p1_x1, "Clones per week", "clones", CLONES_COLOR),
        (p2_x0, p2_x1, "Release downloads (cumulative)", "downloads", DOWNLOADS_COLOR),
    ):
        _draw_panel(
            parts,
            x0=x0,
            x1=x1,
            title=title,
            weeks=series,
            metric=metric,
            color=color,
            plot_top=plot_top,
            plot_bottom=plot_bottom,
            show_every_label=len(series) <= 12,
            label_fn=week_label,
        )

    partial_footnote = (
        '<text font-size="8" x="%.0f" y="%.0f">* partial weeks at tracking boundaries · '
        "totals include all tracked repos</text>" % (left, height - 26)
    )

    card_w = width - 2 * pad_x
    card_h = height - 2 * pad_y
    ribbon_x = width - pad_x - 36.0
    ribbon_y = pad_y
    frame_and_paper = [
        f'<rect x="1" y="1" width="{width - 2:.0f}" height="{height - 2:.0f}" rx="18" '
        f'fill="url(#slateBg)" stroke="#8A8E99" stroke-opacity="0.45" stroke-width="1.5"/>',
        f'<rect x="{pad_x:.0f}" y="{pad_y:.0f}" width="{card_w:.0f}" height="{card_h:.0f}" '
        f'rx="12" fill="#FCFBF7" filter="url(#paperShadow)"/>',
        f'<path d="M {ribbon_x:.0f} {ribbon_y:.0f} H {ribbon_x + 18:.0f} V {ribbon_y + 28:.0f} '
        f'L {ribbon_x + 9:.0f} {ribbon_y + 21:.0f} L {ribbon_x:.0f} {ribbon_y + 28:.0f} Z" '
        f'fill="url(#bookmarkGrad)"/>',
    ]

    svg = "\n".join(
        [
            '<svg xmlns="http://www.w3.org/2000/svg" width="{:.0f}" height="{:.0f}" '
            'role="img" aria-labelledby="chartTitle chartDesc">'.format(width, height),
            '<title id="chartTitle">Weekly clones and release downloads</title>',
            '<desc id="chartDesc">Bar charts of weekly git clones and cumulative release downloads '
            "across tracked repositories, aggregated Monday-start ISO weeks.</desc>",
            THEME_DEFS,
            STYLE,
            *frame_and_paper,
            f'<text class="title" x="{left:.0f}" y="42" font-size="13" '
            f'font-weight="600">Weekly clones &amp; downloads</text>',
            f'<text x="{ribbon_x - 10:.0f}" y="42" font-size="9" text-anchor="end">'
            f"as of {last_day.isoformat()} · tracked since {first_day.isoformat()}</text>",
            *parts,
            partial_footnote,
            "</svg>",
        ]
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(svg, encoding="utf-8")
    return out_path


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path, help="Path to the stats SQLite DB.")
    parser.add_argument("out", type=Path, help="Output SVG path.")
    parser.add_argument("--weeks", type=int, default=12, help="Weeks to display (default: 12).")
    args = parser.parse_args()

    result = generate_chart(args.db, args.out, weeks=args.weeks)
    print(result if result else "No data in DB; nothing generated.")
