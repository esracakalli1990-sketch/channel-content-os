"""One-off test: can a Short be given a custom thumbnail through the API?

Shorts never get one today -- YouTube picks a frame itself, and since the
first 2.5 s carry the burned-in hook line, that frame is sometimes the text
card. Before anyone designs a thumbnail experiment we need to know whether the
API accepts a thumbnail for a Short at all and whether YouTube then uses it.

This takes ONE already-published Short, pulls its clip back from Telegram,
grabs a clean frame just after the hook disappears, sets it as the thumbnail,
and prints what the API reports before and after. The frame is also sent to
Telegram so a person can compare it with what the app shows.

Usage (in Actions, needs the YouTube and Telegram secrets):
    python scripts/short_thumbnail_test.py <youtube_video_id>
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from channel_ops import notifications, telegram_inbox, youtube_uploader  # noqa: E402
from channel_ops.video_overlay import HOOK_SECONDS  # noqa: E402
from channel_ops.youtube_auth import get_access_token  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def thumbnails(video_id: str) -> dict:
    request = Request(
        "https://www.googleapis.com/youtube/v3/videos?"
        + urlencode({"part": "snippet", "id": video_id}),
        headers={"Authorization": f"Bearer {get_access_token()}"},
    )
    with urlopen(request, timeout=30) as response:
        items = json.load(response).get("items", [])
    return items[0]["snippet"].get("thumbnails", {}) if items else {}


def main(video_id: str) -> int:
    records = json.loads((ROOT / "data/shorts_published.json").read_text(encoding="utf-8"))
    record = next((r for r in records if r.get("youtube_video_id") == video_id), None)
    if not record or not record.get("file_id"):
        print(f"{video_id}: kayıtta yok ya da klibin Telegram kimliği yok.")
        return 1
    print(f"Video: {record.get('creature')} — {record.get('title')}")
    print("ÖNCE:", json.dumps(thumbnails(video_id), ensure_ascii=False))

    import imageio_ffmpeg

    with tempfile.TemporaryDirectory() as tmp:
        clip = telegram_inbox.download_file(
            record["file_id"], int(record.get("size_mb", 0) * 1024 * 1024), Path(tmp) / "clip.mp4"
        )
        frame = Path(tmp) / "thumb.jpg"
        subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-ss", f"{HOOK_SECONDS + 0.3:.1f}",
             "-i", str(clip), "-frames:v", "1", "-q:v", "2", str(frame)],
            check=True, capture_output=True,
        )
        print(f"Kare: {frame.stat().st_size} bayt, {HOOK_SECONDS + 0.3:.1f}. saniye")
        try:
            reply = youtube_uploader.set_thumbnail(video_id, frame)
            print("thumbnails.set YANITI:", json.dumps(reply, ensure_ascii=False))
            verdict = "API kabul etti"
        except RuntimeError as exc:
            print("thumbnails.set REDDETTİ:", exc)
            verdict = f"API reddetti: {exc}"
        notifications.send_document(
            frame,
            caption=f"🧪 Shorts kapak denemesi — {record.get('creature')} ({verdict}). "
                    f"https://youtube.com/shorts/{video_id}",
        )
    print("SONRA:", json.dumps(thumbnails(video_id), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1]))
