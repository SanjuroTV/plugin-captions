"""Caption settings: the languages captioned and what an unknown language becomes, the plugin's own (`ctx.settings`,
read in one statement). On or off is the plugin's state (Plugins › Manage); when it runs (the nightly window,
"while nobody's watching") and its pause are the core's, for its queue."""

import json
from dataclasses import dataclass, field

from sanjuro.plugin_api import schedule
from sanjuro.plugin_api.library import LANGUAGE_CHOICES, LANGUAGE_CODES  # noqa: F401  (for the other modules)
from . import ctx

LANGUAGES = "languages"
UNKNOWN = "unknown"

# What an unknown language becomes: decided from the first 30 seconds, or taken to be English.
DETECT = "detect"
DEFAULT_WINDOW = (schedule.Schedule().window)
DEFAULT_LANGUAGES = ({"code": "en", "to": "en"},)

# English speech uses an English-only model; other languages, and translating into English, the multilingual one.
# Chosen from benchmarks on the server (see the plan's "Model choice").
ENGLISH_MODEL = "base.en"
MULTILINGUAL_MODEL = "small"


@dataclass
class Config:
    enabled: bool = False
    # [{"code": "ja", "to": "en"}]: the spoken languages captioned, and the language of their captions.
    languages: list = field(default_factory=lambda: [dict(d) for d in DEFAULT_LANGUAGES])
    unknown: str = DETECT
    window: tuple = DEFAULT_WINDOW
    idle: bool = False

    def caption_language(self, spoken):
        """The language a video spoken in `spoken` is captioned in, or None when the library doesn't caption it."""
        for entry in self.languages:
            if entry.get("code") == spoken:
                return entry.get("to") or spoken
        return None

    @property
    def schedule(self):
        return schedule.Schedule(window=self.window, idle=self.idle)

    def in_window(self, now):
        """Whether `now` (a local time) falls in the nightly window, which may run past midnight."""
        return self.schedule.in_window(now)

    def window_text(self):
        return f"{self.window[0]:%H:%M}–{self.window[1]:%H:%M}"


def _languages(text):
    try:
        found = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(found, list):
        return None
    return [{"code": str(e["code"]), "to": str(e.get("to") or e["code"])} for e in found if isinstance(e, dict) and e.get("code")]


def load(db):
    """The settings: the plugin's keys in one read by primary key, and the server's schedule."""
    found = ctx().settings.many(db, [LANGUAGES, UNKNOWN])
    server = schedule.load(db)
    config = Config(enabled=ctx().enabled, window=server.window, idle=server.idle)
    languages = _languages(found.get(LANGUAGES))
    if languages is not None:
        config.languages = languages
    if found.get(UNKNOWN) in (DETECT, "en"):
        config.unknown = found[UNKNOWN]
    return config


def save(db, config):
    """The languages and the rule for unknown ones (not the pause), inside the caller's write transaction."""
    ctx().settings.set(db, LANGUAGES, json.dumps(config.languages))
    ctx().settings.set(db, UNKNOWN, config.unknown)


def export(db):
    """The settings for a backup (not the pause)."""
    config = load(db)
    return {"languages": config.languages, "unknown": config.unknown}


def restore(db, data):
    """Take a backup's settings. Unreadable parts are left as they are."""
    if not isinstance(data, dict):
        return
    config = load(db)
    if data.get("unknown") in (DETECT, "en"):
        config.unknown = data["unknown"]
    if isinstance(data.get("languages"), list):
        config.languages = [
            {"code": e["code"], "to": e.get("to") if e.get("to") in (e["code"], "en") else "en"}
            for e in data["languages"]
            if isinstance(e, dict) and e.get("code") in LANGUAGE_CODES
        ]
    save(db, config)
