"""What captions a video should get, from the settings, its work and series (their spoken language, and the
choices kept in `caption_work_choices` and `caption_series_choices`), its probe and its subtitle tracks.

Order of precedence for the spoken language: the work's setting, the series', the first audio track's language
tag, then the library's rule for unknown languages (decide from the first 30 seconds, or English). For the
captions: the work's setting, the series', then the library's list of spoken languages.
"""

from dataclasses import dataclass

from sqlalchemy import select

from sanjuro.plugin_api import subtitles
from sanjuro.plugin_api.library import NO_SPEECH  # noqa: F401  (for the other modules)
from .config import DETECT
from .models import CaptionSeriesChoice, CaptionVideoChoice

OFF = "off"
# Also off, said for why: the captions are burned into the picture.
BURNED = "burned"


@dataclass(frozen=True)
class Plan:
    # A two-letter code, or None when it has to be decided from the audio.
    spoken: str | None
    # The language to make captions in, or None when it depends on the spoken language still to be decided.
    language: str | None
    # Why nothing is to be made: "off", "no_speech", "not_listed", "has_real", "done"; else None.
    skip: str | None = None

    @property
    def task(self):
        """"translate" when the captions are English made from other speech, else "transcribe"."""
        return "translate" if self.language == "en" and self.spoken not in (None, "en") else "transcribe"


def audio_language(probe):
    tracks = (probe or {}).get("audio_tracks") or []
    for track in tracks:
        code = subtitles.iso1(track.get("language"))
        if code:
            return code
    return None


def spoken_language(config, video, series, probe):
    """The spoken language: a code, "none" for no speech, or None when it must be decided from the audio."""
    chosen = (video.spoken_language if video is not None else None) or (series.spoken_language if series is not None else None)
    if chosen:
        return chosen
    tagged = audio_language(probe)
    if tagged:
        return tagged
    return None if config.unknown == DETECT else config.unknown


def choices_for(db, video_ids, series_ids):
    """`({video_id: choice}, {series_id: choice})`, by primary key `IN (...)`."""
    video_ids, series_ids = {i for i in video_ids if i}, {i for i in series_ids if i}
    videos = dict(db.execute(select(CaptionVideoChoice.video_id, CaptionVideoChoice.captions).where(CaptionVideoChoice.video_id.in_(video_ids))).all()) if video_ids else {}
    series = dict(db.execute(select(CaptionSeriesChoice.series_id, CaptionSeriesChoice.captions).where(CaptionSeriesChoice.series_id.in_(series_ids))).all()) if series_ids else {}
    return videos, series


def choice_of(choices, video_id, series_id):
    """The choice for a video: its own, else its series'."""
    videos, series = choices
    return videos.get(video_id) or series.get(series_id)


def set_choice(db, model, owner_id, choice):
    """A video's (`CaptionVideoChoice`) or a series' (`CaptionSeriesChoice`) choice, or None for as the library
    (or the series) says."""
    row = db.get(model, owner_id)
    if choice is None:
        if row is not None:
            db.delete(row)
    elif row is None:
        db.add(model(**{"video_id" if model is CaptionVideoChoice else "series_id": owner_id, "captions": choice}))
    else:
        row.captions = choice
    db.flush()


def plan_for(config, db, media_file, video, series, spoken=None, choice=None, tracks=None):
    """The plan for one video. `spoken` is a language already decided from the audio, if any; `choice` what it
    or its series says to make (`choice_of`). `tracks` is the file's catalog rows when a caller already read
    them for a batch."""
    if choice in (OFF, BURNED):
        return Plan(None, None, OFF)
    spoken = spoken or spoken_language(config, video, series, media_file.probe)
    if spoken == NO_SPEECH:
        return Plan(None, None, "no_speech")
    if choice:
        language = choice
    elif spoken is None:
        return Plan(None, None)
    else:
        language = config.caption_language(spoken)
        if language is None:
            return Plan(spoken, None, "not_listed")
    rows = tracks if tracks is not None else subtitles.rows_for_many(db, [media_file.fingerprint]).get(media_file.fingerprint, [])
    real = subtitles.real_languages(db, media_file, rows)
    # A real track with no language counts as the spoken one.
    if language in real or (None in real and language == spoken):
        return Plan(spoken, language, "has_real")
    if any(row.generated and (row.language == language or subtitles.iso1(row.language) == language) for row in rows):
        return Plan(spoken, language, "done")
    return Plan(spoken, language)
