"""Post the Shorts that never reached Instagram, one a day, best first.

From 5 November to 9 December the Instagram token was dead and about seventy
videos went to YouTube only. Pushing them all at once would look like spam and
starve the new posts of reach, so this posts one per run -- the most-watched
on YouTube first -- between the two YouTube slots. The new daily posts are not
touched; this only works through the backlog.

Progress lives in its own file (``data/instagram_backfill.json``) rather than
in the publish record, so this job and the inbox loop never write the same
file.
"""
from __future__ import annotations

import json
import logging
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import instagram_uploader, media_host, notifications, telegram_inbox
from .config_loader import find_project_root

logger = logging.getLogger(__name__)

PUBLISHED_FILE = "data/shorts_published.json"
STATE_FILE = "data/instagram_backfill.json"
# Instagram went dark after the 4 November posts.
GAP_START = "2026-11-05"
# Not before the new token has been seen working on a live publish.
NOT_BEFORE = "2026-12-11"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def candidates(published: list[dict], state: dict) -> list[dict]:
    """Videos from the gap that are on YouTube but not on Instagram."""
    done = set(state.get("posted", {}))
    out = []
    for record in published:
        vid = record.get("youtube_video_id")
        if (
            vid
            and record.get("published_at", "") >= GAP_START
            and not record.get("instagram_media_id")
            and not record.get("hidden")
            and record.get("file_id")
            and vid not in done
        ):
            out.append(record)
    return out


def _views(video_ids: list[str]) -> dict[str, int]:
    from .youtube_auth import get_access_token

    views: dict[str, int] = {}
    for start in range(0, len(video_ids), 50):
        chunk = video_ids[start:start + 50]
        request = Request(
            f"{VIDEOS_URL}?{urlencode({'part': 'statistics', 'id': ','.join(chunk)})}",
            headers={"Authorization": f"Bearer {get_access_token()}"},
        )
        with urlopen(request, timeout=30) as response:
            for item in json.load(response).get("items", []):
                views[item["id"]] = int(item["statistics"].get("viewCount", 0) or 0)
    return views


def rank(records: list[dict], views: dict[str, int]) -> list[dict]:
    return sorted(records, key=lambda r: -views.get(r["youtube_video_id"], 0))


def _due(now: datetime, force: bool) -> str:
    """Why not to post now, or "" when it is fine to."""
    if force:
        return ""
    if now.date().isoformat() < NOT_BEFORE:
        return f"başlangıç {NOT_BEFORE}"
    # GitHub fires crons hours late at times; never land next to a YouTube slot.
    if not 9 <= now.hour < 15:
        return f"saat {now:%H:%M} UTC, 09–15 aralığı dışında"
    return ""


def run(root: Path | None = None, *, force: bool = False) -> dict | None:
    root = root or find_project_root()
    now = datetime.now(UTC)
    reason = _due(now, force)
    if reason:
        print(f"Bu turda paylaşım yok: {reason}.")
        return None

    state_path = root / STATE_FILE
    state = _read(state_path, {"posted": {}})
    if state.get("last_posted_on") == now.date().isoformat() and not force:
        print("Bugün zaten bir arşiv videosu paylaşıldı.")
        return None

    pending = candidates(_read(root / PUBLISHED_FILE, []), state)
    if not pending:
        print("Arşivde Instagram'a gitmemiş video kalmadı.")
        return None
    views = _views([r["youtube_video_id"] for r in pending])
    record = rank(pending, views)[0]
    vid = record["youtube_video_id"]

    staged = None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            clip = telegram_inbox.download_file(
                record["file_id"], int(record.get("size_mb", 0) * 1024 * 1024),
                Path(tmp) / "clip.mp4",
            )
            staged = media_host.stage(clip, name="backfill.mp4")
            reel = instagram_uploader.publish_reel(staged.url, record.get("instagram_caption", ""))
    except (instagram_uploader.InstagramError, media_host.HostingError, RuntimeError) as exc:
        logger.warning("Backfill publish failed: %s", exc)
        notifications.send_message(
            f"⚠️ <b>Instagram arşiv paylaşımı başarısız</b> — {record.get('creature', '?')}\n{exc}"
        )
        raise
    finally:
        if staged is not None:
            media_host.unstage(staged)

    link = reel.permalink or f"https://instagram.com/reel/{reel.media_id}"
    state.setdefault("posted", {})[vid] = {
        "creature": record.get("creature", ""),
        "instagram_media_id": reel.media_id,
        "instagram_url": link,
        "youtube_views": views.get(vid, 0),
        "posted_at": now.isoformat(timespec="seconds"),
    }
    state["last_posted_on"] = now.date().isoformat()
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    left = len(pending) - 1
    notifications.send_message(
        f"📸 <b>Instagram arşiv:</b> {record.get('creature', '?')} paylaşıldı "
        f"(YouTube'da {views.get(vid, 0):,} izlenme)\n{link}\nKalan: {left}".replace(",", ".")
    )
    return state["posted"][vid]
