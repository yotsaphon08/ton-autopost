"""Instagram numbers for the dashboard's สถิติ (stats) tab.

    python fb.py instagram-login   # once: paste the token from the Meta App Dashboard (connect-instagram.bat)
    python fb.py stats             # fetch now -> Firestore stats/instagram (the worker also does this every few hours)

Reads the channel's own professional (Creator/Business) account: followers, and per reel views, reach, likes,
comments, saves, shares and average watch time (Meta: data can be up to 48 hours late), plus accounts reached
per day for the chart. Two kinds of token work:

  Facebook Page token  (the setup we use) the Instagram account is linked to a Facebook Page; you paste a user
                       token from Graph API Explorer plus the app's ID and secret once, and this module turns it
                       into a Page token that doesn't expire. Calls go to graph.facebook.com/<instagram id>/...
  Instagram Login      (token starting with IG, from "API setup with Instagram business login") calls
                       graph.instagram.com/me/...; it lasts 60 days and is renewed every few days by the worker.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from yt_stats import SECRETS, YouTubeError, _int, _num, episode_refs, local_day, match_items, now_iso

API = "https://graph.instagram.com/v27.0"
FB_API = "https://graph.facebook.com/v27.0"
TOKEN_DAYS = 60
RENEW_AFTER = timedelta(days=5)  # Meta allows a renewal once a token is 24 h old
MEDIA_FIELDS = [
    "id,caption,media_type,media_product_type,permalink,thumbnail_url,timestamp,like_count,comments_count",
    "id,caption,media_type,permalink,thumbnail_url,timestamp,like_count,comments_count",
    "id,media_type,permalink,timestamp",
]
REEL_METRICS = ["views", "reach", "likes", "comments", "saved", "shares", "reposts", "total_interactions", "ig_reels_avg_watch_time"]
# Only exist for reels shared to the linked Facebook Page; Meta refuses them for the rest, so they're asked separately.
FACEBOOK_METRICS = ["facebook_views", "crossposted_views"]
DAILY_DAYS = 28

Getter = Callable[[str, dict], dict]


class InstagramError(YouTubeError):
    pass


class InstagramAuthError(InstagramError):
    """No token yet, or Meta says it is invalid/expired (error code 190)."""


class ApiError(InstagramError):
    def __init__(self, status: int, code, message: str):
        super().__init__(f"Instagram API {status} (code {code}): {message}")
        self.status, self.code = status, code


# --- Token ----------------------------------------------------------------------
def token_path() -> Path:
    return Path(os.environ.get("INSTAGRAM_TOKEN") or SECRETS / "ton-instagram-token.json")


def is_set_up() -> bool:
    return token_path().exists()


def load_token() -> dict:
    path = token_path()
    if not path.exists():
        raise InstagramAuthError("Instagram isn't connected on this PC yet: double-click connect-instagram.bat")
    return json.loads(path.read_text(encoding="utf-8"))


def save_token(tok: dict) -> None:
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(tok, indent=2), encoding="utf-8")


def http_getter(access_token: str, base: str = API) -> Getter:
    import requests

    def get(path: str, params: dict) -> dict:
        url = path if path.startswith("http") else f"{base}/{path.lstrip('/')}"
        if "access_token=" not in url:  # paging "next" links already carry it; an explicit one in params wins
            params = {"access_token": access_token, **params}
        r = requests.get(url, params=params, timeout=30)
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400 or "error" in body:
            err = body.get("error") or {}
            msg = err.get("message") or r.text[:300]
            if err.get("code") == 190 or r.status_code == 401:
                raise InstagramAuthError(f"The Instagram token expired or was revoked: make a new one and "
                                         f"double-click connect-instagram.bat ({msg[:160]})")
            raise ApiError(r.status_code, err.get("code"), msg[:300])
        return body

    return get


def fetch_account(get: Getter, who: str = "me") -> dict:
    fields = ("user_id,username,name,account_type,profile_picture_url,followers_count,media_count" if who == "me"
              else "id,username,name,profile_picture_url,followers_count,media_count")
    me = get(who, {"fields": fields})
    return {
        "id": str(me.get("user_id") or me.get("id")),
        "title": me.get("name") or me.get("username", ""),
        "handle": f"@{me['username']}" if me.get("username") else None,
        "thumb": me.get("profile_picture_url"),
        "subscribers": _int(me.get("followers_count")),
        "videos": _int(me.get("media_count")),
        "accountType": me.get("account_type"),
    }


def login(token: str, *, get: Getter | None = None, now: datetime | None = None) -> dict:
    """Check a pasted token against Meta and save it; returns the account."""
    token = token.strip().strip('"')
    if len(token) < 50 or " " in token:
        raise InstagramError("That doesn't look like an access token (copy the whole long text starting with IG…)")
    account = fetch_account(get or http_getter(token))
    if account.get("accountType") not in (None, "BUSINESS", "MEDIA_CREATOR", "Business", "Media_Creator"):
        raise InstagramError(f"{account.get('handle')} is a {account.get('accountType')} account: switch it to a "
                             "Creator (professional) account in the Instagram app first")
    now = now or datetime.now(timezone.utc)
    save_token({"access_token": token, "user_id": account["id"], "username": account.get("handle"),
                "renewed_at": now.isoformat(timespec="seconds"),
                "expires_at": (now + timedelta(days=TOKEN_DAYS)).isoformat(timespec="seconds")})
    return account


def login_facebook(user_token: str, app_id: str, app_secret: str, *, get: Getter | None = None,
                   now: datetime | None = None, page_hint: str | None = None) -> dict:
    """Graph API Explorer user token -> 60-day user token -> the Page token of the Page that has the Instagram
    account linked (Page tokens made from a 60-day user token don't expire). The app secret is used once, not saved."""
    user_token, app_id, app_secret = user_token.strip().strip('"'), app_id.strip(), app_secret.strip()
    if len(user_token) < 50 or " " in user_token:
        raise InstagramError("That doesn't look like an access token (copy the whole long text starting with EAA...)")
    if not app_id.isdigit() or len(app_secret) < 20:
        raise InstagramError("App ID is a number and App secret a long code: both are on the app's "
                             "App settings > Basic page in Meta for Developers")
    get = get or http_getter(user_token, FB_API)
    long = get("oauth/access_token", {"grant_type": "fb_exchange_token", "client_id": app_id,
                                      "client_secret": app_secret, "fb_exchange_token": user_token})
    long_token = long.get("access_token")
    if not long_token:
        raise InstagramError("Meta didn't return a long-lived token: check the App ID and App secret")
    pages = get("me/accounts", {"fields": "id,name,access_token,instagram_business_account{id,username}",
                                "access_token": long_token}).get("data") or []
    linked = [p for p in pages if p.get("instagram_business_account")]
    grants = {}
    if not linked:  # Facebook Login for Business often leaves /me/accounts empty: use the token's own grants
        grants = _granted_targets(get, long_token, app_id, app_secret)
        for page_id in grants.get("pages", []):
            try:
                p = get(page_id, {"fields": "id,name,access_token,instagram_business_account{id,username}",
                                  "access_token": long_token})
            except InstagramError:
                continue
            if p.get("instagram_business_account") and p.get("access_token"):
                linked.append(p)
    now = now or datetime.now(timezone.utc)
    if page_hint and linked:  # several Pages share the Meta app: take the one this series posts to
        hit = [p for p in linked if page_hint in (p.get("name") or "")
               or page_hint == (p["instagram_business_account"].get("username") or "").lower()]
        if not hit:
            raise InstagramError(f"none of the Pages with Instagram linked is named like {page_hint!r}: "
                                 + ", ".join(p.get("name") or p["id"] for p in linked))
        linked = hit
    if linked:
        page = linked[0]
        ig_id, token, expires, page_id, page_name = (page["instagram_business_account"]["id"], page["access_token"],
                                                     None, page["id"], page.get("name"))
    elif grants.get("instagram"):  # the Page itself isn't reachable: the 60-day user token still reads Instagram
        ig_id, token, page_id, page_name = grants["instagram"][0], long_token, None, None
        expires = (now + timedelta(seconds=int(long.get("expires_in") or TOKEN_DAYS * 86400))).isoformat(timespec="seconds")
    else:
        raise InstagramError(_why_no_page(get, long_token, pages))
    account = fetch_account(lambda path, params: get(path, {**params, "access_token": token}), ig_id)
    save_token({"mode": "facebook", "access_token": token, "ig_user_id": ig_id, "page_id": page_id,
                "page_name": page_name, "username": account.get("handle"),
                "renewed_at": now.isoformat(timespec="seconds"), "expires_at": expires})
    return {**account, "page": page_name, "expiresAt": expires}


def _granted_targets(get: Getter, user_token: str, app_id: str, app_secret: str) -> dict[str, list[str]]:
    """Page and Instagram account ids the person ticked when making the token (from /debug_token)."""
    try:
        data = get("debug_token", {"input_token": user_token, "access_token": f"{app_id}|{app_secret}"}).get("data") or {}
    except InstagramError:
        return {}
    pages, instagram = [], []
    for s in data.get("granular_scopes") or []:
        ids = [str(t) for t in s.get("target_ids") or []]
        if s.get("scope") in ("pages_show_list", "pages_read_engagement"):
            pages += [i for i in ids if i not in pages]
        elif s.get("scope") in ("instagram_basic", "instagram_manage_insights"):
            instagram += [i for i in ids if i not in instagram]
    return {"pages": pages, "instagram": instagram}


NEEDED_PERMISSIONS = ("pages_show_list", "pages_read_engagement", "instagram_basic", "instagram_manage_insights")


def _why_no_page(get: Getter, user_token: str, pages: list[dict]) -> str:
    """Spell out which of the usual causes it is, from the token's own permission list."""
    try:
        perms = get("me/permissions", {"access_token": user_token}).get("data") or []
    except InstagramError:
        perms = []
    granted = {p.get("permission") for p in perms if p.get("status") == "granted"}
    missing = [p for p in NEEDED_PERMISSIONS if perms and p not in granted]
    if missing:
        return (f"The token is missing these permissions: {', '.join(missing)}. In Graph API Explorer add them under "
                "Permissions, press Generate Access Token again and allow them")
    if pages:
        names = ", ".join(p.get("name", "?") for p in pages)
        return (f"The token can see the Page(s) {names}, but none has an Instagram account linked. In the Instagram app: "
                "Edit profile > Page > connect it to the Pip & Waddle Kids Page, then run this again")
    return ("The token can't see any Facebook Page. Either the Page doesn't exist yet, or no Page was ticked when the "
            "token was made. In Graph API Explorer press Generate Access Token again; in the window that opens choose "
            "'Edit access' / 'Opt in to all current and future Pages', tick Pip & Waddle Kids and @pipandwaddle.kids, "
            "then copy the new token")


def renew_if_due(tok: dict, *, get: Getter | None = None, now: datetime | None = None) -> dict:
    """Swap the token for a fresh 60-day one every few days, so it never runs out while the worker runs."""
    if tok.get("mode") == "facebook":
        return tok  # Page tokens don't expire
    now = now or datetime.now(timezone.utc)
    renewed = datetime.fromisoformat(tok.get("renewed_at") or "2000-01-01T00:00:00+00:00")
    if now - renewed < RENEW_AFTER:
        return tok
    get = get or http_getter(tok["access_token"])
    data = get("https://graph.instagram.com/refresh_access_token", {"grant_type": "ig_refresh_token"})
    if not data.get("access_token"):
        return tok
    tok = {**tok, "access_token": data["access_token"], "renewed_at": now.isoformat(timespec="seconds"),
           "expires_at": (now + timedelta(seconds=int(data.get("expires_in") or TOKEN_DAYS * 86400))).isoformat(timespec="seconds")}
    save_token(tok)
    return tok


# --- Fetching ---------------------------------------------------------------------
def fetch_media(get: Getter, limit: int = 200, who: str = "me") -> list[dict]:
    """Videos (reels) on the account, newest first. Falls back to fewer fields if Meta refuses some."""
    last: ApiError | None = None
    for fields in MEDIA_FIELDS:
        try:
            items: list[dict] = []
            data = get(f"{who}/media", {"fields": fields, "limit": 50})
            while True:
                items += data.get("data") or []
                nxt = (data.get("paging") or {}).get("next")
                if not nxt or len(items) >= limit:
                    break
                data = get(nxt, {})
            break
        except ApiError as e:
            last = e
    else:
        assert last is not None
        raise last
    reels = [m for m in items if m.get("media_type") == "VIDEO" and m.get("media_product_type") in (None, "REELS")]
    return reels[:limit]


def _metric_value(item: dict):
    values = item.get("values") or []
    if values:
        return values[0].get("value")
    return (item.get("total_value") or {}).get("value")


def fetch_reel_insights(get: Getter, media_id: str) -> dict:
    """Lifetime numbers for one reel. If Meta refuses the whole list, ask one metric at a time and skip failures."""
    try:
        data = get(f"{media_id}/insights", {"metric": ",".join(REEL_METRICS)})
        out = {i["name"]: _metric_value(i) for i in data.get("data") or []}
    except ApiError:
        out = {}
        for m in REEL_METRICS:
            try:
                data = get(f"{media_id}/insights", {"metric": m})
                out.update({i["name"]: _metric_value(i) for i in data.get("data") or []})
            except ApiError:
                continue
    for m in FACEBOOK_METRICS:  # views of the copy on the Facebook Page; the first one Meta answers is enough
        try:
            data = get(f"{media_id}/insights", {"metric": m})
        except ApiError:
            continue
        value = next((_metric_value(i) for i in data.get("data") or []), None)
        if value is not None:
            out["facebook_views"] = value
            break
    return out


def _unix(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def fetch_daily_reach(get: Getter, today: date, who: str = "me") -> list[dict]:
    data = get(f"{who}/insights", {"metric": "reach", "period": "day", "metric_type": "time_series",
                               "since": _unix(today - timedelta(days=DAILY_DAYS)), "until": _unix(today)})
    days = []
    for item in data.get("data") or []:
        for v in item.get("values") or []:
            # Despite its name, end_time (08:00 UTC = midnight in California) is when that day STARTS:
            # checked on 2026-11-28, a reel posted at 16:31 UTC on the 25th showed up under end_time 25th 08:00.
            start = datetime.fromisoformat(v["end_time"].replace("+0000", "+00:00"))
            days.append({"date": start.date().isoformat(), "views": _int(v.get("value")) or 0})
    return sorted(days, key=lambda d: d["date"])


def fetch_views_7d(get: Getter, today: date, who: str = "me") -> int | None:
    data = get(f"{who}/insights", {"metric": "views", "period": "day", "metric_type": "total_value",
                               "since": _unix(today - timedelta(days=7)), "until": _unix(today)})
    return next((_int(_metric_value(i)) for i in data.get("data") or []), None)


# --- What the dashboard reads -------------------------------------------------------
def avg_watch_seconds(value) -> float | None:
    """Meta doesn't state the unit of ig_reels_avg_watch_time; it comes in milliseconds in practice.
    A reel is under a minute, so anything above 100 must be milliseconds."""
    v = _num(value, 3)
    if v is None:
        return None
    return round(v / 1000, 1) if v > 100 else round(v, 1)


def shortcode(permalink: str | None) -> str | None:
    from yt_stats import IG_SHORTCODE_RE

    m = IG_SHORTCODE_RE.search(permalink or "")
    return m.group(1) if m else None


def match_reels(reels: list[dict], episodes: list[dict]) -> dict[str, str]:
    """A pinned "reels": {"url": ...}, then the caption we suggested (first 40 letters), the title, the plan date."""
    def same(expected: str, got: str) -> bool:
        head = expected[:40]
        return len(head) >= 15 and got.startswith(head)

    return match_items(reels, episodes, pin_key="igShortcode", pin_of=lambda r: shortcode(r.get("permalink")),
                       text_of=lambda r: r.get("caption"), same=same, expected_key="igCaption",
                       date_of=lambda r: local_day(r.get("timestamp")))


def build_stats(account: dict, reels: list[dict], insights: dict[str, dict], daily: list[dict],
                matches: dict[str, str], *, now: str, views7: int | None = None, analytics_error: str | None = None,
                token_expires: str | None = None) -> dict:
    rows = []
    for r in reels:
        ins = insights.get(r["id"]) or {}
        caption = (r.get("caption") or "").strip()
        rows.append({
            "id": r["id"],
            "title": caption.splitlines()[0][:90] if caption else "Reel",
            "url": r.get("permalink"),
            "publishedAt": r.get("timestamp"),
            "privacy": "public",
            "thumb": r.get("thumbnail_url"),
            "episode": matches.get(r["id"]),
            "views": _int(ins.get("views")),
            "reach": _int(ins.get("reach")),
            "likes": _int(ins.get("likes")) if ins.get("likes") is not None else _int(r.get("like_count")),
            "comments": _int(ins.get("comments")) if ins.get("comments") is not None else _int(r.get("comments_count")),
            "saves": _int(ins.get("saved")),
            "shares": _int(ins.get("shares")),
            "reposts": _int(ins.get("reposts")),
            "avgWatchSec": avg_watch_seconds(ins.get("ig_reels_avg_watch_time")),
            "fbViews": _int(ins.get("facebook_views")),
        })
    rows.sort(key=lambda x: x.get("publishedAt") or "", reverse=True)
    total = sum(x["views"] for x in rows if x.get("views") is not None) if any(x.get("views") is not None for x in rows) else None
    fb_total = sum(x["fbViews"] for x in rows if x.get("fbViews") is not None) if any(x.get("fbViews") is not None for x in rows) else None
    return {
        "updatedAt": now,
        "platform": "instagram",
        "channel": {**{k: v for k, v in account.items() if k != "accountType"}, "views": total, "fbViews": fb_total},
        "videos": rows,
        "daily": daily,
        "dailyMetric": "reach",
        "views7": views7,
        "analyticsThrough": daily[-1]["date"] if daily else None,
        "analyticsError": analytics_error,
        "tokenExpiresAt": token_expires,
        "error": None,
        "needsLogin": False,
    }


def refresh(db, episodes_root: Path | None, *, get: Getter | None = None, today: date | None = None,
            who: str = "me", refs: list[dict] | None = None) -> dict:
    """Fetch everything and write Firestore stats/instagram. On failure the old numbers stay, with the error."""
    ref = db.collection("ton_stats").document("instagram")
    try:
        tok = None
        if get is None:
            tok = renew_if_due(load_token())
            facebook = tok.get("mode") == "facebook"
            who = tok["ig_user_id"] if facebook else "me"
            get = http_getter(tok["access_token"], FB_API if facebook else API)
        account = fetch_account(get, who)
        reels = fetch_media(get, who=who)
        insights = {r["id"]: fetch_reel_insights(get, r["id"]) for r in reels}
        today = today or date.today()
        daily, views7, analytics_error = [], None, None
        try:  # account-level insights are a bonus: the per-reel numbers are shown even if these fail
            daily = fetch_daily_reach(get, today, who)
            views7 = fetch_views_7d(get, today, who)
        except ApiError as e:
            analytics_error = str(e)
        doc = build_stats(account, reels, insights, daily, match_reels(reels, refs if refs is not None else episode_refs(episodes_root)),
                          now=now_iso(), views7=views7, analytics_error=analytics_error,
                          token_expires=tok.get("expires_at") if tok else None)
        ref.set(doc)
        return doc
    except InstagramError as e:
        ref.set({"platform": "instagram", "error": str(e), "needsLogin": isinstance(e, InstagramAuthError),
                 "errorAt": now_iso()}, merge=True)
        raise


def summary(doc: dict) -> str:
    c = doc["channel"]
    matched = [v for v in doc["videos"] if v.get("episode")]
    lines = [f"Instagram {c.get('handle') or c.get('title')}: {c.get('subscribers')} followers, "
             f"{len(doc['videos'])} reels ({len(matched)} matched to episodes)"]
    for v in doc["videos"][:10]:
        lines.append(f"  {v.get('views') or 0:>7} views  {v.get('episode') or '-':<26} {v['title'][:60]}")
    if doc.get("analyticsError"):
        lines.append(f"Account insights skipped: {doc['analyticsError']}")
    return "\n".join(lines)


def demo_stats(episodes: list[dict], plan: list[dict], today: date | None = None) -> dict:
    """Made-up numbers for previewing the Instagram stats offline (fb.py demo). Never written to Firestore."""
    from yt_stats import demo_stats as yt_demo

    doc = yt_demo(episodes, plan, today)
    for i, v in enumerate(doc["videos"]):
        v.update({"views": [960, 410][i % 2], "reach": [700, 300][i % 2], "saves": [14, 5][i % 2],
                  "shares": [9, 2][i % 2], "avgWatchSec": [8.2, 6.1][i % 2], "url": "https://www.instagram.com/",
                  "fbViews": [310, None][i % 2],
                  "engagedViews": None, "minutesWatched": None, "avgViewSec": None, "avgViewPct": None, "subsGained": None})
    for d in doc["daily"]:
        d["views"], d["subs"] = int(d["views"] * 1.3), 0
    doc.update({"platform": "instagram", "dailyMetric": "reach", "views7": 1370,
                "channel": {**doc["channel"], "handle": "@pipandwaddle.kids", "subscribers": 12,
                            "views": sum(v["views"] for v in doc["videos"]),
                            "fbViews": sum(v["fbViews"] or 0 for v in doc["videos"]) or None}})
    return doc
