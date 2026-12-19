"""Read-only Instagram snapshot: account totals and every recent Reel's figures.

Prints followers, media count, and for the latest Reels the likes, comments
and -- where the token carries ``instagram_business_manage_insights`` -- views,
reach, saves and shares. Each Reel is matched to its creature from the publish
record and the backlog file. Writes nothing.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from channel_ops.instagram_uploader import InstagramError, _call, _credentials  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def names() -> dict[str, str]:
    out = {}
    for r in json.loads((ROOT / "data/shorts_published.json").read_text(encoding="utf-8")):
        if r.get("instagram_media_id"):
            out[str(r["instagram_media_id"])] = r.get("creature", "")
    backfill = ROOT / "data/instagram_backfill.json"
    if backfill.exists():
        for v in json.loads(backfill.read_text(encoding="utf-8")).get("posted", {}).values():
            out[str(v.get("instagram_media_id"))] = v.get("creature", "") + " (arşiv)"
    return out


def main() -> int:
    user_id, token = _credentials()
    me = _call("me", {"fields": "username,followers_count,follows_count,media_count",
                      "access_token": token})
    print("### HESAP")
    for k in ("username", "followers_count", "follows_count", "media_count"):
        print(f"{k}\t{me.get(k, '-')}")

    for metric, period in (("reach", "day"), ("follower_count", "day")):
        try:
            data = _call(f"{user_id}/insights", {"metric": metric, "period": period,
                                                 "access_token": token})
            for entry in data.get("data", []):
                vals = [(v.get("end_time", "")[:10], v.get("value")) for v in entry.get("values", [])]
                print(f"hesap_{metric}\t{vals}")
        except InstagramError as exc:
            print(f"hesap_{metric}\tALINAMADI: {exc}")

    label = names()
    media = _call(f"{user_id}/media", {"fields": "id,timestamp,like_count,comments_count,permalink,media_product_type",
                                       "limit": 40, "access_token": token}).get("data", [])
    print("\n### REELS")
    print("tarih\tyaratik\tbegeni\tyorum\tizlenme\terisim\tkaydetme\tpaylasim\tlink")
    insight_note = ""
    for m in media:
        stats = {}
        try:
            ins = _call(f"{m['id']}/insights", {"metric": "views,reach,saved,shares",
                                                "access_token": token})
            for e in ins.get("data", []):
                stats[e.get("name")] = (e.get("values") or [{}])[0].get("value")
        except InstagramError as exc:
            insight_note = str(exc)
        print("\t".join(str(x) for x in (
            m.get("timestamp", "")[:16], label.get(str(m["id"]), "?"),
            m.get("like_count", "-"), m.get("comments_count", "-"),
            stats.get("views", "-"), stats.get("reach", "-"),
            stats.get("saved", "-"), stats.get("shares", "-"), m.get("permalink", ""),
        )))
    if insight_note:
        print(f"\nNOT: video istatistikleri alınamadı: {insight_note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
