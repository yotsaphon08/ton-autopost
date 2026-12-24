"""YouTube numbers for the dashboard's สถิติ (stats) tab.

    python fb.py youtube-login   # once: sign in with the Google account that owns the channel
    python fb.py stats           # fetch now -> Firestore stats/youtube (the worker also does this every few hours)

Where the numbers come from
  YouTube Data API v3       near real time: subscribers, total views, and views/likes/comments per video
  YouTube Analytics API v2  48-72 hours behind: engaged views, watch time, average % viewed and
                            subscribers gained per video, plus views per day for the chart

Files (kept outside OneDrive; the paths can be changed in .env)
  YOUTUBE_CLIENT_SECRET  OAuth client of type "Desktop app", downloaded from Google Cloud console
  YOUTUBE_TOKEN          written by youtube-login; lets this PC read the channel's stats (read-only)
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

from script_io import ScriptError

SCOPES = ["https://www.googleapis.com/auth/youtube.readonly",
          "https://www.googleapis.com/auth/yt-analytics.readonly",
          "https://www.googleapis.com/auth/youtube.upload",  # upload: autopost.py posts the daily Short
          "https://www.googleapis.com/auth/youtube"]  # edit: autopost.py moves a scheduled Short when the plan changes
DATA_API = "https://www.googleapis.com/youtube/v3"
ANALYTICS_API = "https://youtubeanalytics.googleapis.com/v2/reports"
SECRETS = Path.home() / ".secrets"
DAILY_DAYS = 28
# Tried in order: if YouTube rejects a metric combination (HTTP 400), the next, smaller set is used.
VIDEO_METRICS = [
    ["views", "engagedViews", "estimatedMinutesWatched", "averageViewDuration", "averageViewPercentage",
     "likes", "shares", "subscribersGained", "videosAddedToPlaylists"],   # the last one is the Save button
    ["views", "engagedViews", "estimatedMinutesWatched", "averageViewDuration", "averageViewPercentage",
     "likes", "shares", "subscribersGained"],
    ["views", "engagedViews", "estimatedMinutesWatched", "averageViewDuration", "likes", "shares", "subscribersGained"],
    ["views", "estimatedMinutesWatched", "averageViewDuration", "subscribersGained"],
]
DAILY_METRICS = [
    ["views", "engagedViews", "estimatedMinutesWatched", "subscribersGained", "subscribersLost"],
    ["views", "estimatedMinutesWatched", "subscribersGained", "subscribersLost"],
]
VIDEO_ID_RE = re.compile(r"(?:youtu\.be/|/shorts/|[?&]v=|/live/)([\w-]{11})")

Getter = Callable[[str, dict], dict]


class YouTubeError(ScriptError):
    pass


class YouTubeAuthError(YouTubeError):
    """Not signed in yet, or the sign-in expired / was revoked."""


class HttpError(YouTubeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"YouTube API {status}: {message}")
        self.status = status


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- Signing in ---------------------------------------------------------------
def client_secret_path() -> Path:
    return Path(os.environ.get("YOUTUBE_CLIENT_SECRET") or SECRETS / "youtube-client.json")


def token_path() -> Path:
    return Path(os.environ.get("YOUTUBE_TOKEN") or SECRETS / "ton-youtube-token.json")


def is_set_up() -> bool:
    return token_path().exists()


def adopt_download(secret: Path, downloads: Path | None = None) -> Path | None:
    """If the OAuth client JSON is still in Downloads (client_secret_….json), move it to `secret`."""
    import json
    import shutil

    folder = downloads or Path.home() / "Downloads"
    found = []
    for f in folder.glob("client_secret*.json") if folder.is_dir() else []:
        try:
            if "installed" in json.loads(f.read_text(encoding="utf-8")):  # a Desktop app client
                found.append(f)
        except (OSError, ValueError):
            continue
    if not found:
        return None
    newest = max(found, key=lambda f: f.stat().st_mtime)
    secret.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(newest), secret)
    return newest


def write_client_file(path: Path, client_id: str, client_secret: str) -> None:
    """The same JSON Google Cloud's "Download JSON" gives for a Desktop app client."""
    import json

    client_id, client_secret = client_id.strip(), client_secret.strip()
    if not client_id.endswith(".apps.googleusercontent.com"):
        raise YouTubeError("That isn't a Client ID (it ends with .apps.googleusercontent.com)")
    if not client_secret or " " in client_secret:
        raise YouTubeError("The Client secret is empty or has spaces in it")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"installed": {
        "client_id": client_id, "client_secret": client_secret,
        "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token",
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
        "redirect_uris": ["http://localhost"]}}, indent=2), encoding="utf-8")


