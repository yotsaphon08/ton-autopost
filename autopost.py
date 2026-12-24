"""ชีวิตต้น วันละเรื่อง: daily auto-posting and stats refresh, run by GitHub Actions so the PC can be off.
Adapted from the Pip & Waddle autopost; its Firestore data lives in ton_posts / ton_stats so nothing is shared.

    python autopost.py stats                         # refresh ton_stats/youtube, /instagram, /facebook in Firestore
    python autopost.py post                          # post today's episode if its time has come (17:00 or 18:00 in Thailand)
    python autopost.py post --ep ep10 --dry-run      # show what would be posted, post nothing
    python autopost.py post --ep ep10 --only youtube # post one platform of one episode now (manual run)
    python autopost.py test --ep ep10                # unlock a clip and let Instagram process it, publish nothing

Files next to this one (written by push.py on the PC, encrypted because this repository is public):
  queue.json.enc   one entry per episode: ep, day, date and hour (Thai time it goes out), texts per platform, video asset name
  refs.json.enc    what the stats tab needs to tell which post belongs to which episode

Secrets arrive as files named by environment variables (GitHub Actions writes them from repository secrets):
  FIREBASE_CREDENTIALS  service-account key for Firestore
  YOUTUBE_TOKEN         token from connect-youtube.bat (must include the youtube.upload scope)
  INSTAGRAM_TOKEN       Page token from connect-instagram.bat (needs instagram_content_publish + pages_manage_posts)
  CLIP_KEY              the key itself (not a file): unlocks the clips, covers, queue and refs (see locker.py)

Videos and covers are attached to this repository's GitHub release "videos", encrypted, as EPNN.mp4.enc / EPNN.jpg.enc.
Instagram can only fetch from a link, so each clip gets a random temporary one (templink.py), removed right after.
Every result is written to Firestore ton_posts/{ep}, so a platform is never
posted twice: a platform marked "posting" whose run died is left alone and reported, not retried.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import history
import ig_stats
import locker
import page_stats
import templink
import yt_stats
from script_io import ScriptError

HERE = Path(__file__).resolve().parent
THAI = timezone(timedelta(hours=7))
POST_HOUR = int(os.environ.get("POST_HOUR", "17"))  # Thai time, for entries without their own "hour"
PLATFORMS = ("youtube", "instagram", "facebook")
REPO = os.environ.get("GITHUB_REPOSITORY", "yotsaphon08/ton-autopost")
POSTS = "ton_posts"  # Firestore collection (the Pip & Waddle project uses "posts")
GRAPH = ig_stats.FB_API
GRAPH_VERSION = GRAPH.rsplit("/", 1)[-1]
STUCK_AFTER = timedelta(minutes=45)
LATE_LIMIT = timedelta(hours=12)       # a run this late still posts; later ones leave it for a manual run
# YouTube/Facebook are uploaded this early and published by the platform. YouTube allows ~6 uploads a day per
# Google Cloud project (shared with Pip & Waddle), so it goes 3 days ahead and at most YT_PER_RUN per run.
SCHEDULE_AHEAD = {"youtube": timedelta(days=3), "facebook": timedelta(days=10)}
YT_PER_RUN = int(os.environ.get("YT_PER_RUN", "1"))
SCHEDULABLE = ("youtube", "facebook")


class PostError(ScriptError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect():
    import firebase_admin
    from firebase_admin import credentials, firestore

    key = os.environ.get("FIREBASE_CREDENTIALS")
    if not key or not Path(key).exists():
        raise ScriptError("FIREBASE_CREDENTIALS is not set to a key file")
    if not firebase_admin._apps:
        firebase_admin.initialize_app(credentials.Certificate(key))
    return firestore.client()


def read_json(name: str):
    path = HERE / f"{name}.enc"
    return json.loads(locker.unlock(path.read_bytes(), name)) if path.exists() else []


def mask_tokens() -> None:
    """This repository's logs are public, and a network error can quote a URL with the token in it: have GitHub
    replace the tokens with *** in everything printed from here on."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for var in ("YOUTUBE_TOKEN", "INSTAGRAM_TOKEN"):
        path = os.environ.get(var)
        if not path or not Path(path).exists():
            continue
        for k, v in json.loads(Path(path).read_text(encoding="utf-8")).items():
            if isinstance(v, str) and ("token" in k or "secret" in k) and len(v) > 12 and not v.startswith("http"):
                print(f"::add-mask::{v}")


