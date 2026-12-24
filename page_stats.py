"""Facebook Page Reels stats for the dashboard (Firestore stats/facebook).

Uses the Page token saved by connect-instagram.bat (the same one that posts the reels). Views, likes and
comments are fields on each reel and shares are a field on its post, so no insights permission is needed; reach and watch time would need
read_insights, which the token doesn't have.
"""
from __future__ import annotations


import ig_stats
from ig_stats import ApiError, Getter, InstagramError, InstagramAuthError, http_getter, load_token, now_iso
from yt_stats import episode_refs, local_day, match_items

REEL_FIELDS = ("id,post_id,description,created_time,permalink_url,picture,published,views,"
               "likes.summary(true).limit(0),comments.summary(true).limit(0)")


def is_set_up() -> bool:
    if not ig_stats.is_set_up():
        return False
    tok = load_token()
    return tok.get("mode") == "facebook" and bool(tok.get("page_id"))


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _total(edge) -> int | None:
    return _int(((edge or {}).get("summary") or {}).get("total_count"))


def fetch_page(get: Getter, page: str) -> dict:
    p = get(page, {"fields": "id,name,username,picture{url},followers_count,fan_count"})
    return {
        "id": str(p.get("id")),
        "title": p.get("name", ""),
        "handle": f"@{p['username']}" if p.get("username") else None,
        "thumb": ((p.get("picture") or {}).get("data") or {}).get("url"),
        "subscribers": _int(p.get("followers_count")) if p.get("followers_count") is not None else _int(p.get("fan_count")),
    }


def fetch_reels(get: Getter, page: str, limit: int = 200) -> list[dict]:
    """Published reels on the Page, newest first (scheduled ones aren't listed until they go live)."""
    items: list[dict] = []
    data = get(f"{page}/video_reels", {"fields": REEL_FIELDS, "limit": 50})
    while True:
        items += data.get("data") or []
        nxt = (data.get("paging") or {}).get("next")
        if not nxt or len(items) >= limit:
            break
        data = get(nxt, {})
    items = [r for r in items if r.get("published", True)][:limit]
    seen = {r["id"] for r in items}
    data = get(f"{page}/videos", {"fields": REEL_FIELDS, "limit": 50})
    while True:  # the 2-minute clips are Page videos, not reels
        items += [r for r in data.get("data") or [] if r["id"] not in seen and r.get("published", True)]
        nxt = (data.get("paging") or {}).get("next")
        if not nxt or len(items) >= limit:
            break
        data = get(nxt, {})
    items.sort(key=lambda r: r.get("created_time") or "", reverse=True)
    return items[:limit]


def fetch_shares(get: Getter, page: str, limit: int = 400) -> dict[str, int]:
    """Shares per post, keyed by the post id without the page part. Facebook leaves the field out when there are none.
    Extra numbers only: if Facebook refuses, the rest of the stats still go through (shares then show as unknown)."""
    out: dict[str, int] = {}
    try:
        data = get(f"{page}/published_posts", {"fields": "id,shares", "limit": 100})
        while True:
            for p in data.get("data") or []:
                out[str(p["id"]).split("_")[-1]] = _int((p.get("shares") or {}).get("count")) or 0
            nxt = (data.get("paging") or {}).get("next")
            if not nxt or len(out) >= limit:
                break
            data = get(nxt, {})
    except InstagramAuthError:
        raise
    except (InstagramError, ApiError) as e:
        print(f"Facebook shares: {e}")
    return out


def match_page_reels(reels: list[dict], episodes: list[dict]) -> dict[str, str]:
    """A reel this system posted (its id), the caption we suggested, the title, then the plan date."""
    def same(expected: str, got: str) -> bool:
        head = expected[:40]
        return len(head) >= 15 and got.startswith(head)

    return match_items(reels, episodes, pin_key="fbVideoId", pin_of=lambda r: r.get("id"),
                       text_of=lambda r: r.get("description"), same=same, expected_key="igCaption",
                       date_of=lambda r: local_day(r.get("created_time")))


def build_stats(page: dict, reels: list[dict], matches: dict[str, str], *, now: str,
                shares: dict[str, int] | None = None) -> dict:
    rows = []
    for r in reels:
        text = (r.get("description") or "").strip()
        rows.append({
            "id": r["id"],
            "title": text.splitlines()[0][:90] if text else "Reel",
            "url": r.get("permalink_url") and (r["permalink_url"] if r["permalink_url"].startswith("http")
                                               else f"https://www.facebook.com{r['permalink_url']}"),
            "publishedAt": r.get("created_time"),
            "privacy": "public",
            "thumb": r.get("picture"),
            "episode": matches.get(r["id"]),
            "views": _int(r.get("views")),
            "likes": _total(r.get("likes")),
            "comments": _total(r.get("comments")),
            "shares": (shares or {}).get(str(r.get("post_id") or "").split("_")[-1]),
        })
    rows.sort(key=lambda x: x.get("publishedAt") or "", reverse=True)
    views = [x["views"] for x in rows if x.get("views") is not None]
    return {
        "updatedAt": now,
        "platform": "facebook",
        "channel": {**page, "views": sum(views) if views else None, "videos": len(rows)},
        "videos": rows,
        "daily": [],
        "views7": None,
        "error": None,
        "needsLogin": False,
    }


def refresh(db, episodes_root, *, get: Getter | None = None, page: str | None = None,
            refs: list[dict] | None = None) -> dict:
    """Fetch the Page's reels and write Firestore stats/facebook. On failure the old numbers stay, with the error."""
    ref = db.collection("ton_stats").document("facebook")
    try:
        if get is None:
            tok = load_token()
            page = tok["page_id"]
            get = http_getter(tok["access_token"], ig_stats.FB_API)
        info = fetch_page(get, page)
        reels = fetch_reels(get, page)
        episodes = refs if refs is not None else episode_refs(episodes_root)
        doc = build_stats(info, reels, match_page_reels(reels, episodes), now=now_iso(),
                          shares=fetch_shares(get, page))
        ref.set(doc)
        return doc
    except (InstagramError, ApiError) as e:
        ref.set({"platform": "facebook", "error": str(e), "needsLogin": isinstance(e, InstagramAuthError),
                 "errorAt": now_iso()}, merge=True)
        raise


def summary(doc: dict) -> str:
    c = doc.get("channel") or {}
    vids = doc.get("videos") or []
    matched = sum(1 for v in vids if v.get("episode"))
    return (f"Facebook {c.get('title', '')}: {c.get('subscribers') or 0} followers, {len(vids)} reels "
            f"({matched} matched to episodes), {c.get('views') or 0} views")