def ask_for_client(secret: Path) -> bool:
    """No JSON file: ask for the Client ID and secret in this window (copied from Google Cloud console)."""
    import sys

    if not sys.stdin or not sys.stdin.isatty():
        return False
    print("No OAuth client file found. Copy these two values from Google Cloud console >\n"
          "Google Auth Platform > Clients > your Desktop app client (right-click to paste here):")
    client_id = input("  Client ID: ")
    client_secret = input("  Client secret: ")
    write_client_file(secret, client_id, client_secret)
    print(f"Saved {secret}")
    return True


def login() -> dict:
    """Open the browser, let the channel owner allow read-only access, save the token; returns the channel."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    secret = client_secret_path()
    if not secret.exists():
        moved = adopt_download(secret)
        if moved:
            print(f"Moved {moved.name} from Downloads to {secret}")
        else:
            ask_for_client(secret)
    if not secret.exists():
        raise YouTubeError(f"OAuth client file not found: {secret}\n"
                           "On this PC: Google Cloud console > Google Auth Platform > Clients > your Desktop client > "
                           "download the JSON (it lands in Downloads and is picked up from there), then run this again")
    flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    creds = flow.run_local_server(
        port=0, prompt="consent",
        authorization_prompt_message="Opening the browser to sign in to YouTube (if it doesn't open, visit):\n{url}",
        success_message="Connected. You can close this tab and go back to the PowerShell window.")
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(creds.to_json(), encoding="utf-8")
    return fetch_channel(http_getter(creds))


def credentials():
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    path = token_path()
    if not path.exists():
        raise YouTubeAuthError("YouTube isn't connected on this PC yet: run  python fb.py youtube-login")
    creds = Credentials.from_authorized_user_file(str(path))  # keep whatever scopes the token was granted
    if not creds.valid:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise YouTubeAuthError("The YouTube sign-in expired or was revoked: run  python fb.py youtube-login  "
                                   f"({e})") from e
        path.write_text(creds.to_json(), encoding="utf-8")
    return creds


def http_getter(creds) -> Getter:
    from google.auth.transport.requests import AuthorizedSession

    session = AuthorizedSession(creds)

    def get(url: str, params: dict) -> dict:
        r = session.get(url, params=params, timeout=30)
        if r.status_code >= 400:
            try:
                msg = (r.json().get("error") or {}).get("message") or r.text
            except ValueError:
                msg = r.text
            if r.status_code == 401:
                raise YouTubeAuthError(f"YouTube refused the sign-in: run  python fb.py youtube-login  ({msg[:200]})")
            raise HttpError(r.status_code, msg[:400])
        return r.json()

    return get


# --- Fetching -------------------------------------------------------------------
def _chunks(items: list, n: int) -> Iterable[list]:
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _int(x) -> int | None:
    try:
        return int(x) if x is not None else None
    except (TypeError, ValueError):
        return None


def _num(x, digits: int = 1) -> float | None:
    try:
        return round(float(x), digits) if x is not None else None
    except (TypeError, ValueError):
        return None


def fetch_channel(get: Getter) -> dict:
    data = get(f"{DATA_API}/channels", {"part": "snippet,statistics,contentDetails", "mine": "true"})
    items = data.get("items") or []
    if not items:
        raise YouTubeError("This Google account has no YouTube channel. Run  python fb.py youtube-login  again "
                           "and pick the account (or brand account) that owns the channel")
    c = items[0]
    st = c.get("statistics") or {}
    sn = c.get("snippet") or {}
    thumbs = sn.get("thumbnails") or {}
    return {
        "id": c["id"],
        "title": sn.get("title", ""),
        "handle": sn.get("customUrl"),
        "thumb": (thumbs.get("default") or {}).get("url"),
        "subscribers": None if st.get("hiddenSubscriberCount") else _int(st.get("subscriberCount")),
        "views": _int(st.get("viewCount")),
        "videos": _int(st.get("videoCount")),
        "uploads": (c.get("contentDetails") or {}).get("relatedPlaylists", {}).get("uploads"),
    }


def fetch_upload_ids(get: Getter, playlist: str, limit: int = 500) -> list[str]:
    ids: list[str] = []
    token = None
    while len(ids) < limit:
        params = {"part": "contentDetails", "playlistId": playlist, "maxResults": 50}
        if token:
            params["pageToken"] = token
        data = get(f"{DATA_API}/playlistItems", params)
        ids += [i["contentDetails"]["videoId"] for i in data.get("items") or [] if i.get("contentDetails")]
        token = data.get("nextPageToken")
        if not token:
            break
    return list(dict.fromkeys(ids))[:limit]


def fetch_videos(get: Getter, ids: list[str]) -> list[dict]:
    out = []
    for chunk in _chunks(ids, 50):
        data = get(f"{DATA_API}/videos", {"part": "snippet,statistics,status", "id": ",".join(chunk), "maxResults": 50})
        for v in data.get("items") or []:
            st, sn, status = v.get("statistics") or {}, v.get("snippet") or {}, v.get("status") or {}
            thumbs = sn.get("thumbnails") or {}
            out.append({
                "id": v["id"],
                "title": sn.get("title", ""),
                "publishedAt": sn.get("publishedAt"),
                "privacy": status.get("privacyStatus"),
                "publishAt": status.get("publishAt"),  # set while a video is scheduled
                "views": _int(st.get("viewCount")),
                "likes": _int(st.get("likeCount")),
                "comments": _int(st.get("commentCount")),  # absent when comments are off (made for kids)
                "thumb": (thumbs.get("medium") or thumbs.get("default") or {}).get("url"),
            })
    return out


def parse_report(data: dict) -> list[dict]:
    names = [h["name"] for h in data.get("columnHeaders") or []]
    return [dict(zip(names, row)) for row in data.get("rows") or []]


def query_report(get: Getter, params: dict, metric_sets: list[list[str]]) -> list[dict]:
    last: HttpError | None = None
    for metrics in metric_sets:
        try:
            return parse_report(get(ANALYTICS_API, {**params, "metrics": ",".join(metrics)}))
        except HttpError as e:
            if e.status != 400:
                raise
            last = e
    assert last is not None
    raise last


def fetch_video_analytics(get: Getter, ids: list[str], start: str, end: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for chunk in _chunks(ids, 200):
        rows = query_report(get, {"ids": "channel==MINE", "startDate": start, "endDate": end, "dimensions": "video",
                                  "filters": "video==" + ",".join(chunk), "sort": "-views", "maxResults": 200},
                            VIDEO_METRICS)
        for r in rows:
            out[r.pop("video")] = r
    return out


def fetch_daily(get: Getter, start: str, end: str) -> list[dict]:
    return query_report(get, {"ids": "channel==MINE", "startDate": start, "endDate": end,
                              "dimensions": "day", "sort": "day"}, DAILY_METRICS)


# --- Matching posts to episodes (shared with ig_stats.py) ---------------------------
IG_SHORTCODE_RE = re.compile(r"instagram\.com/(?:reel|reels|p)/([\w-]+)")


def norm(s: str | None) -> str:
    return re.sub(r"[\W_]+", "", (s or "").lower())


def plan_dates(episodes_root: Path) -> dict[int, str]:
    """Episode number -> its date in the 30-day plan (episode N is day N), if the plan workbook is there."""
    try:
        from paths import PLAN_FILE
        from plan_xlsx import read_plan

        return {r["day"]: r["date"] for r in read_plan(PLAN_FILE)["rows"] if r.get("date")}
    except Exception:  # noqa: BLE001 - the plan is only a hint for matching
        return {}


def episode_refs(episodes_root: Path) -> list[dict]:
    """What we know about each episode folder to recognise its post on each platform."""
    from episode import platform_texts
    from script_io import load_script_data

    dates = plan_dates(episodes_root)
    refs = []
    for ep in sorted(p for p in episodes_root.glob("ep*") if (p / "script.json").exists()):
        try:
            data = load_script_data(ep / "script.json")
            texts = platform_texts(data)
        except (ScriptError, ValueError, KeyError):
            continue
        yt, reels = data.get("youtube") or {}, data.get("reels") or {}
        m = VIDEO_ID_RE.search(str(yt.get("url") or ""))
        ig = IG_SHORTCODE_RE.search(str(reels.get("url") or ""))
        num = re.match(r"ep(\d+)", ep.name)
        refs.append({"id": ep.name, "title": data.get("title", ""),
                     "ytTitle": texts.get("youtube", {}).get("title"),
                     "videoId": yt.get("video_id") or (m.group(1) if m else None),
                     "igCaption": texts.get("reels", {}).get("caption"),
                     "ttCaption": texts.get("tiktok", {}).get("caption"),
                     "igShortcode": ig.group(1) if ig else None,
                     "planDate": dates.get(int(num.group(1))) if num else None})
    return refs


def match_items(items: list[dict], episodes: list[dict], *, pin_key: str, pin_of: Callable[[dict], str | None],
                text_of: Callable[[dict], str | None], same: Callable[[str, str], bool], expected_key: str,
                date_of: Callable[[dict], str | None] | None = None) -> dict[str, str]:
    """item id -> episode id. In order: a link pinned in script.json, the text we suggested, the episode title
    inside the post's text (longest title wins), and finally the plan date (only if exactly one episode fits)."""
    pinned = {e[pin_key]: e["id"] for e in episodes if e.get(pin_key)}
    free = [e for e in episodes if not e.get(pin_key)]
    out: dict[str, str] = {}
    for it in items:
        pin = pin_of(it)
        if pin and pin in pinned:
            out[it["id"]] = pinned[pin]
            continue
        t = norm(text_of(it))
        exact = [e for e in free if norm(e.get(expected_key)) and t and same(norm(e[expected_key]), t)]
        if len(exact) == 1:
            out[it["id"]] = exact[0]["id"]
            continue
        loose = sorted((e for e in free if norm(e.get("title")) and norm(e["title"]) in t),
                       key=lambda e: len(norm(e["title"])), reverse=True)
        if len(loose) == 1 or (len(loose) > 1 and len(norm(loose[0]["title"])) > len(norm(loose[1]["title"]))):
            out[it["id"]] = loose[0]["id"]
            continue
        day = date_of(it) if date_of else None
        on_day = [e for e in free if day and e.get("planDate") == day]
        if len(on_day) == 1:
            out[it["id"]] = on_day[0]["id"]
    return out


