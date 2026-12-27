"""The nightly walk: queue the videos no signal or scan queued. Approved by the maintainer
(Sanjuro’s docs/plans/2026-11-30-18-45-01-auto-captions.md, "Table scans and approvals"): the core walks `videos` by primary
key in batches of `BATCH`, off the request path, a few batches per turn of the queue, so a video is never held up
for long (`plugin_api.queue.Walk`, `every="night"`; its cursor is the core's, so a walk the window cut short
carries on the next time). Each batch reads its videos by primary key `IN (...)`, and their series the
same way with their files (`queue.plans_for`). Episodes of series someone has watched (`series.last_watched_at`) go
in as "watched before", everything else as "library". Fading old signals and pruning finished jobs are the
queue's own daily housekeeping, the core's.
"""

from sqlalchemy import select

from sanjuro.plugin_api.models import Series, Video
from sanjuro.plugin_api.queue import Item
from . import config as captions_config, queue

BATCH = 500
# Batches per turn of the queue.
TURN = 4


def rows(ctx, read, ids):
    """What one batch of video ids needs queued: `Item`s, episodes in order within the same band."""
    videos = list(read.scalars(select(Video).where(Video.id.in_(ids)).order_by(Video.id)))
    shown = [v for v in videos if v.visible]
    cfg = captions_config.load(read)
    plans = queue.plans_for(cfg, read, shown)
    entries = []
    for video in shown:
        plan = plans.get(video.id)
        if plan is None or plan.skip is not None:
            continue
        # The series was read by `plans_for` and is in the session's identity map.
        show = read.get(Series, video.series_id) if video.series_id else None
        watched = show is not None and show.last_watched_at is not None
        entries.append((video, "history" if watched else "library"))
    entries.sort(key=lambda e: (e[0].series_id or 0, e[0].season_no, e[0].episode_no, e[0].id))
    return [Item(v.id, reason, tier=queue.tier_of(v.kind), weight=v.duration_s or 0.0) for v, reason in entries]
