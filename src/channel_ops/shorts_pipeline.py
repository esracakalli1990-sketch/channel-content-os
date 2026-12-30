"""The two halves of the Unfoldables loop, as run by scheduled jobs.

Morning job: invent concepts, render the prompt pairs, send them to Telegram.
Inbox job:   pick up whatever video came back, caption it, upload it.

Video generation stays manual — Google Flow has no API on this plan, and the
user makes the clip by hand between the two jobs. Everything either side of
that is automated.

The clip itself is never written into the repository: it is downloaded to a
temporary directory, uploaded, and dropped. The repository is public and video
files would bloat it regardless. Only the text record is kept, in
``data/shorts_published.json``.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import asdict
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from . import (
    instagram_uploader,
    media_host,
    notifications,
    telegram_inbox,
    video_metadata,
    video_overlay,
    youtube_uploader,
)
from .config_loader import find_project_root
from .providers.base import AIProvider
from .shorts_metadata import generate_metadata
from . import shorts_prompts
from .shorts_prompts import Concept, PromptPair, generate_prompt_pairs

logger = logging.getLogger(__name__)

PENDING_FILE = "data/shorts_pending.json"
PUBLISHED_FILE = "data/shorts_published.json"
QUEUE_FILE = "data/shorts_queue.json"
# When the empty-queue reminder last went out. Kept on disk because a watch
# run lasts five and a half hours and the next one starts from the repository;
# held in memory, every new run would remind at once and the hourly rhythm
# would break at each hand-over.
QUEUE_ALERT_FILE = "data/queue_alert.json"

# When queued videos go out, as UTC hours. Videos used to publish the moment
# they were sent, which tied release time to whenever the operator happened to
# be free — often the middle of the night. The clips are now made in one
# morning session and released across the day instead.
#
# The hours come from where the viewers actually are (channel-os
# shorts-audience), not from generic advice. Over 90 days: US 49%, Indonesia
# 14%, Vietnam 12%, India 9%, then Brazil, the Philippines, Thailand and Iraq
# at 4% each. That is one large American block and a second, nearly as large,
# spread across UTC+5:30 to +8.
#
#   13:00 UTC — evening across South East Asia (20:00 in Jakarta and Hanoi,
#               18:30 in India), morning in the United States
#   23:00 UTC — American prime time (19:00 New York, 16:00 Los Angeles)
#
# Two a day, not three. On 25 August two consecutive uploads took 9 and 5 views
# in eight hours while the back catalogue earned 53,000 the same day. The volume
# theory that produced this cut was later disproved — dead videos kept arriving
# at two a day — but the rate stays here for now because nothing argues for
# raising it either.
#
# 17:00 replaced 13:00 on 18 September, on the record of all 108 videos:
#
#   23:00-01:00   35 videos   median 2,064   hit rate 20%
#   17:00-22:00   25 videos   median 2,164   hit rate 16%
#   11:00-15:00   47 videos   median 2,025   hit rate 11%
#
# Within the two-slot era alone the gap is wider: 23:00 ran a median of 2,049
# against 1,536, and took four of the five hits. The midday slot was chosen from
# where the viewers live; the evening bands simply do better, and three of the
# last four hits went out at night. One slot moves, so the next measurement can
# read it.
#
# The evening figures come partly from the old three-a-day era, when those
# videos had longer to accumulate, so the 17:00 number is the softer of the two
# claims. 23:00 is the one the current data supports outright.
#
# THREE A DAY AGAIN, as a controlled trial from 18 October 2026. The channel
# is hit-driven -- the top ten videos carry 82% of all views -- and nothing
# found so far makes a hit controllable, so the one lever left is the number
# of draws. Two things argue for trying it: the 25 August volume theory that
# cut the rate was disproved, and the weekly record shows no sign that volume
# hurts (weeks of 18-19 videos gave 4-5 hits; weeks of 13-14 gave 7-8, with the
# jump coming from something else). Two things argue for care: the operator
# makes every clip by hand, and more near-identical videos is exactly what a
# partner-programme review looks at.
#
# The new slot is 11:00 UTC (14:00 TRT; 16:30 in India, 07:00 New York),
# spacing the day 6-6-12 hours. It is a choice under ignorance: nothing in
# the current regime was ever published at that hour, and the old midday
# record (11:00-15:00, hit rate 11% against 16-20% for the evenings) is mostly
# from the early weeks and cannot be separated from them. So the trial judges
# the VOLUME on the whole day and the 17:00 and 23:00 videos before and after
# (does a third video thin out the other two?), and reads the 11:00 slot on
# its own. Rules, metrics and the stop condition are in docs/HACIM_DENEYI.md.
#
# BACK TO TWO from 8 November 2026. The trial (19 October-1 November, 42
# videos against 27) found no difference on any of the four pre-registered
# tests: the day's output at day+2 was 0.90 of the comparison period
# (p=0.37), 50,000+ hits were 4/42 against 5/27, and on the live count both
# periods had seven. The 17:00 and 23:00 median fell 23% at day+2 and 35% at
# day+3 (p=0.38) -- not significant, but past the 30% stop line the rules set
# before the start. A third video bought no measurable reach and cost a clip a
# day by hand plus a thinner idea pool, so the owner returned to 17:00 and
# 23:00. Full output: olcum/hacim_final_2026-11-07_*.txt on claude/hacim-olcum.
PUBLISH_SLOTS_UTC = (17, 23)

# How far ahead the first release must be. The prompts arrive at midnight
# Turkish time (21:00 UTC) and the clips are made straight away, which puts
# them in hand around 22:00 UTC — an hour before the 23:00 slot. Without this
# the batch's first video would go out almost immediately and the day's other
# two would trail it, instead of the batch opening at the day's first slot (11:00
# UTC) the next day.
MIN_LEAD_HOURS = 4

# Typed into the Telegram chat to ask for a performance report.
REPORT_COMMANDS = frozenset({"rapor", "report", "istatistik", "stats"})

# Typed into the Telegram chat to have the unused ideas sent again. Their
# prompts scroll out of reach within a day or two, and an idea nobody can find
# is the same as no idea at all.
PROMPT_COMMANDS = frozenset({"promptlar", "prompt", "fikirler", "fikir", "ideas"})

# Typed into the Telegram chat to see what is waiting to go out and when.
# The number written on a clip is only how it is matched to its idea inside
# one batch; it says nothing about release order, and a leftover from an
# earlier day sits ahead of today's "1". That looked like the numbering had
# gone wrong when it had not, so the real order can now be asked for.
QUEUE_COMMANDS = frozenset({"kuyruk", "queue", "sira", "sıra"})

# How many times a queued video is offered to YouTube before it is given up on.
# It used to be once: a single failure dropped the clip from the queue and the
# only trace left was a Telegram message. On 1 September YouTube answered the
# great hornbill upload with HTTP 409 "Requested entity already exists" — no
# video was created (the channel still held 77, exactly as many as the publish
# record) — and the clip was discarded on that one answer. A refused upload is
# usually momentary; the file id behind it stays valid indefinitely, so there
# is no reason to spend a video on the first bad reply.
MAX_PUBLISH_ATTEMPTS = 3

# Waited out between attempts, multiplied by the attempt number. Retrying two
# minutes later — the poll interval — would spend all three attempts inside six
# minutes on whatever momentary condition caused the first refusal.
RETRY_BACKOFF_MINUTES = 20

# Concepts older than this are no longer offered as a match for an arriving clip.
PENDING_EXPIRY_DAYS = 14

# An empty release queue means the next slot will pass with nothing in it. On
# 18 October the day's 11:00 slot did exactly that: the clips arrived after the
# MIN_LEAD_HOURS cut-off and nobody noticed until the queue was read by hand.
# The operator now hears about it, and keeps hearing about it at this interval
# until a clip is queued -- one message is easy to miss.
EMPTY_QUEUE_REMINDER_MINUTES = 60


def _data_path(name: str, root: Path | None = None) -> Path:
    return (root or find_project_root()) / name


def _read_json(path: Path, default: list) -> list:
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else default
    except json.JSONDecodeError as exc:
        logger.warning("Unreadable %s (%s) — treating as empty", path, exc)
        return default


def _write_json(path: Path, payload: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


# -----------------------------------------------------------------------
# Morning job
# -----------------------------------------------------------------------

def _format_prompt_message(index: int, pair: PromptPair) -> str:
    """Render one concept as a Telegram message.

    The two prompts are sent in <pre> blocks so Telegram offers a tap-to-copy
    on each — the user is on a phone and has to paste them into Flow.
    """
    concept = pair.concept
    # The idea arrives in English because the prompts must be English, but the
    # person filming it reads Turkish and has had to ask what the animal was.
    # Absent on concepts made before the line existed, and on any the model
    # skipped it for -- in both cases the message simply goes out without it.
    turkish = f"🇹🇷 {_escape(concept.turkish)}\n" if concept.turkish else ""
    # EVERY field is escaped, not just the prompts. The creature, shape and
    # material are model-written too, and one "&" or "<" anywhere in them makes
    # Telegram reject the whole message as unparseable HTML.
    return (
        f"🧩 <b>#{index} — {_escape(concept.creature.title())}</b>\n"
        f"<i>{_escape(concept.shape)} · {_escape(concept.material)}</i>\n"
        f"{turkish}\n"
        f"<b>1) Görsel promptu (Text → Image)</b>\n"
        f"<pre>{_escape(pair.text_to_image)}</pre>\n"
        f"<b>2) Video promptu (Image → Video)</b>\n"
        f"<pre>{_escape(pair.image_to_video)}</pre>\n"
        f"⚙️ Flow'da en-boy oranını <b>9:16</b> seç."
    )


# Telegram rejects anything past this with HTTP 400. Messages currently run
# about 3,250 characters, so roughly eighty per cent of the ceiling -- close
# enough that one verbose prompt goes over, and a video prompt has already
# reached 2,213 on its own.
TELEGRAM_LIMIT = 4096


def _split_prompt_message(index: int, pair: PromptPair) -> list[str]:
    """The message, as one part if it fits and two if it does not.

    Split at the boundary between the two prompts rather than by length: each
    prompt sits in a <pre> block for tap-to-copy, and cutting one in half would
    both break the HTML and hand over a prompt that cannot be pasted.
    """
    whole = _format_prompt_message(index, pair)
    if len(whole) <= TELEGRAM_LIMIT:
        return [whole]

    concept = pair.concept
    turkish = f"🇹🇷 {_escape(concept.turkish)}\n" if concept.turkish else ""
    return [
        f"🧩 <b>#{index} — {_escape(concept.creature.title())}</b>\n"
        f"<i>{_escape(concept.shape)} · {_escape(concept.material)}</i>\n"
        f"{turkish}\n"
        f"<b>1) Görsel promptu (Text → Image)</b>\n"
        f"<pre>{_escape(pair.text_to_image)}</pre>",
        f"<b>2) Video promptu (Image → Video)</b> <i>(#{index})</i>\n"
        f"<pre>{_escape(pair.image_to_video)}</pre>\n"
        f"⚙️ Flow'da en-boy oranını <b>9:16</b> seç.",
    ]


def _escape(text: str) -> str:
    """Escape the three characters Telegram's HTML parser cares about."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _recent_batch(hours: float, root: Path | None = None) -> tuple[str, int] | None:
    """The newest batch within *hours* and how many ideas it holds, or None."""
    cutoff = datetime.now(UTC) - timedelta(hours=hours)
    sizes: dict[str, int] = {}
    for entry in _read_json(_data_path(PENDING_FILE, root), []):
        stamp = str(entry.get("batch", ""))
        try:
            if datetime.fromisoformat(stamp) >= cutoff:
                sizes[stamp] = sizes.get(stamp, 0) + 1
        except ValueError:
            continue
    if not sizes:
        return None
    newest = max(sizes)
    return newest, sizes[newest]