# --- Stats -----------------------------------------------------------------------------
def refs_with_posts(db) -> list[dict]:
    """refs.json plus the video ids / reel links this script posted, so matching never has to guess."""
    refs = read_json("refs.json")
    posts = {s.id: s.to_dict() or {} for s in db.collection(POSTS).stream()}
    for r in refs:
        p = posts.get(r["id"]) or {}
        yt, ig, fb = p.get("youtube") or {}, p.get("instagram") or {}, p.get("facebook") or {}
        if fb.get("id") and not r.get("fbVideoId"):
            r["fbVideoId"] = fb["id"]
        if yt.get("id") and not r.get("videoId"):
            r["videoId"] = yt["id"]
        if ig.get("url") and not r.get("igShortcode"):
            r["igShortcode"] = ig_stats.shortcode(ig["url"])
    return refs


def cmd_stats() -> int:
    db = connect()
    refs = refs_with_posts(db)
    failed = ran = 0
    docs: dict[str, dict] = {}
    for name, mod in (("YouTube", yt_stats), ("Instagram", ig_stats), ("Facebook", page_stats)):
        if not mod.is_set_up():
            print(f"{name}: not connected (skipped)")
            continue
        ran += 1
        try:
            docs[name.lower()] = doc = mod.refresh(db, None, refs=refs)
            print(mod.summary(doc))
        except ScriptError as e:
            failed += 1
            print(f"error: {name}: {e}")
    try:
        print(f"Daily numbers saved for {history.record(db, docs)}")
    except Exception as e:  # noqa: BLE001 - the totals above are already saved
        failed += 1
        print(f"error: daily numbers: {e}")
    return 1 if failed or not ran else 0


# --- Platform uploads --------------------------------------------------------------------
def _check(r, what: str) -> dict:
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400:
        err = data.get("error") if isinstance(data, dict) else None
        msg = (err.get("message") if isinstance(err, dict) else err) or r.text[:400]
        raise PostError(f"{what}: HTTP {r.status_code}: {msg}")
    return data if isinstance(data, dict) else {}


