"""A video's or a series' details changed (its edit page, a lookup, a restore: the core's `changing`, this plugin's
`Change`), or its caption settings (the series editor's panel): for each video whose plan is now different, take it out of the queue, remove generated captions that don't fit the new settings, and queue it
again if it needs captions. Reads: the videos' files and series by primary key `IN (...)` (`plans_for`), the
queue rows by primary key, and their subtitle tracks by fingerprint."""

from flask import current_app
from sqlalchemy import select
from sanjuro.plugin_api import subtitles
from . import config as captions_config, ctx, queue
from .config import DETECT
from sanjuro.plugin_api.library import set_spoken_language
from .models import CaptionSeriesChoice, CaptionVideoChoice
from .plan import BURNED, NO_SPEECH, OFF, audio_language, choices_for, set_choice


def _clear_partials(fingerprint):
    """Drop an unfinished auto-generated track for this file. It lives in the plugin's own folder."""
    folder = ctx().files / "partial"
    if not folder.is_dir():
        return
    for path in folder.iterdir():
        if path.name.startswith(f"{fingerprint}."):
            path.unlink(missing_ok=True)


def plans(db, videos):
    return queue.plans_for(captions_config.load(db), db, videos)


def _keeps(plan, language, info):
    """Whether generated captions in `language` still fit `plan`."""
    if plan.skip in ("off", "no_speech", "not_listed"):
        return False
    if plan.language is None:
        return True  # The spoken language is still to be decided from the audio.
    if language != plan.language:
        return False
    return plan.spoken is None or info.get("spoken") in (None, plan.spoken)


def settings_changed(db, videos, before):
    """Call after changing the details or series of `videos`, inside the same write transaction, with `before` from
    `plans(db, videos)` taken before the change. Returns how many videos were affected."""
    data_dir = current_app.config["DATA_DIR"]
    config = captions_config.load(db)
    # A kind changed to or from "other video" moves its queued job across the line.
    queue.rekind(db, {v.id: v.kind for v in videos})
    after = queue.plans_for(config, db, videos)
    files = {v.id: v.file for v in videos if v.id in after}
    changed = [v for v in videos if v.id in after and after[v.id] != before.get(v.id)]
    held = subtitles.rows_for_many(db, [files[v.id].fingerprint for v in changed])
    for video in changed:
        plan = after[video.id]
        fingerprint = files[video.id].fingerprint
        for track in subtitles.tracks_for(db, data_dir, files[video.id], held.get(fingerprint, [])):
            if track["auto"] and not _keeps(plan, track["language"], track["note"]):
                subtitles.remove_track(db, data_dir, fingerprint, track["language"], generated=True)
        _clear_partials(fingerprint)
        queue.forget(db, video.id)
    if changed and config.enabled:
        queue.enqueue(db, [(v.id, "new") for v in changed], wanted=queue.wanted_by(config, db))
    return len(changed)


# The core's `changing`: before and after a change to videos' details


def before_change(ctx, db, videos):
    return plans(db, videos)


def after_change(ctx, db, videos, before, form):
    """Re-plan the videos; on a video's edit page, first save its Captions fields (its spoken language, a
    core write, and what to make, this plugin's)."""
    if form is not None and "cap_spoken" in form and videos:
        spoken, make = read_choice(form)
        for video in videos:
            set_spoken_language(db, video, spoken)
            set_choice(db, CaptionVideoChoice, video.id, make)
    settings_changed(db, videos, before)