def local_day(iso: str | None) -> str | None:
    """'2026-11-27T16:39:20Z' -> the date on this PC's clock ('2026-11-27' or the next day in Thailand)."""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00").replace("+0000", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return iso[:10]


def match_videos(videos: list[dict], episodes: list[dict]) -> dict[str, str]:
    """YouTube: a pinned "youtube": {"url": ...}, then the exact title we suggested, then the episode title, then the date."""
    return match_items(videos, episodes, pin_key="videoId", pin_of=lambda v: v["id"], text_of=lambda v: v.get("title"),
                       same=lambda expected, got: expected == got, expected_key="ytTitle",
                       date_of=lambda v: local_day(v.get("publishedAt")))


# --- What the dashboard reads ----------------------------------------------------
def build_stats(channel: dict, videos: list[dict], analytics: dict[str, dict], daily: list[dict],
                matches: dict[str, str], *, now: str, analytics_error: str | None = None) -> dict:
    rows = []
    for v in videos:
        a = analytics.get(v["id"]) or {}
        rows.append({
            **v,
            "url": f"https://youtu.be/{v['id']}",
            "episode": matches.get(v["id"]),
            "engagedViews": _int(a.get("engagedViews")),
            "minutesWatched": _num(a.get("estimatedMinutesWatched")),
            "avgViewSec": _num(a.get("averageViewDuration")),
            "avgViewPct": _num(a.get("averageViewPercentage")),
            "shares": _int(a.get("shares")),
            "saves": _int(a.get("videosAddedToPlaylists")),
            "subsGained": _int(a.get("subscribersGained")),
        })
    rows.sort(key=lambda r: r.get("publishAt") or r.get("publishedAt") or "", reverse=True)
    days = [{
        "date": d.get("day"),
        "views": _int(d.get("views")) or 0,
        "engagedViews": _int(d.get("engagedViews")),
        "minutes": _num(d.get("estimatedMinutesWatched")),
        "subs": (_int(d.get("subscribersGained")) or 0) - (_int(d.get("subscribersLost")) or 0),
    } for d in daily if d.get("day")]
    return {
        "updatedAt": now,
        "channel": {k: v for k, v in channel.items() if k != "uploads"},
        "videos": rows,
        "daily": days,
        "analyticsThrough": days[-1]["date"] if days else None,
        "analyticsError": analytics_error,
        "error": None,
        "needsLogin": False,
    }


