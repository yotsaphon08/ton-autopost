"""End-of-day numbers for the dashboard's daily tab (Firestore ton_stats/history-YYYY-MM).

The platforms only tell us running totals, or daily numbers days late. So every stats refresh also writes the current
totals under today's Thai date; the last refresh of the day is what stays. What a day brought in is that day's totals
minus the day before's, which the page works out itself.

    days: {"2026-12-24": {"youtube": {views, likes, comments, shares, saves, reposts, followers, clips: {ep01: views}, at}, ...}}
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

THAI = timezone(timedelta(hours=7))
METRICS = ("views", "likes", "comments", "shares", "saves", "reposts")


def totals(doc: dict) -> dict:
    """Sums over the public clips that belong to an episode. A number the platform hasn't given stays None, never 0."""
    clips = [v for v in doc.get("videos") or [] if v.get("episode") and v.get("privacy") != "private"]
    out: dict = {}
    for m in METRICS:
        known = [v[m] for v in clips if v.get(m) is not None]
        out[m] = sum(known) if known else None
    out["followers"] = (doc.get("channel") or {}).get("subscribers")
    views: dict[str, int] = {}
    for v in clips:
        views[v["episode"]] = views.get(v["episode"], 0) + (v.get("views") or 0)
    out["clips"] = views
    return out


def record(db, docs: dict[str, dict], now: datetime | None = None) -> str | None:
    """docs: platform -> what its refresh just wrote. A platform that failed this time keeps its earlier numbers."""
    if not docs:
        return None
    now = (now or datetime.now(THAI)).astimezone(THAI)
    day = now.date().isoformat()
    entry = {name: {**totals(doc), "at": now.isoformat(timespec="seconds")} for name, doc in docs.items()}
    db.collection("ton_stats").document(f"history-{day[:7]}").set({"days": {day: entry}}, merge=True)
    return day
