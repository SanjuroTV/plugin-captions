"""What moves videos up the caption queue: the core's events, inside the write transaction of what happened (the
plugin host runs them only while the plugin is on). Reads are bounded: the settings by primary key, at most a few rows of
`ix_videos_series`, and the videos and series concerned by primary key."""

from . import config as captions_config, queue

# Episodes queued after one that someone started or finished.
NEXT = 3


def _enabled(db):
    cfg = captions_config.load(db)
    return cfg if cfg.enabled else None


def _wanted(db, cfg):
    return queue.wanted_by(cfg, db)


def on_progress(db, video, *, first, completed=False):
    """A progress save: on the first save of a video, or the one that completes it, queue the next episodes and (if
    it isn't finished) the video itself."""
    if not (first or completed):
        return
    cfg = _enabled(db)
    if cfg is None:
        return
    entries = [] if completed else [(video.id, "continue")]
    entries += [(i, "next_episode") for i in queue.next_episodes(db, video, NEXT)]
    queue.enqueue(db, entries, wanted=_wanted(db, cfg))


# Videos queued from one add to a collection (an editor can add hundreds at once; the nightly walk has the rest).
ADDED_MAX = 50


def on_my_list(db, video_id=None, series_id=None, video_ids=()):
    """Added to My List or a collection: the videos, or the series' first episodes."""
    cfg = _enabled(db)
    if cfg is None:
        return
    ids = [video_id] if video_id else list(video_ids)[:ADDED_MAX]
    if series_id is not None:
        ids += queue.first_episodes(db, series_id, NEXT)
    queue.enqueue(db, [(i, "my_list") for i in ids], wanted=_wanted(db, cfg))


def on_new_videos(db, video_ids, data_dir=None):
    """Videos a scan created."""
    if not video_ids:
        return
    cfg = _enabled(db)
    if cfg is None:
        return
    queue.enqueue(db, [(i, "new") for i in video_ids], wanted=queue.wanted_by(cfg, db))


def on_featured(db, video_ids, series_ids, data_dir=None):
    """Today's featured picks: the movies, and each series' first episodes."""
    cfg = _enabled(db)
    if cfg is None:
        return
    ids = list(video_ids)
    for series_id in series_ids:
        ids += queue.first_episodes(db, series_id, 1)
    queue.enqueue(db, [(i, "featured") for i in ids], wanted=queue.wanted_by(cfg, db))


def on_copied(db, video_id, source_id):
    """A video was given a copy of another's metadata: what to caption the other in is what to caption it in. Two
    rows of `caption_work_choices` by primary key."""
    from .models import CaptionVideoChoice
    from .plan import set_choice

    row = db.get(CaptionVideoChoice, source_id)
    set_choice(db, CaptionVideoChoice, video_id, row.captions if row is not None else None)