def refresh(db, episodes_root: Path | None, *, get: Getter | None = None, today: date | None = None,
            refs: list[dict] | None = None) -> dict:
    """Fetch everything and write Firestore stats/youtube. On failure the old numbers stay, with the error."""
    ref = db.collection("ton_stats").document("youtube")
    try:
        get = get or http_getter(credentials())
        channel = fetch_channel(get)
        ids = fetch_upload_ids(get, channel["uploads"]) if channel.get("uploads") else []
        videos = fetch_videos(get, ids)
        today = today or date.today()
        end = today.isoformat()
        analytics: dict[str, dict] = {}
        daily: list[dict] = []
        analytics_error = None
        try:  # Analytics is a bonus: the live counts above are shown even if this part fails
            first = min((v["publishedAt"][:10] for v in videos if v.get("publishedAt")), default=end)
            if videos:
                analytics = fetch_video_analytics(get, [v["id"] for v in videos], first, end)
            daily = fetch_daily(get, (today - timedelta(days=DAILY_DAYS - 1)).isoformat(), end)
        except HttpError as e:
            analytics_error = str(e)
        doc = build_stats(channel, videos, analytics, daily, match_videos(videos, refs if refs is not None else episode_refs(episodes_root)),
                          now=now_iso(), analytics_error=analytics_error)
        ref.set(doc)
        return doc
    except YouTubeError as e:
        ref.set({"error": str(e), "needsLogin": isinstance(e, YouTubeAuthError), "errorAt": now_iso()}, merge=True)
        raise