def post_youtube(video: Path, texts: dict, at: datetime | None = None) -> dict:
    from google.auth.transport.requests import AuthorizedSession

    creds = yt_stats.credentials()
    if "https://www.googleapis.com/auth/youtube.upload" not in (creds.scopes or []):
        raise PostError("the YouTube sign-in has no upload permission: double-click connect-youtube.bat again")
    s = AuthorizedSession(creds)
    meta = {"snippet": {"title": texts["title"][:100], "description": texts.get("description", "")[:5000],
                        "tags": texts.get("tags") or [],
                        "categoryId": "24", "defaultLanguage": "th", "defaultAudioLanguage": "th"},
            "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False, "embeddable": True}}
    if at:  # YouTube itself makes it public at that time, however late or early this run is
        meta["status"].update(privacyStatus="private",
                              publishAt=_iso_z(at))
    size = video.stat().st_size
    r = s.post("https://www.googleapis.com/upload/youtube/v3/videos",
               params={"uploadType": "resumable", "part": "snippet,status"}, json=meta,
               headers={"X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)}, timeout=60)
    _check(r, "YouTube upload start")
    with video.open("rb") as f:
        r = s.put(r.headers["Location"], data=f, headers={"Content-Type": "video/mp4"}, timeout=900)
    vid = _check(r, "YouTube upload")["id"]
    if texts.get("playlist"):
        try:
            add_to_playlist(s, vid, texts["playlist"])
        except PostError as e:  # the video is up; a missing playlist must not make it look failed
            print(f"  warning: not added to playlist {texts['playlist']!r}: {e}")
    return {"id": vid, "url": f"https://youtube.com/shorts/{vid}"}


def add_to_playlist(s, vid: str, name: str) -> None:
    """Add the video to the channel's playlist whose title starts with `name` (created in YouTube Studio)."""
    r = _check(s.get("https://www.googleapis.com/youtube/v3/playlists",
                     params={"part": "snippet", "mine": "true", "maxResults": 50}, timeout=60), "YouTube playlists")
    ids = [p["id"] for p in r.get("items") or [] if (p.get("snippet") or {}).get("title", "").startswith(name)]
    if not ids:
        raise PostError("no playlist with that name on the channel")
    _check(s.post("https://www.googleapis.com/youtube/v3/playlistItems", params={"part": "snippet"}, timeout=60,
                  json={"snippet": {"playlistId": ids[0], "resourceId": {"kind": "youtube#video", "videoId": vid}}}),
           "YouTube playlist add")


def _iso_z(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def move_youtube(vid: str, at: datetime) -> None:
    from google.auth.transport.requests import AuthorizedSession

    creds = yt_stats.credentials()
    if "https://www.googleapis.com/auth/youtube" not in (creds.scopes or []):
        raise PostError("the YouTube sign-in can't change a scheduled video: double-click connect-youtube.bat again")
    _check(AuthorizedSession(creds).put(
        "https://www.googleapis.com/youtube/v3/videos", params={"part": "status"}, timeout=60,
        json={"id": vid, "status": {"privacyStatus": "private", "publishAt": _iso_z(at),
                                    "selfDeclaredMadeForKids": False, "embeddable": True}}), "YouTube reschedule")


def move_facebook(vid: str, at: datetime, tok: dict) -> None:
    import requests

    _check(requests.post(f"{GRAPH}/{vid}", data={"scheduled_publish_time": str(int(at.timestamp())),
                                                "access_token": tok["access_token"]}, timeout=60),
           "Facebook reschedule")


def _wait(get_status, what: str, limit: int = 900) -> dict:
    t0 = time.time()
    while time.time() - t0 < limit:
        done, data = get_status()
        if done:
            return data
        time.sleep(10)
    raise PostError(f"{what}: Meta was still processing the video after {limit // 60} minutes")


# seconds between attempts, each with a fresh container. Instagram now and then refuses a good clip (error 2207077)
# and takes it the next time; a run that still fails is repeated by the next one (18:02, 21:02).
IG_RETRY_WAITS = (15, 30, 60, 120)


def public_url(name: str) -> str:
    """Link to an unencrypted file of the "videos" release (only for entries marked "open" in the queue)."""
    return f"https://github.com/{REPO}/releases/download/videos/{name}"


def _same_caption(a: str | None, b: str | None) -> bool:
    a, b = (" ".join((x or "").split())[:50] for x in (a, b))
    return bool(a) and a == b


def find_reel(requests, tok: dict, caption: str) -> dict | None:
    """The reel with this caption if it's already on the account (posted by hand, or by a run that died)."""
    d = _check(requests.get(f"{GRAPH}/{tok['ig_user_id']}/media", timeout=30, params={
        "fields": "id,caption,permalink", "limit": 50, "access_token": tok["access_token"]}), "Instagram reels list")
    for m in d.get("data") or []:
        if _same_caption(m.get("caption"), caption):
            return {"id": m["id"], "url": m.get("permalink")}
    return None


def ready_container(requests, video_url: str, cover_url: str, texts: dict, tok: dict,
                    sleep: Callable[[float], None] = time.sleep) -> str:
    """A processed container, tried a few times."""
    errors = []
    for attempt in range(len(IG_RETRY_WAITS) + 1):
        if attempt:
            sleep(IG_RETRY_WAITS[attempt - 1])
        try:
            return _instagram_container(requests, video_url, cover_url, texts, tok["access_token"], tok["ig_user_id"])
        except PostError as e:
            errors.append(str(e))
            print(f"  Instagram attempt {attempt + 1} failed: {e}")
    raise PostError("Instagram refused the video on every attempt: " + " | ".join(errors))


def post_instagram(q: dict, tok: dict, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Instagram fetches the clip and its cover from links, processes them, then it's published.
    (Uploading the file instead fails with "ProcessingFailedError" on these ~2-minute clips; tested 2026-12-22.)"""
    import requests

    at, ig = tok["access_token"], tok["ig_user_id"]
    asset, texts = q["asset"], q["texts"]["reels"]
    if there := find_reel(requests, tok, texts["caption"]):
        print("  already on Instagram, not posted again")
        return there
    if q.get("open"):
        cid = ready_container(requests, public_url(asset), public_url(cover_name(asset)), texts, tok, sleep)
    else:
        files = [download(asset, HERE / "_videos"), download(cover_name(asset), HERE / "_videos")]
        with templink.links(files) as (video_url, cover_url):
            cid = ready_container(requests, video_url, cover_url, texts, tok, sleep)
    if there := find_reel(requests, tok, texts["caption"]):  # a hand-scheduled one went out meanwhile
        print("  already on Instagram, not posted again")
        return there
    mid = _check(requests.post(f"{GRAPH}/{ig}/media_publish", data={"creation_id": cid, "access_token": at},
                               timeout=60), "Instagram publish")["id"]
    link = _check(requests.get(f"{GRAPH}/{mid}", params={"fields": "permalink", "access_token": at}, timeout=30),
                  "Instagram link")
    return {"id": mid, "url": link.get("permalink")}


def _instagram_container(requests, video_url: str, cover_url: str, texts: dict, at: str, ig: str) -> str:
    """A processed, ready-to-publish container."""
    cid = _check(requests.post(f"{GRAPH}/{ig}/media", timeout=60, data={
        "media_type": "REELS", "caption": texts["caption"], "share_to_feed": "true", "access_token": at,
        "video_url": video_url, "cover_url": cover_url}), "Instagram upload start")["id"]

    def status():
        d = _check(requests.get(f"{GRAPH}/{cid}", params={"fields": "status_code,status", "access_token": at},
                                timeout=30), "Instagram status")
        if d.get("status_code") == "ERROR":
            raise PostError(f"Instagram couldn't process the video: {d.get('status')}")
        return d.get("status_code") == "FINISHED", d

    _wait(status, "Instagram")
    return cid


# --- Covers --------------------------------------------------------------------------------
def cover_name(asset: str) -> str:
    return Path(asset).with_suffix(".jpg").name


def set_covers(db, entries: list[dict], tok: dict | None) -> None:
    """Put the cover on every uploaded YouTube/Facebook video that hasn't got it yet. A failure only prints a
    warning and is tried again by the next run (YouTube refuses until the channel's phone number is verified)."""
    docs = {d.id: d.to_dict() or {} for d in db.collection(POSTS).stream()}
    for platform, setter in (("facebook", _facebook_cover), ("youtube", _youtube_cover)):
        done = 0
        for q in entries:
            state = docs.get(q["ep"], {}).get(platform) or {}
            if state.get("state") not in ("scheduled", "posted") or state.get("cover") or not state.get("id"):
                continue
            try:
                setter(state["id"], download(cover_name(q["asset"]), HERE / "_videos"), tok)
            except (ScriptError, subprocess.CalledProcessError, OSError, KeyError) as e:
                print(f"  warning: {q['ep']} {platform} cover not set, stopping {platform} covers for this run: {e}")
                break
            db.collection(POSTS).document(q["ep"]).set({platform: {"cover": True}}, merge=True)
            done += 1
        if done:
            print(f"{platform}: cover set on {done} clip(s)")


def _facebook_cover(vid: str, cover: Path, tok: dict | None) -> None:
    import requests

    with cover.open("rb") as f:
        _check(requests.post(f"{GRAPH}/{vid}/thumbnails", timeout=60, files={"source": (cover.name, f, "image/jpeg")},
                             data={"is_preferred": "true", "access_token": (tok or {})["access_token"]}), "Facebook cover")


def _youtube_cover(vid: str, cover: Path, tok: dict | None) -> None:
    from google.auth.transport.requests import AuthorizedSession

    _check(AuthorizedSession(yt_stats.credentials()).post(
        "https://www.googleapis.com/upload/youtube/v3/thumbnails/set", params={"videoId": vid, "uploadType": "media"},
        data=cover.read_bytes(), headers={"Content-Type": "image/jpeg"}, timeout=60), "YouTube cover")


FB_STATUS_MISSES = 12   # about 2 minutes


def find_facebook(tok: dict, title: str) -> dict | None:
    """The clip with this title if it's already on the Page: {id, url, at}, at = its scheduled time or None if public."""
    import requests

    def pages(edge: str, fields: str):
        url, params = f"{GRAPH}/{tok['page_id']}/{edge}", {"fields": fields, "limit": 50,
                                                           "access_token": tok["access_token"]}
        for _ in range(4):
            d = _check(requests.get(url, params=params, timeout=30), f"Facebook {edge} list")
            yield from d.get("data") or []
            after = ((d.get("paging") or {}).get("cursors") or {}).get("after")
            if not after or not (d.get("paging") or {}).get("next"):
                return
            params = {**params, "after": after}

    flat = lambda x: " ".join((x or "").split())
    link = lambda vid: f"https://www.facebook.com/{tok['page_id']}/videos/{vid}"
    want = flat(title)
    for v in pages("videos", "id,title"):
        if flat(v.get("title")) == want:
            return {"id": v["id"], "url": link(v["id"]), "at": None}
    for v in pages("scheduled_posts", "message,scheduled_publish_time,attachments{target{id}}"):
        if (flat(v.get("message")) + " ").startswith(want + " "):
            vid = (((v.get("attachments") or {}).get("data") or [{}])[0].get("target") or {}).get("id")
            if not vid:
                raise PostError("it's already scheduled on the Page, but Facebook didn't say which video it is")
            return {"id": vid, "url": link(vid),
                    "at": datetime.fromtimestamp(int(v["scheduled_publish_time"]), timezone.utc)}
    return None


def post_facebook_once(q: dict, tok: dict, when: datetime | None) -> dict:
    """post_facebook, unless an earlier run already uploaded this clip but couldn't record it."""
    texts = q["texts"].get("facebook") or q["texts"]["reels"]
    there = find_facebook(tok, texts["title"]) if texts.get("title") else None
    if not there:
        return post_facebook(download(q["asset"], HERE / "_videos"), texts, tok, when)
    at = there.pop("at")
    if at and not when:
        raise PostError(f"already scheduled on the Page for {at.astimezone(THAI):%d %b %H:%M}: not posted again")
    if at and at != when:
        move_facebook(there["id"], when, tok)
    print("  already on the Page, not uploaded again")
    return there


def post_facebook(video: Path, texts: dict, tok: dict, when: datetime | None = None) -> dict:
    """Upload to the Page as a video (the Reels API only takes up to 90 s; these clips are about 2 minutes).
    With `when`, Facebook keeps it unpublished and publishes it at that time."""
    import requests

    at, page = tok["access_token"], tok.get("page_id")
    if not page:
        raise PostError("no Facebook Page in the saved token: run connect-facebook.bat again")
    data = {"description": texts["caption"], "access_token": at}
    if texts.get("title"):
        data["title"] = texts["title"][:255]
    if when:
        data.update(published="false", scheduled_publish_time=str(int(when.timestamp())))
    with video.open("rb") as f:
        res = _check(requests.post(f"https://graph-video.facebook.com/{GRAPH_VERSION}/{page}/videos", data=data,
                                   files={"source": (video.name, f, "video/mp4")}, timeout=900), "Facebook upload")
    vid = res["id"]

    misses = 0

    def status():
        # right after an upload Facebook now and then answers "does not exist" for a clip that is there (EP.23,
        # 2026-12-24), so only several misses in a row count as a failure
        nonlocal misses
        try:
            d = _check(requests.get(f"{GRAPH}/{vid}", params={"fields": "status", "access_token": at}, timeout=30),
                       "Facebook status")
        except (PostError, requests.RequestException) as e:
            misses += 1
            if misses >= FB_STATUS_MISSES:
                raise e if isinstance(e, PostError) else PostError(f"Facebook status: {type(e).__name__}") from None
            return False, {}
        misses = 0
        st = d.get("status") or {}
        if st.get("video_status") == "error":
            raise PostError(f"Facebook couldn't process the video: {st}")
        return st.get("video_status") in ("ready", "upload_complete"), d

    _wait(status, "Facebook")
    return {"id": vid, "url": f"https://www.facebook.com/{page}/videos/{vid}"}


# --- Posting run ---------------------------------------------------------------------------
def download(asset: str, dest: Path) -> Path:
    """The release's encrypted copy of `asset`, unlocked into dest."""
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / asset
    if not out.exists():
        enc = dest / f"{asset}.enc"
        subprocess.run(["gh", "release", "download", "videos", "--pattern", enc.name, "--dir", str(dest), "--clobber",
                        "--repo", REPO], check=True, cwd=HERE)
        out.write_bytes(locker.unlock(enc.read_bytes(), asset))
        enc.unlink()
    return out


def publish_time(q: dict) -> datetime:
    return datetime.fromisoformat(q["date"]).replace(hour=q.get("hour", POST_HOUR), tzinfo=THAI)


def plan_status(db, q: dict, platform: str, value: str) -> None:
    """No plan sheet for this series (the Pip & Waddle version updates its dashboard plan here)."""


def action_for(platform: str, q: dict, now: datetime, manual: bool) -> str | None:
    """'now', 'schedule' or None. GitHub's timer can run hours late, so YouTube and Facebook are uploaded
    ahead and published by the platform on time; Instagram can't be scheduled and goes at the first run after."""
    if manual:
        return "now"
    at = publish_time(q)
    if at <= now <= at + LATE_LIMIT:
        return "now"
    if platform in SCHEDULABLE and timedelta(minutes=20) <= at - now <= SCHEDULE_AHEAD[platform]:
        return "schedule"
    return None


def move_changed(db, entries: list[dict], now: datetime, tok: dict | None) -> int:
    """Move scheduled YouTube/Facebook posts whose date or hour changed in the plan. Returns the number that failed."""
    failed = 0
    for q in entries:
        ref = db.collection(POSTS).document(q["ep"])
        doc = ref.get().to_dict() or {}
        target = publish_time(q)
        for platform in SCHEDULABLE:
            state = doc.get(platform) or {}
            if state.get("state") != "scheduled" or not state.get("publishAt"):
                continue
            old = datetime.fromisoformat(state["publishAt"])
            if old == target or old <= now or target - now < timedelta(minutes=20):
                continue  # unchanged, already live (never pull a public video back), or too close to move
            try:
                if platform == "youtube":
                    move_youtube(state["id"], target)
                else:
                    move_facebook(state["id"], target, tok or {})
            except (ScriptError, OSError, KeyError) as e:
                failed += 1
                print(f"error: {q['ep']} {platform}: couldn't move it to {target:%d %b %H:%M}: {e}")
                continue
            ref.set({platform: {**state, "publishAt": target.isoformat(), "movedAt": now_iso()}}, merge=True)
            print(f"{q['ep']} {platform}: moved from {old.astimezone(THAI):%d %b %H:%M} to {target:%d %b %H:%M}")
    return failed


def cmd_post(ep: str | None, only: list[str], dry_run: bool) -> int:
    now = datetime.now(THAI)
    queue = read_json("queue.json")
    entries = [q for q in queue if q["ep"] == ep or q["ep"].startswith(f"{ep}_")] if ep else queue
    work = [(q, p, a) for q in entries for p in (only or PLATFORMS) if (a := action_for(p, q, now, bool(ep)))]
    if not work and dry_run:
        print(f"Nothing to post at {now:%Y-%m-%d %H:%M} Thai time.")
        return 0
    db = None if dry_run else connect()
    tok = ig_stats.load_token() if ig_stats.is_set_up() else None
    failed = 0 if dry_run else move_changed(db, entries, now, tok)
    yt_early = 0  # early (scheduled) YouTube uploads this run; today's own post is never held back
    for q, platform, action in work:
        ref = db.collection(POSTS).document(q["ep"]) if db else None
        state = ((ref.get().to_dict() or {}) if ref else {}).get(platform) or {}
        st = state.get("state")
        if st == "posted":
            continue
        if st == "scheduled":
            if action == "now" and not ep and ref:  # the platform has published it by now
                ref.set({platform: {**state, "state": "posted"}}, merge=True)
                plan_status(db, q, platform, "Posted")
                print(f"{q['ep']} {platform}: went live {state.get('url')}")
            continue
        if st == "posting":
            started = datetime.fromisoformat(state.get("at", "2000-01-01T00:00:00+00:00"))
            if datetime.now(timezone.utc) - started < STUCK_AFTER or not ep:
                print(f"{q['ep']} {platform}: an earlier run started posting it and didn't finish; "
                      "check the platform by hand, then run with --ep to try again")
                failed += 1
                continue
        when = publish_time(q) if action == "schedule" else None
        if when and platform == "youtube":
            if yt_early >= YT_PER_RUN:
                print(f"{q['ep']} youtube: scheduled by a later run (upload quota)")
                continue
            yt_early += 1
        print(f"{q['ep']} {platform}: {'scheduling for ' + when.strftime('%d %b %H:%M') if when else 'posting'}"
              f"{' (dry run)' if dry_run else ''}")
        if dry_run:
            continue
        ref.set({platform: {"state": "posting", "at": now_iso()}}, merge=True)
        try:
            if platform == "youtube":
                res = post_youtube(download(q["asset"], HERE / "_videos"), q["texts"]["youtube"], when)
            elif tok is None or tok.get("mode") != "facebook":
                raise PostError("Instagram/Facebook posting needs the Facebook Page token from connect-instagram.bat")
            elif platform == "instagram":
                res = post_instagram(q, tok)
            else:
                res = post_facebook_once(q, tok, when)
        except (ScriptError, subprocess.CalledProcessError, OSError, KeyError) as e:
            failed += 1
            ref.set({platform: {"state": "failed", "error": str(e)[:500], "at": now_iso()}}, merge=True)
            print(f"error: {q['ep']} {platform}: {e}")
            continue
        new = "scheduled" if when else "posted"
        ref.set({platform: {"state": new, **res, "at": now_iso(),
                            **({"publishAt": when.isoformat()} if when else {})}}, merge=True)
        plan_status(db, q, platform, "Scheduled" if when else "Posted")
        print(f"{q['ep']} {platform}: {new} {res.get('url')}")
    if db:
        set_covers(db, entries, tok)
    return 1 if failed else 0


def cmd_test(ep: str | None) -> int:
    """Everything an Instagram post needs except publishing it: unlock, temporary link, processing, clean-up."""
    import requests

    q = next((q for q in read_json("queue.json") if q["ep"] == ep), None)
    if not q:
        raise ScriptError("test needs --ep epNN from the queue")
    tok = ig_stats.load_token()
    files = [download(q["asset"], HERE / "_videos"), download(cover_name(q["asset"]), HERE / "_videos")]
    print(f"{ep}: unlocked clip {files[0].stat().st_size} bytes, cover {files[1].stat().st_size} bytes")
    with templink.links(files) as urls:
        ready_container(requests, *urls, {"caption": "test (not published)"}, tok)
        print(f"{ep}: Instagram processed it (not published)")
    gone = [requests.get(u, stream=True, timeout=30).status_code for u in urls]
    print(f"{ep}: temporary links after clean-up answer {gone}")
    return 0 if all(c == 404 for c in gone) else 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="autopost", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["stats", "post", "test"])
    p.add_argument("--ep", help="post this episode now, whatever its date (e.g. ep10)")
    p.add_argument("--only", default="", help="comma-separated platforms: youtube,instagram,facebook")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    mask_tokens()
    try:
        if a.cmd == "stats":
            return cmd_stats()
        if a.cmd == "test":
            return cmd_test(a.ep)
        only = [x.strip() for x in a.only.split(",") if x.strip()]
        bad = [x for x in only if x not in PLATFORMS]
        if bad:
            p.error(f"unknown platform: {', '.join(bad)}")
        return cmd_post(a.ep, only, a.dry_run)
    except ScriptError as e:
        print(f"error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