def has_recent_batch(hours: float, root: Path | None = None) -> bool:
    """Whether a batch of ideas already went out within *hours*."""
    cutoff = datetime.now(UTC) - timedelta(hours=hours)
    for entry in _read_json(_data_path(PENDING_FILE, root), []):
        try:
            if datetime.fromisoformat(str(entry.get("batch", ""))) >= cutoff:
                return True
        except ValueError:
            continue
    return False


def send_daily_prompts(
    provider: AIProvider,
    *,
    count: int = 1,
    root: Path | None = None,
    skip_if_recent_hours: float = 0,
) -> list[PromptPair]:
    """Generate *count* concepts, send them to Telegram, and hold them pending.

    One concept per run is the normal case: the job fires three times a day and
    each firing is both the idea and the reminder to make it. Choosing between
    several ideas was work without a payoff — nothing in the data said the
    rejected ones would have done worse.
    """
    # The catch-up runs use this: the job gets one shot a night, and twice now
    # Gemini answered 503 to every retry and the whole night was lost. Later
    # runs repeat the attempt and stand down once a batch has landed.
    #
    # A batch that landed SHORT is topped up instead of skipped: on 11, 12 and
    # 16 November Gemini's main model was down, the fallback offered only
    # animals already used, and the night delivered one idea of two while the
    # catch-up runs a few hours later -- when the main model is usually back --
    # stood down because "a batch already went out".
    top_up_batch = ""
    offset = 0
    if skip_if_recent_hours:
        recent = _recent_batch(skip_if_recent_hours, root)
        if recent is not None:
            stamp, made = recent
            if made >= count:
                logger.info("A batch already went out in the last %g hours — nothing to do", skip_if_recent_hours)
                return []
            top_up_batch, offset = stamp, made
            count -= made
            logger.info("Topping up the %s batch: %d more idea(s)", stamp, count)

    # Reopened ideas -- filmed once but unusable, like the three landscape
    # uploads of 11-13 November -- take tonight's places before new ones are
    # invented, so the operator is not handed more ideas than slots.
    reopened = [
        entry for entry in _read_json(_data_path(PENDING_FILE, root), [])
        if entry.get("reopened") and not entry.get("reopened_sent")
        and not entry.get("used_at") and _is_fresh(entry)
    ][:count]
    fresh_count = count - len(reopened)
    pairs = generate_prompt_pairs(provider, count=fresh_count, root=root) if fresh_count > 0 else []

    path = _data_path(PENDING_FILE, root)
    # Concepts accumulate rather than replace. The job runs three times a day
    # and a video made in the evening still has to match the idea sent that
    # morning, which overwriting the file would have thrown away.
    pending = [
        entry for entry in _read_json(path, [])
        if _is_fresh(entry) and (not entry.get("used_at")
                                 # kept so a later top-up still counts it
                                 or (top_up_batch and entry.get("batch") == top_up_batch))
    ]
    # Gemini came up short -- on 29 December its fallback model offered only
    # creatures already on the channel, and the marine iguana went out for the
    # fifth time. Rather than repeat, fill the gap from ideas that were sent
    # earlier but never filmed (not last night's: the operator may still be
    # making those). They go out like reopened ideas, with a note saying why.
    missing = fresh_count - len(pairs)
    if missing > 0 and not top_up_batch:
        taken = {(e.get("batch"), e.get("index")) for e in reopened}
        cutoff = datetime.now(UTC) - timedelta(hours=POOL_MIN_AGE_HOURS)
        pool = [
            e for e in pending
            if not e.get("used_at") and (e.get("batch"), e.get("index")) not in taken
            and not (e.get("reopened") and not e.get("reopened_sent"))
            and _created_before(e, cutoff)
        ]
        for entry in pool[:missing]:
            entry["reopened"] = True
            entry["reopen_note"] = POOL_NOTE
            entry.pop("reopened_sent", None)
            reopened.append(entry)
        if pool[:missing]:
            logger.info("Filled %d idea(s) from the unfilmed pool", len(pool[:missing]))

    # Each batch is numbered from one, because that is what the operator writes
    # on the clips. A running counter would have made tonight's first idea
    # "#11" while the caption still said "1".
    #
    batch = top_up_batch or _fresh_batch_stamp(pending)

    total = len(reopened) + len(pairs)
    if top_up_batch:
        if total:
            notifications.send_message(
                f"➕ <b>Eksik fikir tamamlandı</b> — {total} tane daha.\n"
                "Bu geceki partiye eklendi; numarasıyla gönderebilirsin."
            )
    elif count == 1:
        notifications.send_message(
            "🎬 <b>Sıradaki video</b>\n"
            "Promptları Flow'da çalıştır, çıkan videoyu bu sohbete geri gönder."
        )
    else:
        notifications.send_message(
            f"☀️ <b>Yeni fikirler hazır</b> — {total} tane"
            f"{f' ({len(reopened)} tanesi yeniden çekilecek)' if reopened else ''}.\n"
            f"Beğendiğini Flow'da üret, videoyu bu sohbete geri gönder.\n"
            f"<i>Hangisi olduğunu yazmak için başlığa numarayı ekle.</i>"
        )

    # The record is written whatever Telegram does with the message. When a
    # send raised out of this loop the file was never written at all, so a 400
    # on one idea discarded every idea in the batch -- including ones already
    # on the operator's phone, which they would film and send back to a
    # pipeline holding no matching prompt. A recorded idea nobody sees just
    # expires; a sent idea nobody recorded breaks the video.
    failures: list[str] = []
    reopened_keys = {(e.get("batch"), e.get("index")) for e in reopened}
    for index, entry in enumerate(
        [e for e in pending if (e.get("batch"), e.get("index")) in reopened_keys], start=offset + 1
    ):
        pair = shorts_prompts.render(Concept(**entry["concept"]))
        entry.update(
            batch=batch, index=index, reopened_sent=batch,
            text_to_image=pair.text_to_image, image_to_video=pair.image_to_video,
        )
        try:
            notifications.send_message(
                f"🔁 <b>#{index} yeniden çekilecek</b> — {_escape(pair.concept.creature)}\n"
                # Set by hand when an idea is put back for a reason other than
                # the landscape uploads this path was first written for.
                + _escape(entry.get(
                    "reopen_note",
                    "Önceki yükleme yataydı. Flow'da en-boy oranını 9:16 seç.",
                ))
            )
            for part in _split_prompt_message(index, pair):
                notifications.send_message(part)
        except RuntimeError as exc:
            logger.error("Could not send reopened prompt #%d: %s", index, exc)
            failures.append(f"#{index} {pair.concept.creature}: {exc}")
    for index, pair in enumerate(pairs, start=offset + len(reopened) + 1):
        pending.append({
            "index": index,
            "batch": batch,
            "created_at": batch,
            "concept": asdict(pair.concept),
            "text_to_image": pair.text_to_image,
            "image_to_video": pair.image_to_video,
            # Stamped HERE, where the prompts are written, not at publish.
            # A clip filmed today goes out tomorrow or later, so stamping at
            # publish recorded whichever template happened to be current then
            # and attributed the video to wording it was never made with. One
            # idea queued on 25 September with the old prompt was recorded
            # under the new fingerprint that way, which is enough to make a
            # before/after comparison answer the wrong question.
            "template_version": shorts_prompts.template_version(),
            "idea_version": shorts_prompts.idea_version(),
        })
        try:
            for part in _split_prompt_message(index, pair):
                notifications.send_message(part)
        except RuntimeError as exc:
            # One idea failing is not a reason to drop the rest of the batch.
            logger.error("Could not send prompt #%d: %s", index, exc)
            failures.append(f"#{index} {pair.concept.creature}: {exc}")

    _write_json(path, pending)
    logger.info("Sent %d prompt pair(s); %d now pending", len(pairs), len(pending))

    # Asking for two and delivering one is not a failure the job can see: the
    # concepts that came back were all repeats of the 139 creatures already
    # used, the duplicate filter dropped them, and the run exited successfully
    # having sent half of what it was asked for. On 29 September that happened
    # and the only reason anyone noticed was the operator counting the messages
    # on their phone. Supply is deep enough that one short night costs nothing;
    # a run of them ending in zero ideas would, and silence is how that arrives
    # without warning.
    if len(pairs) < fresh_count:
        try:
            notifications.send_message(
                f"ℹ️ <b>{fresh_count} fikir istendi, {len(pairs)} üretildi.</b>\n"
                "Gemini'nin önerdiği diğerleri daha önce kullanılmış "
                "yaratıklardı ve elendi. Yayın için sorun değil — "
                "kuyruk doluysa etkisi yok. Üst üste tekrarlarsa "
                "konu havuzu daralıyor demektir."
            )
        except RuntimeError:
            logger.error("Could not report the short batch")

    if failures:
        # Reported rather than raised: the batch is on disk and the ideas that
        # did go out are usable. Raising here would mark the run failed and say
        # nothing about which idea was lost.
        detail = "\n".join(f"• {line}" for line in failures)
        try:
            notifications.send_message(
                f"⚠️ <b>{len(failures)} fikir gönderilemedi</b>\n{_escape(detail)}\n\n"
                "Fikirler kuyruğa yazıldı, kaybolmadı."
            )
        except RuntimeError:
            logger.error("Could not report the failed prompts either")
    return pairs


