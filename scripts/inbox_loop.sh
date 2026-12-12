#!/usr/bin/env bash
# Watch Telegram for finished videos, continuously, for most of a run.
#
# The job used to be a single check on a */15 cron. GitHub does not honour that
# on this repository: the runs arrived 2-3 hours apart, so a video sent just
# after one check waited hours for the next. Instead of asking for a schedule
# GitHub will not keep, one run now stays alive and polls. Runs are scheduled
# far enough apart that a delayed start still overlaps the previous run, and
# the concurrency group queues rather than drops them, so coverage stays
# continuous even when GitHub fires late.
#
# Nothing here may exit on a single bad poll. Ending the watch early would put
# the next video back on the mercy of the schedule.
set -uo pipefail

POLL_SECONDS="${POLL_SECONDS:-120}"
# Stops well inside the six-hour ceiling GitHub kills a job at.
RUN_SECONDS="${RUN_SECONDS:-19800}" # 5h30m
# Consecutive failed polls before the chat hears of it (3 x 2 min = ~6 min).
FAIL_REPORT_AFTER="${FAIL_REPORT_AFTER:-3}"
BRANCH="${GITHUB_REF_NAME:-main}"
SELF="${BASH_SOURCE[0]}"

# Refreshing the checkout updates this file on disk, but bash has already
# parsed the loop below and keeps running the old version for the whole five
# and a half hours. A fix pushed mid-run therefore did nothing, which is how a
# corrected queue bug still lost a second batch of videos. Re-exec instead.
self_fingerprint() {
    sha1sum "$SELF" 2>/dev/null | cut -d' ' -f1
}

git config user.name  "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
# The idea job writes the pending-ideas file too. Merged as JSON rather than
# text, so a push racing ours cannot leave both sides stuck on a conflict
# (21 October). See src/channel_ops/state_merge.py.
git config merge.shorts-state.driver "python3 src/channel_ops/state_merge.py %O %A %B %P"

notify() {
    curl -sS -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d chat_id="${TELEGRAM_CHAT_ID}" \
        -d parse_mode=HTML \
        --data-urlencode "text=$1" > /dev/null || true
}

# The reading cursor and the publish record live in the repository, so they
# have to be committed as they change rather than at the end: if the job is
# cancelled with an uncommitted cursor, Telegram replays the video and it is
# published twice.
save_state() {
    # Everything under data/ rather than a list of names. The list silently
    # omitted shorts_queue.json when the release queue was added, so every
    # queued video was wiped by the next refresh and three clips were lost.
    # A new state file must not be able to go missing the same way.
    git add data/
    if git diff --cached --quiet; then
        return 0
    fi
    git commit -q -m "chore: telegram imleci ve yayın kaydını güncelle"
    git pull -q --rebase --autostash origin "$BRANCH" && git push -q origin "HEAD:$BRANCH"
}

# A run lasts five and a half hours, but the checkout is from the second it
# started. Anything pushed in between — a corrected concept, a fixed bug — was
# invisible to it, and an idea restored to the pool mid-run would have been
# missed entirely, matching the arriving video to the wrong concept and
# publishing it under the wrong title. Refresh before every poll.
refresh() {
    git fetch -q origin "$BRANCH" || return 1
    # Rebase, not reset --hard. If save_state's push lost a race its commit is
    # still only local, and resetting would throw away a queued video along
    # with it. On a conflict the local state is kept and the next round tries
    # again — dropping work is never the safer choice here.
    if ! git rebase -q --autostash "origin/$BRANCH"; then
        git rebase --abort 2>/dev/null || true
        return 1
    fi
}

# The nightly ideas job is on a cron GitHub ran up to six hours late in early
# November, which left the morning slot without a clip. This loop is awake
# around the clock anyway, so it asks for the ideas itself once the evening
# window opens (20:30 UTC, 23:30 Turkish time). Asking is harmless: the job is
# told to stand down if ideas went out in the last few hours, so the cron run,
# this request and the next loop's request can all arrive and only the first
# sends anything.
IDEAS_FROM_UTC="${IDEAS_FROM_UTC:-2030}"
ideas_requested=""

