"""The caption queue: the core's (`ctx.queue("videos")`, `plugin_api.queue`), declared in `QUEUE` below. What's
here is Captions' own: its reasons, which videos need captions (`wanted_by`), and the episodes a signal queues.

A video's weight is its length, so the page shows the hours waiting; other videos (`kind = 'video'`) go in a later
tier, after every movie and episode. Reads here are bounded: rows by primary key `IN (...)`, a few rows of
`ix_videos_series`.
"""

from sqlalchemy import select

from sanjuro.plugin_api import Reason, subtitles
from sanjuro.plugin_api.models import MediaFile, Series, Video
from sanjuro.plugin_api.queue import Item
from . import ctx

NAME = "videos"
# Why a video is where it is, best first. Signals fade to "watched before" after 30 days in the queue.
REASONS = (
    Reason("next_episode", "Next episode", "watching", fades_to="history", after_days=30),
    Reason("continue", "Continue watching", "watching", fades_to="history", after_days=30),
    Reason("my_list", "On My List", "saved", fades_to="history", after_days=30),
    Reason("featured", "Featured today", "featured"),
    Reason("history", "Watched before", "featured"),
    Reason("new", "New", "new"),
    Reason("library", "Library"),
)
# Other videos (neither movies nor episodes) go after every movie and episode, whatever their reason.
OTHER_KIND = "video"
OTHER = 1


def handle():
    return ctx().queue(NAME)


def tier_of(kind):
    return OTHER if kind == OTHER_KIND else 0


def enqueue(db, entries, now=None, wanted=None):
    """Queue videos, or move them up: `entries` is `[(video_id, reason)]`, in the order they should run when their
    bands are equal. Hidden videos aren't queued; `wanted(videos)` returns the ids of those that need captions.
    Reads: the videos by primary key `IN (...)`. Returns how many were queued or moved up."""
    if not entries:
        return 0
    ids = list(dict.fromkeys(video_id for video_id, _reason in entries))
    videos = {v.id: v for v in db.scalars(select(Video).where(Video.id.in_(ids)))}
    videos = {i: v for i, v in videos.items() if v.visible}
    if wanted is not None and videos:
        keep = wanted(list(videos.values()))
        videos = {i: v for i, v in videos.items() if i in keep}
    items = [
        Item(video_id, reason, tier=tier_of(videos[video_id].kind), weight=videos[video_id].duration_s or 0.0)
        for video_id, reason in entries
        if video_id in videos
    ]
    return handle().enqueue(db, items, now=now)


def forget(db, video_id):
    """Take a video out of the queue, whatever its state (its settings changed): it's queued afresh after."""
    handle().forget(db, [video_id])


def rekind(db, kinds):
    """Queued videos whose kind changed (to or from "other video") move across the line: `{video_id: kind}`."""
    handle().retier(db, {video_id: tier_of(kind) for video_id, kind in kinds.items()})


def next_episodes(db, video, count=3):
    """The `count` visible episodes after `video` in its series: a range of `ix_videos_series`."""
    if video.series_id is None:
        return []
    after = (
        (Video.season_no > video.season_no)
        | ((Video.season_no == video.season_no) & (Video.episode_no > video.episode_no))
        | ((Video.season_no == video.season_no) & (Video.episode_no == video.episode_no) & (Video.id > video.id))
    )
    return list(
        db.scalars(
            select(Video.id)
            .where(Video.series_id == video.series_id, Video.visible.is_(True), after)
            .order_by(Video.season_no, Video.episode_no, Video.id)
            .limit(count)
        )
    )


def first_episodes(db, series_id, count=3):
    """The first `count` visible episodes of a series: the start of its range of `ix_videos_series`."""
    return list(
        db.scalars(
            select(Video.id)
            .where(Video.series_id == series_id, Video.visible.is_(True))
            .order_by(Video.season_no, Video.episode_no, Video.id)
            .limit(count)
        )
    )


def plans_for(config, db, videos):
    """`{video_id: Plan}` for these videos: their files and series by primary key `IN (...)`, and their
    subtitle tracks by `fingerprint IN (...)`."""
    from .plan import choice_of, choices_for, plan_for

    def by_id(model, ids):
        ids = {i for i in ids if i}
        return {row.id: row for row in db.scalars(select(model).where(model.id.in_(ids)))} if ids else {}

    files = by_id(MediaFile, (v.file_id for v in videos))
    series = by_id(Series, (v.series_id for v in videos))
    choices = choices_for(db, (v.id for v in videos), (v.series_id for v in videos))
    held = [files[v.file_id] for v in videos if v.file_id in files]
    tracks = subtitles.rows_for_many(db, [f.fingerprint for f in held])
    return {
        v.id: plan_for(
            config, db, files[v.file_id], v, series.get(v.series_id),
            choice=choice_of(choices, v.id, v.series_id),
            tracks=tracks.get(files[v.file_id].fingerprint, []),
        )  # fmt: skip
        for v in videos
        if v.file_id in files
    }


def wanted_by(config, db):
    """A `wanted(videos)` for `enqueue`: the ids of those whose plan has captions to make (or a language still to
    decide)."""

    def wanted(videos):
        return {i for i, plan in plans_for(config, db, videos).items() if plan.skip is None}

    return wanted