def _fresh_batch_stamp(pending: list[dict]) -> str:
    """A batch stamp no existing entry uses.

    Two batches sharing a stamp would make a caption of "1" ambiguous again,
    which is the whole problem this is fixing.
    """
    existing = {str(entry.get("batch", "")) for entry in pending}
    now = datetime.now(UTC)
    while now.isoformat() in existing:
        now += timedelta(microseconds=1)
    return now.isoformat()


def resend_pending(root: Path | None = None) -> list[PromptPair]:
    """Re-render every unused concept with the current template and resend it.

    The rendered prompts are stored, not regenerated on demand, so a corrected
    template does not reach concepts that were rendered before it. Rather than
    discard perfectly good ideas, they are rebuilt from the concept and sent
    again.
    """
    path = _data_path(PENDING_FILE, root)
    pending = _read_json(path, [])
    unused = [entry for entry in pending if _is_fresh(entry) and not entry.get("used_at")]
    if not unused:
        return []

    # The pool can hold leftovers from several nights, each numbered from one,
    # so Telegram showed "1, 2, 1" and a caption of "1" was ambiguous — it
    # would have matched the newest batch rather than the first idea listed.
    # Resending consolidates everything into one batch numbered 1..N.
    batch = _fresh_batch_stamp(pending)

    pairs: list[PromptPair] = []
    notifications.send_message(
        f"♻️ <b>Promptlar yenilendi</b> — {len(unused)} fikir.\n"
        f"<b>Eski mesajlardaki promptları kullanma</b>, aşağıdakileri kullan.\n"
        f"<i>Videoyu gönderirken açıklamaya numarasını yaz.</i>"
    )
    for index, entry in enumerate(unused, start=1):
        pair = shorts_prompts.render(Concept(**entry["concept"]))
        entry["text_to_image"] = pair.text_to_image
        entry["image_to_video"] = pair.image_to_video
        entry["index"] = index
        entry["batch"] = batch
        notifications.send_message(_format_prompt_message(index, pair))
        pairs.append(pair)

    _write_json(path, pending)
    logger.info("Re-rendered %d pending concept(s)", len(pairs))
    return pairs


