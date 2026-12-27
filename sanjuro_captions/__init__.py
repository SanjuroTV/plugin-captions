"""Captions: made on this server for videos without captions in their spoken language. A plugin
(Sanjuro’s docs/plans/2026-12-08-19-25-00-plugins.md); the feature's own plan is Sanjuro’s docs/plans/2026-11-30-18-45-01-auto-captions.md.

- `config`: the languages captioned, and what an unknown language becomes.
- `plan`: what a video should get: its spoken language (the core's `spoken_language`), the language of its
  captions, and whether it needs them; the video's and series' choices (`caption_work_choices`,
  `caption_series_choices`).
- `queue`: its queue's reasons and what it queues; the queue itself is the core's (`plugin_api.queue`, `QUEUE`).
- `signals`: what moves videos up the queue, on the core's events.
- `edits`: a change to videos' details (the core's `changing`), and the Captions fields and panel.
- `transcribe`: its own program, run as a child process, that runs the speech-to-text model. It has the Python packages in
  `requirements.txt`; the rest of the plugin, in the server, doesn’t.
- `worker`: the queue's `process`, captioning one video; `walk`: the nightly walk that queues what nothing else
  did.
- `web`, `backup`: its pages and parts of core pages, its part of a backup.

An auto-generated track is stored by the core (`plugin_api.subtitles.add_track`); the unfinished one stays in this plugin's own folder.
"""

from pathlib import Path

from sanjuro.plugin_api import BackupSection, Change, Component, Event, NavItem, Plugin, Queue, Read, Scan, Slot, Walk, Weight, Write
from . import models  # noqa: F401  (its tables, for the metadata)

NAME = "captions"
# The release: `v` and this is its tag.
VERSION = "1.0.0"


def ctx():
    from sanjuro.plugin_api import context

    return context(NAME)


def _signal(name):
    def run(ctx, db, **data):
        from . import signals

        if name == "on_featured":
            return signals.on_featured(db, data.get("movie_ids", ()), data.get("series_ids", ()))
        return getattr(signals, name)(db, **data)

    return run


def _web(name):
    def run(*args, **kwargs):
        from . import web

        return getattr(web, name)(*args, **kwargs)

    return run


def _edits(name):
    def run(*args, **kwargs):
        from . import edits

        return getattr(edits, name)(*args, **kwargs)

    return run


def _blueprint():
    from .web import bp

    return bp



def _export(ctx, db, out):
    from . import backup

    return backup.export(db, out)


def _replace(ctx, db, section):
    from . import backup

    return backup.replace(db, section)


def _lazy(module, name):
    """One of its functions, imported when it's first called (the manifest loads with the server)."""

    def run(*args, **kwargs):
        import importlib

        return getattr(importlib.import_module(f"{__name__}.{module}"), name)(*args, **kwargs)

    return run


def _available():
    from .worker import available

    return available()


def _reasons():
    from .queue import REASONS

    return REASONS


QUEUE = Queue(
    name="videos",
    label="Captions",
    verb="Captioning",
    description="Made on this server for videos without captions in their spoken language. They’re replaced as soon as a scan finds real ones.",
    subjects=("video",),
    process=_lazy("worker", "process"),
    describe=_lazy("web", "describe"),
    outcome=_lazy("web", "outcome_text"),
    reasons=_reasons(),
    tiers=("", "Other video"),
    when="nightly",
    heavy=True,
    weight=Weight("seconds", "of video", per_s=1 / 0.42),
    noun=("video", "videos"),
    can_run=_available,
    unavailable="ffmpeg isn’t installed here",
    walks=(Walk("library", "videos", "walk", _lazy("walk", "rows"), batch=500, per_turn=4, every="night"),),
    overview=True,
    who="scan",
    caught_up="Every video has captions in its spoken language",
    empty_text="Nothing is waiting.",
    next_hint="In the order they’ll run. Watching moves videos up by itself.",
)


def _license(name):
    """The license of something that comes without a copy, from its project."""
    return (Path(__file__).parent / "licenses" / f"{name}.txt").read_text(encoding="utf-8")