def save_series(db, series, form):
    """The series' caption settings, for episodes that don't have their own: its spoken language (a core write)
    and what to make. Every episode's plan is read before and after, a page of the series' range at a time.
    Returns how many episodes were affected, or None when nothing changed."""
    from sanjuro.plugin_api.models import Video

    spoken, make = read_choice(form)
    choices = choices_for(db, [], [series.id])
    if (series.spoken_language, choices[1].get(series.id)) == (spoken, make):
        return None
    ids = list(db.scalars(select(Video.id).where(Video.series_id == series.id).order_by(Video.season_no, Video.episode_no, Video.id)))
    chunks = []
    for start in range(0, len(ids), 500):
        videos = list(db.scalars(select(Video).where(Video.id.in_(ids[start : start + 500]))))
        chunks.append((videos, plans(db, videos)))
    set_spoken_language(db, series, spoken)
    set_choice(db, CaptionSeriesChoice, series.id, make)
    return sum(settings_changed(db, videos, before) for videos, before in chunks)


# The Captions section of a video's edit page and the series editor


def read_choice(form):
    """`(spoken_language, captions)` from a Captions section, None for "as it would be anyway"."""
    spoken = form.get("cap_spoken") or None
    make = form.get("cap_make") or None
    if spoken not in captions_config.LANGUAGE_CODES | {NO_SPEECH, None}:
        spoken = None
    if make not in captions_config.LANGUAGE_CODES | {OFF, BURNED, None}:
        make = None
    return spoken, make


def section(db, video=None, series=None):
    """What a Captions section shows: the choices, what "as it is" means for each, and (for a video) its tracks
    and its place in the queue. Reads the settings, and for a video its queue row by primary key."""
    config = captions_config.load(db)
    names = dict(captions_config.LANGUAGE_CHOICES)
    owner = video if video is not None else series
    show = video.series if video is not None else None
    video_choices, series_choices = choices_for(db, [video.id] if video is not None else [], [show.id if show else None, series.id if series else None])
    if video is not None:
        inherited = show.spoken_language if show is not None else None
        tagged = audio_language(video.file.probe)
        if inherited:
            spoken_default = f"As the series: {_name(names, inherited)}"
        elif tagged:
            spoken_default = f"Automatic: {names.get(tagged, tagged)}"
        else:
            spoken_default = "Automatic: " + ("from the audio" if config.unknown == DETECT else "English")
    else:
        spoken_default = "Automatic, per episode"
    inherited_make = series_choices.get(show.id) if show is not None else None
    listed = ", ".join(
        f"{names.get(e['code'], e['code'])} → {'English (translated)' if e['to'] == 'en' and e['code'] != 'en' else names.get(e['to'], e['to'])}"
        for e in config.languages
    )
    make_default = f"As the series: {_make_name(names, inherited_make)}" if inherited_make else "As the library says"
    own = video_choices.get(owner.id) if video is not None else series_choices.get(owner.id)
    found = {"spoken": owner.spoken_language or "", "make": own or ""}
    out = {
        "enabled": config.enabled,
        "languages": captions_config.LANGUAGE_CHOICES,
        "spoken": found["spoken"],
        "make": found["make"],
        "spoken_default": spoken_default,
        "make_default": make_default,
        "library_rule": listed or "none",
        "tracks": [],
        "job": None,
    }
    if video is not None:
        data_dir = current_app.config["DATA_DIR"]
        for track in subtitles.tracks_for(db, data_dir, video.file):
            out["tracks"].append(
                {"label": track["label"].replace(" (auto-generated)", ""), "auto": track["auto"], "info": track["note"] if track["auto"] else {}}
            )
        job = queue.handle().jobs_for(db, [video.id]).get((video.id, 0))
        if job is not None:
            labels = {r.key: r.label for r in queue.REASONS}
            outcome = job.outcome if job.outcome != "failed" else f"failed: {job.detail or 'an error on the server'}"
            out["job"] = {"state": job.state, "reason": labels.get(job.reason, "Moved to front"), "outcome": outcome}
    return out


def _name(names, code):
    return "No speech" if code == NO_SPEECH else names.get(code, code)


def _make_name(names, code):
    if code == OFF:
        return "don’t"
    if code == BURNED:
        return "don’t (burned into the picture)"
    return f"in {names.get(code, code)}"