# -----------------------------------------------------------------------
# Inbox job
# -----------------------------------------------------------------------

# Week mode: the operator films a whole week of clips at once and does not
# want the nightly ideas piling up in the chat meanwhile -- a new batch would
# also take over the "1, 2" numbering while the week's clips are still being
# sent. data/ideas_pause.json holds {"until": "YYYY-MM-DD"}. Only automatic
# runs are held back, and only while the queue still holds more than
# IDEAS_PAUSE_MIN_QUEUE clips, so the ideas come back two days before it
# would run dry even if the date was set too late.
IDEAS_PAUSE_FILE = "data/ideas_pause.json"
IDEAS_PAUSE_MIN_QUEUE = 4


def ideas_paused(root: Path | None = None, now: datetime | None = None) -> str:
    """Why automatic ideas are on hold right now, or "" when they are not."""
    try:
        pause = json.loads(_data_path(IDEAS_PAUSE_FILE, root).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return ""
    until = str(pause.get("until", ""))
    today = (now or datetime.now(UTC)).date().isoformat()
    if not until or today >= until:
        return ""
    queued = len(_read_json(_data_path(QUEUE_FILE, root), []))
    if queued <= IDEAS_PAUSE_MIN_QUEUE:
        return ""
    return f"haftalık mod: {until} tarihine kadar, kuyrukta {queued} klip var"


POOL_MIN_AGE_HOURS = 36
POOL_NOTE = "Gemini yeni fikir üretemedi; daha önce gelip çekilmemiş bir fikir yeniden gönderiliyor."


def _created_before(entry: dict, cutoff: datetime) -> bool:
    try:
        return datetime.fromisoformat(entry.get("created_at", "")) < cutoff
    except ValueError:
        return False


def _is_fresh(entry: dict) -> bool:
    stamp = entry.get("created_at", "")
    try:
        age = datetime.now(UTC) - datetime.fromisoformat(stamp)
    except ValueError:
        return True  # an unparseable date should not silently drop a concept
    return age.days <= PENDING_EXPIRY_DAYS


def match_pending(caption: str, pending: list[dict]) -> dict | None:
    """Choose which pending concept an arriving video belongs to.

    Matching order: an explicit number in the caption, then a creature named in
    it, then the most recent concept. The last case is what makes the common
    path work — send a video with no caption at all and it still publishes.

    Concepts already published are skipped. Without that, sending three
    uncaptioned videos in one day matched all three to the same concept and
    published them under one title.
    """
    fresh = [entry for entry in pending if _is_fresh(entry) and not entry.get("used_at")]
    if not fresh:
        return None

    lowered = caption.lower()

    numbers = re.findall(r"\d+", caption)
    if numbers:
        wanted = int(numbers[0])
        # A number means "the Nth idea of this morning's batch", which is what
        # the operator is looking at when labelling the clips. Older ideas keep
        # their own numbering and stay reachable by naming the creature, but
        # they must not win a bare "1" against today's first idea.
        newest = max((str(entry.get("batch", "")) for entry in fresh), default="")
        for entry in fresh:
            if str(entry.get("batch", "")) == newest and entry.get("index") == wanted:
                return entry
        for entry in fresh:
            if entry.get("index") == wanted:
                return entry

    for entry in fresh:
        creature = str(entry.get("concept", {}).get("creature", "")).lower()
        if creature and creature in lowered:
            return entry

    return fresh[-1]


# How far back to look when telling the model which hooks are already spent.
RECENT_HOOK_WINDOW = 8


def _recent_hooks(root: Path | None = None) -> list[str]:
    """The hooks burned onto the most recent videos, newest last."""
    history = _read_json(_data_path(PUBLISHED_FILE, root), [])
    hooks = [str(record.get("hook", "")).strip() for record in history[-RECENT_HOOK_WINDOW:]]
    return [hook for hook in hooks if hook]


def _record_published(entry: dict, root: Path | None = None) -> Path:
    path = _data_path(PUBLISHED_FILE, root)
    history = _read_json(path, [])
    history.append(entry)
    return _write_json(path, history)


def process_inbox(provider: AIProvider, *, root: Path | None = None) -> list[dict]:
    """Take in whatever Telegram is holding and release whatever is due.

    Returns one record per video actually published, which is usually not the
    video that just arrived: clips are queued on arrival and go out at their
    slot. Both halves run on every poll of the watch loop, which is what keeps
    release times accurate to a couple of minutes despite GitHub starting
    scheduled jobs hours late.
    """
    root = root or find_project_root()

    # The two halves are independent and must stay that way. Reading the inbox
    # used to run first and uncaught: one failed Telegram fetch took the whole
    # poll down, so a video whose slot had arrived sat in the queue instead of
    # going out. Releasing is the half with a deadline, so it always runs.
    intake_failure: Exception | None = None
    try:
        _accept_incoming(provider, root)
    except (RuntimeError, OSError) as exc:
        logger.exception("Reading the Telegram inbox failed")
        intake_failure = exc

    records = publish_due(provider, root)
    remind_if_queue_empty(root)

    # Re-raised after releasing so the watch loop still reports the outage —
    # swallowing it would make a broken inbox look like a quiet one.
    if intake_failure is not None:
        raise intake_failure
    return records


def _accept_incoming(provider: AIProvider, root: Path) -> list[dict]:
    """Queue every video waiting in Telegram. Returns the queued items."""
    offset = telegram_inbox.load_offset(root)
    updates = telegram_inbox.fetch_updates(offset)

    if not updates:
        logger.debug("Nothing waiting in Telegram")
        return []

    # Acknowledge immediately: Telegram replays unconfirmed updates, and a
    # crash mid-upload must not make the next run upload the same clip again.
    telegram_inbox.save_offset(max(u.get("update_id", 0) for u in updates) + 1, root)

    # A typed command is handled before videos so asking for a report never
    # depends on having sent a clip.
    commands = telegram_inbox.extract_commands(updates)
    if REPORT_COMMANDS.intersection(commands):
        _send_report(root)
    if PROMPT_COMMANDS.intersection(commands):
        _resend_prompts(root)
    if QUEUE_COMMANDS.intersection(commands):
        _send_queue(root)

    videos = telegram_inbox.extract_videos(updates)
    if not videos:
        logger.info("Updates contained no video")
        return []

    pending = _read_json(_data_path(PENDING_FILE, root), [])
    queued: list[dict] = []

    # Sorted by caption so "1", "2", "3" claim the day's slots in that order
    # however Telegram happened to deliver them.
    for video in sorted(videos, key=lambda v: _caption_order(v.caption)):
        try:
            queued.append(enqueue(video, pending, root))
        except telegram_inbox.VideoTooLargeError as exc:
            notifications.send_message(f"⚠️ <b>Video alınamadı</b>\n{_escape(str(exc))}")
        except ClipRejected as exc:
            logger.warning("Clip rejected: %s", exc)
            notifications.send_message(f"⛔ <b>Klip sıraya alınmadı</b>\n{_escape(str(exc))}")
        except RuntimeError as exc:
            logger.exception("Queueing failed")
            notifications.send_message(f"❌ <b>Sıraya alınamadı</b>\n{_escape(str(exc))}")

    # Which concepts got used has to outlive this run, or the next video
    # reuses one that is already waiting in the queue.
    if queued:
        _write_json(_data_path(PENDING_FILE, root), pending)
    return queued


def _caption_order(caption: str) -> tuple[int, str]:
    """Sort key putting a numbered caption first, in numeric order."""
    numbers = re.findall(r"\d+", caption)
    return (int(numbers[0]), caption) if numbers else (10**6, caption)


# -----------------------------------------------------------------------
# Release queue
# -----------------------------------------------------------------------

def next_slot(taken: list[datetime], now: datetime | None = None) -> datetime:
    """The next release time not already claimed by a queued video.

    Slots fill forward: three clips sent in one morning take today's three
    remaining slots, and anything beyond that rolls into the following days
    rather than going out together.
    """
    now = now or datetime.now(UTC)
    earliest = now + timedelta(hours=MIN_LEAD_HOURS)
    claimed = {slot.replace(second=0, microsecond=0) for slot in taken}
    day = now.date()
    for offset in range(14):  # a fortnight is far past any sane backlog
        for hour in sorted(PUBLISH_SLOTS_UTC):
            candidate = datetime.combine(
                day + timedelta(days=offset), time(hour=hour), tzinfo=UTC
            )
            if candidate >= earliest and candidate not in claimed:
                return candidate
    # Every slot for two weeks is spoken for, which means something is wrong
    # upstream; releasing now beats holding the video indefinitely.
    return now


def _queued_times(queue: list[dict]) -> list[datetime]:
    times: list[datetime] = []
    for item in queue:
        try:
            times.append(datetime.fromisoformat(item["publish_at"]))
        except (KeyError, ValueError):
            continue
    return times


def _slot_label(moment: datetime) -> str:
    """"26.08 23:00 UTC (02:00 TRT)" — both clocks, because the schedule is
    kept in UTC and read by someone living in UTC+3."""
    return (
        f"{moment.strftime('%d.%m %H:%M')} UTC "
        f"({(moment + timedelta(hours=3)).strftime('%H:%M')} TRT)"
    )


def _position_line(queue: list[dict], item: dict) -> str:
    """Where this clip sits in the real release order, and what is ahead.

    Without it the notice reads as though the clip written "1" should go out
    first, when a leftover from an earlier day can hold the slot in front of
    it. Empty when nothing is ahead: there is no order to explain.
    """
    ordered = sorted(queue, key=lambda entry: entry.get("publish_at", ""))
    ahead = [
        entry for entry in ordered
        if entry.get("publish_at", "") < item["publish_at"]
    ]
    if not ahead:
        return ""
    names = ", ".join(_escape(entry["concept"]["creature"]) for entry in ahead[-2:])
    return f"\nKuyrukta <b>{len(ahead) + 1}.</b> sıra — önünde: {names}"


class ClipRejected(RuntimeError):
    """A clip that must not be queued; the message is shown to the operator."""


def _video_size(path: Path) -> tuple[int, int] | None:
    """(width, height) of the first video stream, or None if it cannot be read.

    Uses the ffmpeg binary that imageio-ffmpeg ships, which the inbox workflow
    already installs for the hook overlay. Rotation metadata is honoured: a
    phone clip stored 1280x720 with a 90-degree rotation plays upright.
    """
    try:
        import imageio_ffmpeg
        import subprocess

        result = subprocess.run(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-i", str(path)],
            capture_output=True, text=True, timeout=60,
        )
    except Exception as exc:  # noqa: BLE001 - a missing probe must not block publishing
        logger.warning("Could not measure %s: %s", path.name, exc)
        return None
    return _parse_video_size(result.stderr)


def _parse_video_size(probe: str) -> tuple[int, int] | None:
    size = None
    for line in probe.splitlines():
        if "Video:" in line and size is None:
            found = re.search(r"\b(\d{2,5})x(\d{2,5})\b", line)
            if found:
                size = (int(found.group(1)), int(found.group(2)))
    if size is None:
        return None
    rotation = re.search(r"(?:rotate\s*:\s*|rotation of )(-?\d+)", probe)
    if rotation and abs(int(rotation.group(1))) % 180 == 90:
        size = (size[1], size[0])
    return size


def _is_landscape(width: int, height: int) -> bool:
    return width > 0 and height > 0 and width > height


_LANDSCAPE_MESSAGE = (
    "Video yatay ({w}x{h}). Shorts akışına yalnızca dikey video girer; "
    "11–13 Kasım'daki üç yatay video 15–76 izlenmede kaldı. "
    "Flow'da en-boy oranını 9:16 seçip yeniden üretin ve tekrar gönderin."
)


def _known_file_ids(root: Path) -> set[str]:
    """Every file id already queued or published, by both id kinds."""
    seen: set[str] = set()
    for name in (QUEUE_FILE, PUBLISHED_FILE):
        for item in _read_json(_data_path(name, root), []):
            for key in ("file_id", "file_unique_id"):
                if item.get(key):
                    seen.add(str(item[key]))
    return seen


def _check_clip(video: telegram_inbox.IncomingVideo, root: Path) -> None:
    """Refuse a clip that was already used or that is not vertical.

    10 November: two overlapping inbox rounds read the same message and the
    windmill clip went out a second time as the music box. A re-used clip is
    the repetitive content YouTube demotes, so the same file is never queued
    twice, whatever caption it carries.
    """
    known = _known_file_ids(root)
    if video.file_id in known or (video.file_unique_id and video.file_unique_id in known):
        raise ClipRejected("Bu klip zaten kuyrukta ya da yayınlandı; ikinci kez sıraya alınmadı.")

    width, height = video.width, video.height
    if not (width and height):
        # Sent as a document: measure the file itself.
        with tempfile.TemporaryDirectory() as workspace:
            clip = Path(workspace) / "probe.mp4"
            try:
                telegram_inbox.download_file(video.file_id, video.file_size, clip)
            except telegram_inbox.VideoTooLargeError:
                raise
            except RuntimeError as exc:
                logger.warning("Could not fetch the clip to measure it: %s", exc)
                return
            size = _video_size(clip)
        if size is None:
            return
        width, height = size
    if _is_landscape(width, height):
        raise ClipRejected(_LANDSCAPE_MESSAGE.format(w=width, h=height))


def enqueue(video: telegram_inbox.IncomingVideo, pending: list[dict], root: Path) -> dict:
    """Match an arriving clip to a concept and hold it for its release slot."""
    _check_clip(video, root)
    entry = match_pending(video.caption, pending)
    if entry is None:
        raise RuntimeError(
            "No pending concept to attach this video to. Run the prompt job first, "
            "or send the video within two weeks of receiving its prompt."
        )

    path = _data_path(QUEUE_FILE, root)
    queue = _read_json(path, [])
    publish_at = next_slot(_queued_times(queue))

    item = {
        "queued_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "publish_at": publish_at.isoformat(timespec="seconds"),
        "file_id": video.file_id,
        "file_unique_id": video.file_unique_id,
        "file_size": video.file_size,
        "caption": video.caption,
        "concept": entry["concept"],
        # Carried through so the fingerprints survive to the publish record.
        "template_version": entry.get("template_version", ""),
        "idea_version": entry.get("idea_version", ""),
    }
    queue.append(item)
    _write_json(path, queue)

    # Retire the concept now rather than at publish time: the next clip in the
    # same batch must not match it again while this one is still waiting.
    entry["used_at"] = item["queued_at"]

    concept = Concept(**entry["concept"])
    notifications.send_message(
        f"🗓 <b>Sıraya alındı</b> — {_escape(concept.creature)}\n"
        f"Yayın saati: <b>{_slot_label(publish_at)}</b>"
        f"{_position_line(queue, item)}"
    )
    logger.info("Queued %s for %s", concept.creature, publish_at.isoformat())
    return item


def publish_due(provider: AIProvider, root: Path | None = None) -> list[dict]:
    """Publish every queued video whose slot has arrived."""
    root = root or find_project_root()
    path = _data_path(QUEUE_FILE, root)
    queue = _read_json(path, [])
    if not queue:
        return []

    now = datetime.now(UTC)
    records: list[dict] = []
    remaining: list[dict] = []

    for item in queue:
        try:
            due = datetime.fromisoformat(item["publish_at"]) <= now
        except (KeyError, ValueError):
            due = True  # an unreadable slot must not strand the video forever
        if not due:
            remaining.append(item)
            continue
        if _already_published(item, root):
            # 21 October: a publish that succeeded was retried and the field
            # cricket went out twice. Dropped, not retried.
            logger.warning("Skipped %s: this clip is already published", item.get("file_id"))
            notifications.send_message(
                f"⛔ <b>{_escape(item.get('concept', {}).get('creature', 'video'))}</b> "
                "yayınlanmadı: aynı klip daha önce yayınlanmış."
            )
            continue
        try:
            records.append(_publish_queued(item, provider, root))
        except ClipRejected as exc:
            notifications.send_message(
                f"⛔ <b>{_escape(item.get('concept', {}).get('creature', 'video'))}</b> "
                f"yayınlanmadı ve kuyruktan çıkarıldı\n{_escape(str(exc))}"
            )
        except telegram_inbox.VideoTooLargeError as exc:
            # Not retried: the clip is over Telegram's download ceiling and
            # will be just as large on the next attempt.
            notifications.send_message(f"⚠️ <b>Video alınamadı</b>\n{_escape(str(exc))}")
        except RuntimeError as exc:
            logger.exception("Publishing failed")
            retry = _schedule_retry(item, now)
            if retry is not None:
                remaining.append(retry)
            _report_failure(item, exc, retry)

    # Written whatever happened, so an item that used up its attempts is gone
    # and a retry keeps its new slot.
    _write_json(path, remaining)
    return records


def _already_published(item: dict, root: Path) -> bool:
    ids = {str(item[k]) for k in ("file_id", "file_unique_id") if item.get(k)}
    if not ids:
        return False
    for record in _read_json(_data_path(PUBLISHED_FILE, root), []):
        if ids & {str(record[k]) for k in ("file_id", "file_unique_id") if record.get(k)}:
            return True
    return False


def _schedule_retry(item: dict, now: datetime) -> dict | None:
    """The same item moved to a later slot, or None once attempts run out."""
    attempts = int(item.get("attempts", 0)) + 1
    if attempts >= MAX_PUBLISH_ATTEMPTS:
        return None
    retry = dict(item)
    retry["attempts"] = attempts
    # Kept so the record still shows when the clip was meant to go out; the
    # working slot moves, the intent does not.
    retry.setdefault("first_publish_at", item.get("publish_at", ""))
    retry["publish_at"] = (
        now + timedelta(minutes=RETRY_BACKOFF_MINUTES * attempts)
    ).isoformat(timespec="seconds")
    return retry


def _report_failure(item: dict, exc: Exception, retry: dict | None) -> None:
    """Say what failed and whether the video is still coming. Never raises."""
    creature = _escape(item.get("concept", {}).get("creature", "video"))
    if retry is None:
        tail = (
            f"<b>{creature}</b> {MAX_PUBLISH_ATTEMPTS} denemede yayınlanamadı, "
            "kuyruktan çıkarıldı."
        )
    else:
        tail = (
            f"<b>{creature}</b> tekrar denenecek — "
            f"{_slot_label(datetime.fromisoformat(retry['publish_at']))} "
            f"({retry['attempts']}/{MAX_PUBLISH_ATTEMPTS})."
        )
    try:
        notifications.send_message(
            f"❌ <b>Yükleme başarısız</b>\n{_escape(str(exc))}\n\n{tail}"
        )
    except Exception:  # noqa: BLE001 - a silent failure would hide the retry
        logger.exception("Could not report the publishing failure")


def _publish_queued(item: dict, provider: AIProvider, root: Path) -> dict:
    """Fetch a queued clip from Telegram and publish it."""
    concept = Concept(**item["concept"])
    metadata = generate_metadata(provider, concept, recent_hooks=_recent_hooks(root))
    title, description = metadata.youtube()

    with tempfile.TemporaryDirectory() as workspace:
        destination = Path(workspace) / "short.mp4"
        telegram_inbox.download_file(item["file_id"], int(item.get("file_size", 0)), destination)
        size = _video_size(destination)
        if size and _is_landscape(*size):
            raise ClipRejected(_LANDSCAPE_MESSAGE.format(w=size[0], h=size[1]))
        destination = _burn_hook(destination, metadata.hook)
        # Published straight to public: the clip is reviewed in Flow before it
        # is ever sent to the bot, so a private-first step adds no second look —
        # it only left videos stranded unlisted when publishing was forgotten.
        result = youtube_uploader.upload_video(
            destination,
            title,
            description,
            tags=metadata.youtube_tags(),
            privacy="public",
            made_for_kids=False,
        )
        # Instagram is attempted while the file is still on disk, but only
        # after YouTube has the video: a Reels failure must not cost the upload
        # that already worked.
        reel_url, reel_media_id = _publish_to_instagram(destination, metadata.instagram())

    youtube_id = result.get("id", "")

    # upload_video declares containsSyntheticMedia, but YouTube never reports
    # that field back, so data/ai_declared.json is the only thing that knows.
    # Written here as well as by the backfill, or every freshly published
    # video reads as undeclared forever -- which is exactly what the YPP
    # preflight found on 14 October: 150 of 158, the gap being the eight
    # videos published since the uploader started declaring.
    if youtube_id:
        try:
            declared = video_metadata.load_declared(root)
            if youtube_id not in declared:
                declared.add(youtube_id)
                video_metadata.save_declared(root, declared)
        except Exception:  # noqa: BLE001 - a bookkeeping miss must not cost the publish
            logger.exception("Could not record the AI declaration for %s", youtube_id)

    record = {
        "published_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "creature": concept.creature,
        # The object, alongside the creature. Search tells us the audience
        # arrives on "steampunk", "automata", "bronze", "brass", "titanium",
        # "cylinder", "locks" -- material and shape words, with one creature
        # name in the whole list. The pipeline has always varied these and
        # nothing has ever been able to ask whether they matter, because only
        # the creature reached the record.
        "material": concept.material,
        "shape": concept.shape,
        "title": title,
        "youtube_video_id": youtube_id,
        "youtube_url": f"https://youtube.com/watch?v={youtube_id}",
        "instagram_url": reel_url,
        # Stored so reports can fetch insights without searching the account's
        # media for a matching permalink.
        "instagram_media_id": reel_media_id,
        "instagram_caption": metadata.instagram(),
        "tiktok_caption": metadata.tiktok(),
        "size_mb": round(int(item.get("file_size", 0)) / (1024 * 1024), 1),
        # Kept so the clip can be fetched again long after publishing — the
        # long-form compilations are cut from these. Telegram file ids stay
        # valid indefinitely and are useless without the bot token, and the
        # release queue has always carried them in this public repository, so
        # recording them here adds no exposure and removes the need to dig
        # through git history for every clip.
        "file_id": item.get("file_id", ""),
        "file_unique_id": item.get("file_unique_id", ""),
        # When the clip arrived versus when it went out, so a slot's effect on
        # reach can be read back from the record.
        "queued_at": item.get("queued_at", ""),
        "hook": metadata.hook,
        # Which videos carried the corner badge. Empty since it was switched
        # off, and kept so the before/after split stays readable in the record.
        "badge": "",
        # Which wording produced this video. Template changes are tested by
        # comparing videos before and after, which is guesswork without a
        # marker on each record.
        # The stamp from when the prompts were written, falling back to the
        # current one for clips queued before this was recorded.
        "template_version": (
            item.get("template_version") or shorts_prompts.template_version()
        ),
        # And which wording chose the subject. Separate from the above because
        # they change independently: the 24 August subject rule left
        # template_version untouched, so nothing on the record distinguished the
        # videos it produced.
        "idea_version": item.get("idea_version") or shorts_prompts.idea_version(),
    }
    _record_published(record, root)

    instagram_line = f"📸 Instagram: {reel_url}\n" if reel_url else ""
    notifications.send_message(
        f"✅ <b>Yayınlandı</b>\n\n"
        f"<b>{_escape(title)}</b>\n"
        f"▶️ {record['youtube_url']}\n"
        f"{instagram_line}"
    )

    # TikTok has no automated path yet: its API cannot post publicly before the
    # developer audit clears. The caption is sent as its own tap-to-copy message
    # so the clip — already in this chat — can be posted by hand in seconds.
    notifications.send_message(
        f"🎵 <b>TikTok açıklaması</b> — kopyala, videoyu elle yükle\n\n"
        f"<pre>{_escape(metadata.tiktok())}</pre>"
    )
    return record


CHANNEL_HANDLE = "@unfoldableslab"

# The corner badge — the series number and the handle, drawn over every frame —
# ran from video 43 to 62 and is now off.
#
# It was added on the theory that nothing on screen told a viewer a channel
# existed. Twenty videos later it has never shown a benefit, and both readings
# of the data point the other way: subscribers per thousand views went 0.36 ->
# 0.24 and likes per thousand 4.13 -> 3.80. Neither is conclusive — the badged
# videos are newer and have had less time to collect subscribers — but the one
# thing the badge was supposed to improve is the one thing that did not
# improve, twice measured.
#
# The overlay code keeps its optional badge argument so the idea can be
# retested properly if there is ever a reason to. `badge` stays in the
# published record, now empty, so the before/after split stays readable.


def _burn_hook(clip: Path, hook: str, badge: str = "") -> Path:
    """Return the clip with its hook drawn on, or untouched on failure.

    A missing overlay costs some reach; refusing to publish would cost the
    whole video, so every problem here falls back to the original file.
    """
    if not hook and not badge:
        return clip
    try:
        return video_overlay.add_hook(clip, clip.with_name("hooked.mp4"), hook, badge)
    except (video_overlay.OverlayUnavailable, OSError) as exc:
        logger.warning("Publishing without the overlays: %s", exc)
        return clip


def _latest_batch_has_unmade_idea(root: Path) -> bool:
    """Whether the newest batch of ideas still has one nobody has filmed.

    Only the newest batch counts. Older leftovers -- an idea passed over on
    purpose, like the water pump of 29 October -- would otherwise keep the
    reminder going for days about something the operator chose not to make.
    """
    pending = _read_json(_data_path(PENDING_FILE, root), [])
    batches = [str(entry.get("batch", "")) for entry in pending]
    if not batches:
        return False
    newest = max(batches)
    return any(
        str(entry.get("batch", "")) == newest and not entry.get("used_at")
        for entry in pending
    )


def remind_if_queue_empty(root: Path, now: datetime | None = None) -> bool:
    """Tell the operator the queue is empty, at most once an hour.

    Only while there is something to film. At two a day the queue empties
    every evening after the 17:00 video goes out and stays empty until the
    night's ideas arrive; an hourly "queue empty" through those hours, about
    nothing the operator could act on, is noise that teaches them to ignore
    the one that matters (8 November). Once the ideas land, the reminders run
    hourly again, night included.

    Returns whether a reminder went out. Never raises: a reminder that failed
    must not stop the watch loop, which also publishes.
    """
    now = now or datetime.now(UTC)
    alert_path = _data_path(QUEUE_ALERT_FILE, root)
    try:
        queue = _read_json(_data_path(QUEUE_FILE, root), [])
        if queue:
            # Something is waiting again: forget the last reminder, so the next
            # time the queue runs dry the operator hears at once.
            if alert_path.exists():
                alert_path.unlink()
            return False

        if not _latest_batch_has_unmade_idea(root):
            return False

        last = None
        if alert_path.exists():
            try:
                stamp = json.loads(alert_path.read_text(encoding="utf-8")).get("last_alert_at")
                last = datetime.fromisoformat(stamp) if stamp else None
            except (json.JSONDecodeError, ValueError, AttributeError):
                last = None
        if last is not None and now - last < timedelta(minutes=EMPTY_QUEUE_REMINDER_MINUTES):
            return False

        # The first slot a clip sent now could still make, given the lead time.
        reachable = next_slot([], now)
        notifications.send_message(
            "⚠️ <b>Yayın kuyruğu boş</b>\n"
            "Bekleyen video yok. Şimdi gönderilen klip en erken "
            f"<b>{_slot_label(reachable)}</b> yayınına girer "
            f"(klip yayından en az {MIN_LEAD_HOURS} saat önce gelmeli).\n"
            f"Kuyruğa video gelene kadar her {EMPTY_QUEUE_REMINDER_MINUTES} dakikada bir hatırlatacağım."
        )
        alert_path.parent.mkdir(parents=True, exist_ok=True)
        alert_path.write_text(
            json.dumps({"last_alert_at": now.isoformat(timespec="seconds")}) + "\n",
            encoding="utf-8",
        )
        return True
    except (RuntimeError, OSError, ValueError):
        logger.exception("Could not send the empty-queue reminder")
        return False


def _send_queue(root: Path) -> None:
    """Answer a /kuyruk command. Never raises — the same rule as the other
    commands: an answer nobody asked for must not stop a waiting publish."""
    try:
        queue = sorted(
            _read_json(_data_path(QUEUE_FILE, root), []),
            key=lambda entry: entry.get("publish_at", ""),
        )
        if not queue:
            notifications.send_message(
                "🗓 <b>Yayın kuyruğu boş</b>\nBekleyen video yok."
            )
            return
        lines = [f"🗓 <b>Yayın kuyruğu</b> — {len(queue)} video\n"]
        for index, entry in enumerate(queue, 1):
            moment = datetime.fromisoformat(entry["publish_at"])
            creature = _escape(entry["concept"]["creature"])
            lines.append(f"{index}. <b>{creature}</b> — {_slot_label(moment)}")
        notifications.send_message("\n".join(lines))
    except (RuntimeError, OSError, KeyError, ValueError):
        logger.exception("Could not send the queue")


def _resend_prompts(root: Path) -> None:
    """Answer a /promptlar command. Never raises — a failed resend must not
    stop a video waiting behind it from being published."""
    try:
        pairs = resend_pending(root)
        if not pairs:
            notifications.send_message(
                "📭 <b>Havuzda kullanılmamış fikir yok.</b>\n"
                "Bu gece yenileri gelecek."
            )
        logger.info("Resent %d pending prompt(s)", len(pairs))
    except (RuntimeError, OSError) as exc:
        logger.warning("Resend failed: %s", exc)
        notifications.send_message(f"⚠️ <b>Promptlar gönderilemedi</b>\n{_escape(str(exc))}")


def _send_report(root: Path) -> None:
    """Answer a /rapor command. Never raises — a failed report must not stop
    the video waiting behind it from being published."""
    from . import reporting

    try:
        reporting.send_report(root)
        logger.info("Sent a performance report")
    except (RuntimeError, OSError) as exc:
        logger.warning("Report failed: %s", exc)
        notifications.send_message(f"⚠️ <b>Rapor hazırlanamadı</b>\n{_escape(str(exc))}")


def _publish_to_instagram(video_path: Path, caption: str) -> tuple[str, str]:
    """Publish the clip as a Reel and return ``(link, media_id)``.

    Both are "" when nothing was published. Instagram fetches the video from a
    URL rather than accepting an upload, so the clip is staged publicly for the
    duration of the call and removed again. Every failure here is reported and
    swallowed — the video is already on YouTube by this point.
    """
    if not (os.getenv("IG_USER_ID") and os.getenv("IG_ACCESS_TOKEN")):
        logger.info("Instagram credentials not set — skipping Reels")
        return "", ""

    staged = None
    try:
        staged = media_host.stage(video_path, name="short.mp4")
        reel = instagram_uploader.publish_reel(staged.url, caption)
        link = reel.permalink or f"https://instagram.com/reel/{reel.media_id}"
        return link, reel.media_id
    except (instagram_uploader.InstagramError, media_host.HostingError) as exc:
        logger.warning("Instagram publish failed: %s", exc)
        notifications.send_message(
            f"⚠️ <b>Instagram'a yüklenemedi</b> (YouTube tamam)\n{_escape(str(exc))}"
        )
        return "", ""
    finally:
        if staged is not None:
            media_host.unstage(staged)