# PyAV's package is BSD, but the FFmpeg inside it was built with GPL parts (x264, x265), so that one is listed too.
COMPONENTS = (
    Component("faster-whisper", "Turns speech into text", "MIT", package="faster-whisper"),
    Component("CTranslate2", "Runs the speech models", "MIT", package="ctranslate2", text=_license("ctranslate2")),
    Component("ONNX Runtime", "Finds where there’s speech", "MIT", package="onnxruntime"),
    Component(
        "Silero VAD", "The model that finds speech", "MIT", "https://github.com/snakers4/silero-vad",
        "https://github.com/snakers4/silero-vad/blob/master/LICENSE", text=_license("silero-vad"),
    ),
    Component("PyAV", "Reads the sound", "BSD-3-Clause", package="av"),
    Component(
        "FFmpeg, inside PyAV", "Decodes the sound", "GPL-3.0-or-later", "https://ffmpeg.org",
        "https://www.gnu.org/licenses/gpl-3.0.html",
        about="PyAV’s package carries an FFmpeg of its own, built with x264, x265 and other codecs, under the GNU General "
        "Public License, version 3 or later.", text=_license("gpl-3.0"),
    ),
    Component("tokenizers", "Splits text into pieces for the models", "Apache-2.0", package="tokenizers", text=_license("tokenizers")),
    Component("huggingface-hub", "Downloads the models", "Apache-2.0", package="huggingface-hub"),
    Component("Requests", "Helps download the models", "Apache-2.0", package="requests"),
    Component(
        "Whisper base.en and small", "Speech models", "MIT", "https://huggingface.co/Systran",
        "https://github.com/openai/whisper/blob/main/LICENSE",
        about="OpenAI’s Whisper speech models, converted for faster-whisper by SYSTRAN. They’re downloaded the first "
        "time they’re needed.", text=_license("whisper"),
    ),
)  # fmt: skip

PLUGIN = Plugin(
    name=NAME,
    label="Captions",
    version=VERSION,
    description="Makes captions on this server for videos that have none in their spoken language.",
    in_short={
        "online": "Downloads its libraries and speech models, about 0.7 GB in all.",
        "details": "The spoken language, when someone sets it.",
        "subtitles": "The captions it makes, marked as auto-generated.",
        "files": "Listens to their sound, to write the captions.",
        "programs": "ffmpeg, and its own at low priority.",
    },
    api="1.2",
    license="Apache-2.0",
    components=COMPONENTS,
    package=__name__,
    tables=("caption_work_choices", "caption_series_choices"),
    reads=(
        Read("videos", "each video's file, kind, spoken language and series, and its place in a series"),
        Read("media_files", "each video's file, what's in it and its fingerprint"),
        Read("series", "each series' spoken language, and when it was last watched"),
    ),
    writes=(
        Write("details", "the spoken language someone sets in its fields"),
        Write("subtitles", "the captions it makes, marked as auto-generated"),
    ),
    scans=(
        Scan(
            "walk", "videos",
            "a nightly walk queues, in batches of 500, the videos nothing else queued", "2026-11-30",
        ),
    ),  # fmt: skip
    events=(
        Event("videos.added", _signal("on_new_videos"), "new videos, to caption them"),
        Event("videos.copied", _signal("on_copied"), "a copy of a video is captioned as the video is"),
        Event("progress.saved", _signal("on_progress"), "to caption what's being watched, and the next episodes"),
        Event("my_list.added", _signal("on_my_list"), "to caption what's been saved sooner"),
        Event("featured.built", _signal("on_featured"), "to caption the day's featured titles first"),
    ),
    changes=Change(_edits("before_change"), _edits("after_change"), "to caption it again when its language changes"),
    queues=(QUEUE,),
    programs=("ffmpeg",),
    children=("transcribe",),
    libraries="to turn speech into text, about 120 MB (280 MB unpacked)",
    media="it listens to each video's audio",
    hosts=(("huggingface.co", "to download the speech models, once"),),
    nav=(NavItem("captions", "Captions", "captions.queue", "scan", ("captions.settings",)),),
    settings_page="captions.settings",
    stylesheet="css/captions.css",
    slots=(
        Slot("video_form", "captions/_video_fields.html", _web("video_fields"), "Captions fields in a video’s details"),
        Slot("series_edit", "captions/_series.html", _web("series_panel"), "A Captions panel on a series’ edit page"),
    ),
    backup=BackupSection(1, _export, _replace, "its settings, and the records’ and series’ choices of what to make"),
    blueprint=_blueprint,
)