def summary(doc: dict) -> str:
    c = doc["channel"]
    matched = [v for v in doc["videos"] if v.get("episode")]
    lines = [f"YouTube {c.get('handle') or c.get('title')}: {c.get('subscribers')} subscribers, "
             f"{c.get('views')} views, {len(doc['videos'])} videos ({len(matched)} matched to episodes)"]
    for v in doc["videos"][:10]:
        lines.append(f"  {v.get('views') or 0:>7} views  {v.get('episode') or '-':<26} {v['title'][:60]}")
    if doc.get("analyticsThrough"):
        lines.append(f"Analytics through {doc['analyticsThrough']}")
    if doc.get("analyticsError"):
        lines.append(f"Analytics skipped: {doc['analyticsError']}")
    return "\n".join(lines)


def demo_stats(episodes: list[dict], plan: list[dict], today: date | None = None) -> dict:
    """Made-up numbers for previewing the stats tab offline (fb.py demo). Never written to Firestore."""
    today = today or date.today()
    by_ep = {r.get("episodeId"): r for r in plan if r.get("episodeId")}
    videos = []
    for i, ep in enumerate(e for e in episodes if e.get("final")):
        day = by_ep.get(ep["id"], {}).get("date") or today.isoformat()
        views = [1840, 620, 310][i % 3]
        videos.append({"id": f"demo{i:07d}xx", "title": f"{ep.get('title')} (demo)", "publishedAt": f"{day}T12:00:00Z",
                       "privacy": "public", "publishAt": None, "views": views, "likes": views // 25, "comments": None,
                       "thumb": None, "url": "https://youtu.be/", "episode": ep["id"],
                       "engagedViews": int(views * .7), "minutesWatched": round(views * .45, 1),
                       "avgViewSec": 31.5 - i * 4, "avgViewPct": 74.0 - i * 9, "shares": views // 200,
                       "subsGained": views // 90})
    videos.sort(key=lambda r: r["publishedAt"], reverse=True)
    daily = [{"date": (today - timedelta(days=DAILY_DAYS - 1 - k)).isoformat(),
              "views": 0 if k < 24 else [120, 540, 830, 610][k - 24], "engagedViews": None, "minutes": None,
              "subs": 0 if k < 24 else [1, 4, 7, 5][k - 24]} for k in range(DAILY_DAYS - 2)]
    return {"updatedAt": now_iso(), "demo": True, "videos": videos, "daily": daily,
            "analyticsThrough": daily[-1]["date"], "analyticsError": None, "error": None, "needsLogin": False,
            "channel": {"id": "demo", "title": "Pip & Waddle Kids", "handle": "@pipandwaddlekids", "thumb": None,
                        "subscribers": 17, "views": sum(v["views"] for v in videos), "videos": len(videos)}}
