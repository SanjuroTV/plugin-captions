"""Captions' part of a backup: its settings (not a pause, which is this server's), and what each video and series
says to make, videos by their files and series by title. On or off is the plugin's state, which the
backup keeps. Section version 1. The captions it made are subtitles, in the core's Subtitles section."""

from sqlalchemy import select

from sanjuro.plugin_api import library
from sanjuro.plugin_api.models import Series
from . import config
from .models import CaptionSeriesChoice, CaptionVideoChoice

CHUNK = 1000
CHOICES = {"off", "burned"}


def export(db, out):
    """Its files; the choices walked by primary key, a chunk at a time."""
    out.json("settings.json", config.export(db))
    videos, after = [], 0
    while True:
        rows = list(db.scalars(select(CaptionVideoChoice).where(CaptionVideoChoice.video_id > after).order_by(CaptionVideoChoice.video_id).limit(CHUNK)))
        if not rows:
            break
        files = library.files_of_videos(db, [r.video_id for r in rows])
        videos += [{**library.file_entry(files[r.video_id]), "captions": r.captions} for r in rows if r.video_id in files]
        after = rows[-1].video_id
    series, after = [], 0
    while True:
        rows = list(db.scalars(select(CaptionSeriesChoice).where(CaptionSeriesChoice.series_id > after).order_by(CaptionSeriesChoice.series_id).limit(CHUNK)))
        if not rows:
            break
        titles = dict(db.execute(select(Series.id, Series.title).where(Series.id.in_([r.series_id for r in rows]))).all())
        series += [{"title": titles[r.series_id], "captions": r.captions} for r in rows if r.series_id in titles]
        after = rows[-1].series_id
    out.json("choices.json", {"videos": videos, "series": series})
    return {"record_choices": len(videos), "series_choices": len(series)}


def _readable(choice):
    return isinstance(choice, str) and (choice in CHOICES or choice in library.LANGUAGE_CODES)


def replace(db, section):
    """Load a backup's section into the library being restored (`db`, a write transaction). Returns its counts."""
    config.restore(db, section.json("settings.json", {}))
    choices = section.json("choices.json", {})
    chosen = 0
    # Section version 1 has `works`, each with every fingerprint its record had.
    entries = [
        entry
        for entry in (choices.get("videos") or choices.get("works") or [])
        if isinstance(entry, dict) and _readable(entry.get("captions"))
    ]
    for entry, video_ids in zip(entries, library.videos_of_entries(db, entries)):
        for video_id in video_ids:
            if db.get(CaptionVideoChoice, video_id) is None:
                db.add(CaptionVideoChoice(video_id=video_id, captions=entry["captions"]))
                chosen += 1
    series = 0
    for entry in choices.get("series") or []:
        if not isinstance(entry, dict) or not _readable(entry.get("captions")) or not isinstance(entry.get("title"), str):
            continue
        show = library.series_by_title(db, entry["title"])
        if show is not None and db.get(CaptionSeriesChoice, show.id) is None:
            db.add(CaptionSeriesChoice(series_id=show.id, captions=entry["captions"]))
            series += 1
    db.flush()
    return {"record_choices": chosen, "series_choices": series}
