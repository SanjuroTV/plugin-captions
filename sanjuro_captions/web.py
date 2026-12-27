"""Captions' pages: its settings (admins), and its parts of a video's and a series' edit pages. Its queue's page,
its panel on the Overview and its line on Plugins › Manage are the core's (`plugin_api.queue`); nothing here makes
captions, the queue's `process` does (`worker`).

Reads: the settings by primary key `IN (...)`; a video's or series' choices by primary key.
"""

from flask import Blueprint, abort, current_app, flash, redirect, request, url_for

from sanjuro.plugin_api import subtitles
from sanjuro.plugin_api.models import Series
from sanjuro.plugin_api.web import editor_required, render_template, safe_next, saved, superuser_required, window_text
from . import config as captions_config, ctx, edits, queue, worker

bp = Blueprint("captions", __name__)

SKIPS = {
    "off": "set not to caption",
    "no_speech": "no speech",
    "not_listed": "its language isn’t captioned",
    "done": "already captioned",
    "has_real": "real captions arrived",
    "not in the library": "not in the library",
}


def language_name(code):
    return subtitles.label(code) if code else ""


def outcome_text(ctx_, job):
    """What happened to a finished video, and whether it's a problem (the queue page's Recently finished)."""
    language = (job.result or {}).get("language")
    if job.outcome == "done":
        return language_name(language) or "Done", False
    if job.outcome == "replaced":
        return "skipped: real captions arrived", False
    if job.outcome == "not_needed":
        return "skipped: " + SKIPS.get(job.detail, job.detail or "not needed"), False
    if job.outcome == "forgotten":
        return "skipped: its settings changed while it ran", False
    if job.outcome == "gone":
        return "skipped: " + SKIPS.get(job.detail, job.detail or "not in the library"), False
    if job.outcome == "failed":
        return "failed: " + (job.detail or "an error on the server"), True
    return job.outcome or "", False


def describe(ctx_, db, jobs):
    """How the queue page shows each video: its series and episode, its title, its still, its length."""
    from sanjuro.plugin_api.library import videos_for
    from sanjuro.plugin_api.queue import Shown
    from sanjuro.plugin_api.web import edit_url, episode_code, span, video_still

    videos = {v.id: v for v in videos_for(db, [j.subject for j in jobs])}
    shown = {}
    for job in jobs:
        video = videos.get(job.subject)
        if video is None:
            continue
        title = f"{video.series.title} · {episode_code(video)} · {video.title}" if video.series else video.title
        length = job.weight or video.duration_s or 0
        shown[job.id] = Shown(
            title, image=video_still(video), note=span(length) if length else "",
            link=edit_url("video", video.id, "captions"),
        )  # fmt: skip
    return shown


# Settings (admins)

LANGUAGES, LANGUAGE_CODES = captions_config.LANGUAGE_CHOICES, captions_config.LANGUAGE_CODES


def models_size():
    """Bytes downloaded into the speech models' folder."""
    total = 0
    for path in (ctx().files / worker.MODELS).rglob("*"):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            pass
    return total


def _read_form(form, config):
    """The posted languages and rule for unknown ones, as a new `Config`."""
    languages = []
    for code, to in zip(form.getlist("lang"), form.getlist("to")):
        if code in LANGUAGE_CODES and code not in {e["code"] for e in languages} and code != form.get("remove"):
            languages.append({"code": code, "to": to if to in (code, "en") else "en"})
    added = form.get("add", "")
    if added in LANGUAGE_CODES and added not in {e["code"] for e in languages}:
        # Other languages are captioned in English (Whisper's translation) unless set otherwise.
        languages.append({"code": added, "to": "en"})
    return captions_config.Config(
        enabled=config.enabled,
        languages=languages,
        unknown=form.get("unknown") if form.get("unknown") in (captions_config.DETECT, "en") else config.unknown,
        window=config.window,
        idle=config.idle,
    )


@bp.route("/settings", methods=["GET", "POST"])
@superuser_required
def settings():
    db = ctx().db()
    config = captions_config.load(db)
    if request.method == "POST":
        new = _read_form(request.form, config)
        db.rollback()
        with ctx().write() as writing:
            captions_config.save(writing, new)
            if (new.languages, new.unknown) != (config.languages, config.unknown):
                # What needs captions changed: walk the library again, from the start, tonight.
                queue.handle().restart_walk(writing, "library")
        return saved(url_for("captions.settings"), message="Languages updated." if request.form.get("remove") or request.form.get("add") else "Saved.")
    return render_template(
        "captions/settings.html",
        config=config,
        window=window_text(config),
        languages=LANGUAGES,
        names=dict(LANGUAGES),
        unused=[(code, name) for code, name in LANGUAGES if code not in {e["code"] for e in config.languages}],
        available=worker.available(),
        libraries=ctx().has_libraries,
        nightly=bool(current_app.config.get("NIGHTLY")),
        models=models_size(),
    )


# Parts of core pages


def video_fields(ctx, db, video, form=None):
    """The Captions fields of a video's edit form (saved by `edits.after_change`)."""
    return {"cap": edits.section(db, video=video), "cap_form": form}


def series_panel(ctx, db, series, here=None, **_page):
    """The Captions panel of a series' edit page, with its own form."""
    return {"cap": edits.section(db, series=series), "here": here}


@bp.post("/series/<series:series_id>")
@editor_required
def series_save(series_id):
    db = ctx().db()
    db.rollback()
    with ctx().write() as writing:
        series = writing.get(Series, series_id)
        if series is None:
            abort(404)
        changed = edits.save_series(writing, series, request.form)
    if changed is not None:
        flash(f"Saved the caption settings: {changed} episode{'' if changed == 1 else 's'} changed.")
    return redirect(safe_next(request.form.get("next")) or url_for("manage.series_edit", series_id=series_id))
