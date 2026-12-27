"""Making one video's captions: the caption queue's `process` (the core runs the queue: `plugin_api.queue`). It runs
`transcribe` in a child process at low priority; when the queue has to stop partway through a video (someone
presses play during the day, the window ends, someone pauses), the child is stopped and the video goes back to its
place, to pick up from its last progress (its checkpoint).

`flask plugins run captions` takes one turn of the queue, as the server would.
"""

import shutil
import sys
import time

from flask import current_app
from sanjuro.plugin_api import run_child, still_working, subtitles
from sanjuro.plugin_api.models import Series, Video, utcnow
from sanjuro.plugin_api.queue import Done, Failed, Gone, Stopped
from . import config as captions_config, ctx
from .plan import choice_of, choices_for, plan_for

MODELS = "models"


def available():
    """Whether this server can make captions: ffmpeg is on the path. (The queue waits for faster-whisper by itself.)"""
    return shutil.which("ffmpeg") is not None


class Job:
    """One video being captioned: where its unfinished track goes and how to run the child."""

    def __init__(self, video, plan):
        self.video = video
        self.plan = plan
        self.fingerprint = video.file.fingerprint
        self.models_dir = ctx().files / MODELS
        self.source = ctx().media / video.file.path

    def partial(self, language):
        """The unfinished track, in this plugin's own folder until the core stores it."""
        folder = ctx().files / "partial"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{self.fingerprint}.{language}.vtt"

    def command(self, *args):
        python = [sys.executable, "-m", "sanjuro_captions.transcribe", str(self.source), "--models-dir", str(self.models_dir)]
        nice = ["nice", "-n", "19"] if shutil.which("nice") else []
        return nice + python + list(args)


def _waiting(job, should_stop):
    """`should_stop`, which `run_child` asks every few seconds, also saying how much of the speech models is here: the
    child downloads one when it's first needed, before it can print anything."""

    def ask():
        still_working(("models", size_of(job.models_dir)))
        return should_stop()

    return ask


def size_of(folder):
    """The bytes in a folder: a handful of files, and links to them, which aren't followed."""
    total = 0
    for path in folder.rglob("*"):
        try:
            total += path.lstat().st_size
        except OSError:
            pass  # renamed as its download finished
    return total


def _detect(job, should_stop):
    """The spoken language from the first 30 seconds, or None."""
    out = run_child(job.command("--detect", "--model", captions_config.MULTILINGUAL_MODEL), _waiting(job, should_stop), lambda _line: None)
    if out is None:
        return None
    for line in out:
        if line.startswith("language "):
            return line.split()[1]
    return None


def _failed(job, error):
    """Why the child failed: a file moved while it was read gives only ffmpeg's command line."""
    return Failed(str(error) if job.source.is_file() else "the file went missing while it was being read")


def _load(db, video_id):
    video = db.get(Video, video_id)
    if video is None:
        return None, None
    series = db.get(Series, video.series_id) if video.series_id else None
    return video, series


def process(ctx_, job, run):
    """Caption one video: `Done` with the language made, `Stopped` when it had to stop partway, or why not."""
    started = time.monotonic()
    with ctx().read() as read:
        config = captions_config.load(read)
        video, series = _load(read, job.subject)
        if video is None or not video.visible:
            return Gone("not in the library")
        choice = choice_of(choices_for(read, [video.id], [video.series_id]), video.id, video.series_id)
        read.expunge_all()

    def planned(**kwargs):
        with ctx().read() as read:
            return plan_for(config, read, video.file, video, series, **kwargs)

    plan = planned(choice=choice)
    task = Job(video, plan)
    if plan.skip is None and plan.spoken is None:
        try:
            spoken = _detect(task, run.should_stop)
        except (OSError, RuntimeError) as error:
            return _failed(task, error)
        if spoken is None:
            return Stopped() if run.should_stop() else Failed("couldn’t tell the language")
        plan = planned(spoken=spoken, choice=choice)
    if plan.skip == "has_real":
        return Done("replaced", result={"language": plan.language})
    if plan.skip is not None:
        return Done("not_needed", plan.skip, result={"language": plan.language})
    if not task.source.is_file():
        return Failed("the file is missing")
    partial = task.partial(plan.language)
    resume = float((job.checkpoint or {}).get("resume_s", 0.0)) if partial.exists() else 0.0
    duration = video.duration_s or 0.0
    progress = {"s": resume}

    def on_line(line):
        if line.startswith("progress "):
            # Where a stopped run picks up: the end of the last whole chunk.
            progress["s"] = float(line.split()[1])
            run.checkpoint({"resume_s": progress["s"]})
            run.progress(progress["s"], duration, force=True)
        elif line.startswith("heard "):
            # How far it has got inside the chunk: for the queue page only.
            run.progress(float(line.split()[1]), duration)

    run.progress(resume, duration, force=True)
    model = captions_config.ENGLISH_MODEL if plan.spoken == "en" and plan.language == "en" else captions_config.MULTILINGUAL_MODEL
    args = ["--model", model, "--out", str(partial), "--task", plan.task, "--start", f"{resume:.3f}", "--duration", f"{duration:.3f}"]
    if plan.spoken:
        args += ["--language", plan.spoken]
    try:
        lines = run_child(task.command(*args), _waiting(task, run.should_stop), on_line)
    except (OSError, RuntimeError) as error:
        return _failed(task, error)
    if lines is None:
        run.progress(progress["s"], duration)
        return Stopped()
    took = time.monotonic() - started
    # How it was made is the track's note, for the video's edit page.
    info = {"spoken": plan.spoken, "language": plan.language, "task": plan.task, "model": model}
    info.update(made_at=utcnow().isoformat(), took_s=round(took))
    text = partial.read_text(encoding="utf-8")
    with ctx().write() as db:
        if not run.still_running(db):
            # Its settings changed while it ran (it was taken out of the queue): these captions are for the old ones.
            partial.unlink(missing_ok=True)
            return Done("forgotten")
        subtitles.add_track(db, current_app.config["DATA_DIR"], task.fingerprint, plan.language, text, generated=True, note=info)
    partial.unlink(missing_ok=True)
    return Done(result={"language": plan.language})