# Set by the workflow when it could not queue the next round (GitHub 500s on
# 1 December broke the chain for ~20 hours). Retried every poll until it works.
successor_pending="${SUCCESSOR_PENDING:-0}"

request_successor() {
    [ "$successor_pending" = "1" ] || return 0
    if gh workflow run shorts-inbox.yml --ref "$BRANCH" > /dev/null 2>&1; then
        echo "Sıradaki tur istendi."
        successor_pending=0
    fi
}

request_ideas() {
    local now today
    now=$(date -u +%H%M)
    today=$(date -u +%F)
    (( 10#$now >= 10#$IDEAS_FROM_UTC )) || return 0
    [ "$ideas_requested" = "$today" ] && return 0
    if gh workflow run shorts-prompts.yml --ref "$BRANCH" -f skip_if_recent=4 > /dev/null 2>&1; then
        echo "Gece fikir işi istendi."
        ideas_requested="$today"
    else
        echo "Gece fikir işi istenemedi; sonraki turda tekrar denenecek."
    fi
}

# The Instagram backlog job (instagram-backfill.yml) is on a 10:43 UTC cron,
# but GitHub fired it at 03:4x on both 11 and 12 December, outside the window
# it posts in, so nothing went out. This loop is awake all day: ask for it
# once a UTC day inside the window. The job itself still refuses a second
# post on the same day, so an extra request costs nothing.
BACKFILL_FROM_UTC="${BACKFILL_FROM_UTC:-1045}"
BACKFILL_UNTIL_UTC="${BACKFILL_UNTIL_UTC:-1400}"
backfill_requested=""
request_backfill() {
    local now today
    now=$(date -u +%H%M)
    today=$(date -u +%F)
    (( 10#$now >= 10#$BACKFILL_FROM_UTC && 10#$now < 10#$BACKFILL_UNTIL_UTC )) || return 0
    [ "$backfill_requested" = "$today" ] && return 0
    if gh workflow run instagram-backfill.yml --ref "$BRANCH" > /dev/null 2>&1; then
        echo "Instagram arşiv paylaşımı istendi."
        backfill_requested="$today"
    fi
}

deadline=$(( SECONDS + RUN_SECONDS ))
failing=0
reported=0
started_as="$(self_fingerprint)"

echo "Telegram dinleniyor: her ${POLL_SECONDS} saniyede bir, ${RUN_SECONDS} saniye boyunca."

while (( SECONDS < deadline )); do
    # Hard reset is safe here: everything this job produces is committed by
    # save_state at the end of the previous iteration, so there is never work
    # in the tree worth keeping.
    refresh || echo "Depo tazelenemedi; bu tur onceki kopyayla calisiyor."

    # A newer version of this script is on disk: hand the rest of the run over
    # to it rather than spending hours on the version that was fixed.
    if [ -n "$started_as" ] && [ "$(self_fingerprint)" != "$started_as" ]; then
        remaining=$(( deadline - SECONDS ))
        if (( remaining > POLL_SECONDS )); then
            echo "Betik guncellendi; kalan ${remaining} saniye yeni surumle surdurulecek."
            RUN_SECONDS="$remaining" exec bash "$SELF"
        fi
        echo "Betik guncellendi ama tur bitmek uzere; siradaki tur devralacak."
        break
    fi

    if python -m channel_ops shorts-inbox; then
        if (( reported )); then
            notify "✅ Gelen kutusu tekrar çalışıyor."
        fi
        failing=0
        reported=0
    else
        failing=$(( failing + 1 ))
        # A single failed poll is almost always the runner's link to Telegram
        # dropping for a moment; on 2 December that happened 19 times in one
        # round and every one cleared on the next poll, flooding the chat with
        # error/recovered pairs. Report only an outage that outlasts
        # FAIL_REPORT_AFTER polls, and once per outage.
        if (( failing >= FAIL_REPORT_AFTER && ! reported )); then
            notify "⚠️ Gelen kutusu hata verdi — ${RUN_URL:-GitHub Actions}"
            reported=1
        fi
    fi

    save_state || echo "Durum kaydedilemedi; sonraki turda tekrar denenecek."
    request_ideas
    request_backfill
    request_successor
    sleep "$POLL_SECONDS"
done

save_state || true
echo "Tur tamamlandı."
