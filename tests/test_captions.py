"""Captions made on the server: settings, the plan for a video, its queue's order (the core's queue, with Captions'
reasons and tiers), signals, making one video's captions and handling a finished or stopped child, generated tracks
in the player and the API, removal by real tracks, and that every read is
keyed."""

from dataclasses import replace
from types import SimpleNamespace
from datetime import datetime, time, timedelta

import pytest
from sqlalchemy import select, text

from sanjuro import activity, plugin_host, schedule
from sanjuro.db import get_db, write_transaction
from sanjuro.library import subtitles
from sanjuro.models import QueueJob, Series, Video, utcnow
from sanjuro.plugin_host import lifecycle
from sanjuro_captions import PLUGIN, QUEUE, config as cc, queue, signals, worker
from sanjuro_captions.models import CaptionSeriesChoice, CaptionVideoChoice
from sanjuro_captions.plan import plan_for
from sanjuro.queues import Done, Stopped, registry, store, walks
from sanjuro_captions.transcribe import cues_from, keep_before, lingering

from tests.library_helpers import add_video
from tests.queue_helpers import job_of, run_once
from tests.test_backup import FILES, by_path, chips, make_backup, restore, source, target  # noqa: F401  (`source` and `target` are fixtures)

KEY = "captions.videos"


def order(db):
    return [(j.subject, j.reason) for j in store.page(db, KEY)]


@pytest.fixture
def ctx(app):
    with app.app_context():
        lifecycle.install("captions")
        yield app


def turn_on(db, **changes):
    """Captions' settings (it's on once installed, which `ctx` does); the window and idle are the server's."""
    config = cc.load(db)
    for key, value in changes.items():
        setattr(config, key, value)
    cc.save(db, config)
    schedule.save(db, config.schedule)
    return config


def track_file(app, video, name):
    return subtitles.path_of(app.config["DATA_DIR"], video.file.fingerprint, name)


def write_side(app, video, suffix):
    with write_transaction() as db:
        subtitles.add_track(
            db, app.config["DATA_DIR"], video.file.fingerprint, subtitles.language_of(suffix), "WEBVTT\n\n",
            generated=False, origin=suffix,
        )


def write_auto(app, video, language, spoken):
    with write_transaction() as db:
        subtitles.add_track(
            db, app.config["DATA_DIR"], video.file.fingerprint, language, "WEBVTT\n\n", generated=True,
            note={"spoken": spoken, "language": language},
        )


def episodes(db, n=5, series="The Office"):
    return [add_video(db, f"s/{series}{i}.mp4", f"Episode {i}", kind="episode", series=series, season=1, episode=i) for i in range(1, n + 1)]


def test_the_choices_travel_in_a_backup(source, target, tmp_path):
    for app in (source, target):
        with app.app_context():
            lifecycle.install("captions")
    with source.app_context(), write_transaction() as db:
        wire = db.scalar(select(Series).where(Series.title == "The Wire"))
        db.add(CaptionSeriesChoice(series_id=wire.id, captions="off"))
        db.add(CaptionVideoChoice(video_id=by_path(db, FILES[1]).id, captions="en"))
        db.add(CaptionVideoChoice(video_id=by_path(db, FILES[0]).id, captions="off"))
    with target.app_context(), write_transaction() as db:
        db.add(CaptionVideoChoice(video_id=by_path(db, FILES[1]).id, captions="ja"))  # replaced by the backup's
    done = restore(target, make_backup(source, tmp_path))
    assert chips(done["plugin:captions"]) == {"record choices": 2, "series choices": 1}
    with target.app_context():
        db = get_db()
        wire = db.scalar(select(Series).where(Series.title == "The Wire"))
        assert db.get(CaptionSeriesChoice, wire.id).captions == "off"
        assert db.get(CaptionVideoChoice, by_path(db, FILES[1]).id).captions == "en"
        assert db.get(CaptionVideoChoice, by_path(db, FILES[0]).id).captions == "off"  # a video waiting for its file has its choice too


def test_a_copy_starts_with_the_others_choice(ctx):
    with write_transaction() as db:
        first, copy = add_video(db, "a.mp4", "A"), add_video(db, "b.mp4", "B")
        db.add(CaptionVideoChoice(video_id=first.id, captions="off"))
        db.flush()
        plugin_host.emit(db, "videos.copied", video_id=copy.id, source_id=first.id)
        assert db.get(CaptionVideoChoice, copy.id).captions == "off"


def test_what_it_uses_has_its_license_s_text():
    """Whether or not its packages are here: those that bring no copy have theirs from the plugin."""
    texts = {item.name: item.text for item in PLUGIN.components if not item.package or item.text}
    assert len(texts) == 5 and all(texts.values())
    assert "Silero Team" in texts["Silero VAD"] and "Version 3, 29 June 2007" in texts["FFmpeg, inside PyAV"]


def test_a_failed_video_is_tried_again():
    assert (QUEUE.attempts, QUEUE.backoff_s, QUEUE.retry_failed_days) == (3, (3600, 86400), 14)


# Settings


def test_settings_default_and_round_trip(ctx):
    with write_transaction() as db:
        config = cc.load(db)
        assert config.enabled and not config.idle and config.unknown == cc.DETECT  # on: it's installed
        assert config.window == (time(1), time(7)) and config.caption_language("en") == "en"
        config.idle = True
        config.languages = [{"code": "en", "to": "en"}, {"code": "ja", "to": "en"}]
        config.window = (time(23, 30), time(5))
        cc.save(db, config)
        schedule.save(db, config.schedule)
    with write_transaction() as db:
        again = cc.load(db)
    assert again.enabled and again.idle and again.caption_language("ja") == "en" and again.caption_language("ru") is None
    assert again.in_window(datetime(2026, 1, 1, 0, 15)) and again.in_window(datetime(2026, 1, 1, 23, 45))
    assert not again.in_window(datetime(2026, 1, 1, 12, 0))


# The plan


def test_plan_languages_and_real_tracks(ctx):
    db = get_db()
    config = cc.Config(enabled=True, languages=[{"code": "en", "to": "en"}, {"code": "ja", "to": "en"}])
    with write_transaction() as w:
        film = add_video(w, "film.mp4", "Film")
        other = add_video(w, "other.mp4", "Other")
    film, other = db.get(Video, film.id), db.get(Video, other.id)
    # No audio tag: decided from the audio, or English when the library says so.
    assert plan_for(config, db, film.file, film, None) == plan_for(config, db, film.file, film, None)
    assert plan_for(config, db, film.file, film, None).spoken is None
    assert plan_for(cc.Config(enabled=True, unknown="en"), db, film.file, film, None).language == "en"
    film.file.probe = {"audio_tracks": [{"language": "jpn"}]}
    plan = plan_for(config, db, film.file, film, None)
    assert (plan.spoken, plan.language, plan.task, plan.skip) == ("ja", "en", "translate", None)
    other.file.probe = {"audio_tracks": [{"language": "rus"}]}
    assert plan_for(config, db, other.file, other, None).skip == "not_listed"
    assert plan_for(config, db, other.file, other, None, choice="off").skip == "off"
    other.spoken_language = "en"
    assert plan_for(config, db, other.file, other, None).language == "en"
    db.commit()
    # A real English track, or one with no language in an English film, means nothing to make.
    write_side(ctx, other, "srt")
    write_side(ctx, film, "en.srt")
    assert plan_for(config, db, other.file, other, None).skip == "has_real"
    assert plan_for(config, db, film.file, film, None).skip == "has_real"  # captions are English


# Tracks and removal


def test_generated_tracks_come_last_and_say_so(ctx, client):
    with write_transaction() as w:
        video = add_video(w, "film.mp4", "Film")
    video = get_db().get(Video, video.id)
    write_side(ctx, video, "es.srt")
    write_auto(ctx, video, "en", "en")
    db = get_db()
    db.rollback()
    video = db.get(Video, video.id)
    tracks = subtitles.tracks_for(db, ctx.config["DATA_DIR"], video.file)
    assert [(t["name"], t["label"], t["auto"]) for t in tracks] == [
        ("es.vtt", "Spanish", False),
        ("en.auto.vtt", "English (auto-generated)", True),
    ]
    assert tracks[1]["srclang"] == "en"


def test_a_real_track_removes_generated_ones_in_its_language_only(ctx):
    fingerprint = "c" * 64
    data = ctx.config["DATA_DIR"]
    with write_transaction() as db:
        for code, spoken in (("en", "ja"), ("ja", "ja")):
            subtitles.add_track(db, data, fingerprint, code, "WEBVTT\n\n", generated=True, note={"spoken": spoken})
        assert subtitles.add_track(db, data, fingerprint, "fre", "WEBVTT\n\nReal\n", generated=False) == "fr.vtt"
        left = sorted(row.language for row in subtitles._rows(db, fingerprint) if row.generated)
    assert left == ["en", "ja"]  # French removes nothing here
    with write_transaction() as db:
        subtitles.add_track(db, data, fingerprint, None, "WEBVTT\n\nNo language\n", generated=False, origin="srt")
        left = sorted(row.language for row in subtitles._rows(db, fingerprint) if row.generated)
    assert left == ["en"]  # no language: the one spoken in the language it was made in
    with write_transaction() as db:
        subtitles.add_track(db, data, fingerprint, "eng", "WEBVTT\n\nEnglish\n", generated=False, origin="en.srt")
        left = [row.language for row in subtitles._rows(db, fingerprint) if row.generated]
    assert left == []


def test_importing_a_real_file_removes_the_generated_one(ctx, tmp_path):
    data = ctx.config["DATA_DIR"]
    fingerprint = "d" * 64
    with write_transaction() as db:
        subtitles.add_track(db, data, fingerprint, "en", "WEBVTT\n\n", generated=True, note={"spoken": "en"})
        subtitles.add_track(db, data, fingerprint, "de", "WEBVTT\n\n", generated=True, note={"spoken": "de"})
    (tmp_path / "Film.en.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n")
    imported, errors = subtitles.import_sidecars(data, fingerprint, tmp_path, {"en.srt": "Film.en.srt"})
    assert (imported, errors) == (1, [])
    with write_transaction() as db:
        left = sorted(row.name for row in subtitles._rows(db, fingerprint))
    assert left == ["de.auto.vtt", "en.vtt"]


def test_a_second_real_track_in_one_language_is_numbered(ctx):
    data = ctx.config["DATA_DIR"]
    fingerprint = "e" * 64
    with write_transaction() as db:
        first = subtitles.add_track(db, data, fingerprint, "en", "WEBVTT\n\nOne\n", generated=False, origin="en.srt")
        forced = subtitles.add_track(db, data, fingerprint, "en.forced", "WEBVTT\n\nForced\n", generated=False, origin="en.forced.srt")
        second = subtitles.add_track(db, data, fingerprint, "en", "WEBVTT\n\nTwo\n", generated=False, origin="en.ass")
        rows = {row.origin: row for row in subtitles._rows(db, fingerprint)}
    assert (first, forced, second) == ("en.vtt", "en.forced.vtt", "en.2.vtt")
    assert rows["en.ass"].language == "en.2" and subtitles.label(rows["en.ass"].language) == "English (2)"
    assert subtitles.label("und") == "Subtitles" and subtitles.srclang("und") is None


# The queue


def test_bands_order_and_signals_only_move_up(ctx):
    with write_transaction() as w:
        a, b, c = (add_video(w, f"{n}.mp4", n).id for n in "abc")
    t = utcnow()
    with write_transaction() as w:
        queue.enqueue(w, [(a, "library"), (b, "new")], now=t)
        queue.enqueue(w, [(c, "my_list")], now=t + timedelta(seconds=5))
        queue.enqueue(w, [(b, "library")], now=t + timedelta(seconds=9))  # worse: ignored
    with write_transaction() as w:
        assert [i for i, _r in order(w)] == [c, b, a]
        s = store.status(w, KEY)
        assert s.queued == 3 and s.queued_weight == 1800  # each test video is ten minutes long
        queue.enqueue(w, [(a, "next_episode")])
    with write_transaction() as w:
        assert order(w) == [(a, "next_episode"), (c, "my_list"), (b, "new")]
        assert store.to_front(w, KEY, job_of(w, KEY, b).id, None)
    with write_transaction() as w:
        assert [i for i, _r in order(w)] == [b, a, c]
        queue.enqueue(w, [(b, "next_episode")])  # a moved video stays where it was put
        assert order(w)[0] == (b, "moved")


def test_stale_signals_fade_to_watched_before(ctx):
    with write_transaction() as w:
        a, b = (add_video(w, f"{n}.mp4", n).id for n in "ab")
        queue.enqueue(w, [(a, "continue"), (b, "new")], now=utcnow() - timedelta(days=40))
    with write_transaction() as w:
        store.fade(w, registry.get(KEY))
    with write_transaction() as w:
        assert dict(order(w)) == {a: "history", b: "new"}


def test_watching_moves_the_next_episodes_up(ctx):
    with write_transaction() as w:
        turn_on(w, unknown="en")
        eps = [e.id for e in episodes(w)]
    db = get_db()
    first = db.get(Video, eps[0])
    with write_transaction() as w:
        signals.on_progress(w, first, first=True, completed=False)
    with write_transaction() as w:
        assert order(w) == [
            (eps[1], "next_episode"), (eps[2], "next_episode"), (eps[3], "next_episode"), (eps[0], "continue")
        ]
        signals.on_progress(w, first, first=False, completed=False)  # a later save does nothing
        assert store.status(w, KEY).queued == 4


def test_events_do_nothing_while_off(ctx):
    from sanjuro.plugin_host import emit

    with write_transaction() as w:
        eps = episodes(w, 2)
    lifecycle.disable("captions")
    with write_transaction() as w:
        emit(w, "progress.saved", video=w.get(Video, eps[0].id), first=True, completed=False)
        emit(w, "my_list.added", video_id=eps[1].id)
        assert order(w) == []


def test_videos_with_real_captions_are_not_queued(ctx):
    with write_transaction() as w:
        turn_on(w, unknown="en")
        a, b = add_video(w, "a.mp4", "A"), add_video(w, "b.mp4", "B")
    write_side(ctx, get_db().get(Video, a.id), "en.srt")
    with write_transaction() as w:
        signals.on_my_list(w, video_id=a.id)
        signals.on_my_list(w, video_id=b.id)
        assert [i for i, _r in order(w)] == [b.id]


def test_progress_saves_queue_through_the_web(ctx):
    from sanjuro import public_ids

    from tests.conftest import signup

    with write_transaction() as w:
        turn_on(w, unknown="en")
        eps = episodes(w, 3)
    client = ctx.test_client()
    signup(client, "ann")
    response = client.post(f"/watch/{public_ids.encode('video', eps[0].id)}/progress", data={"position": "30"})
    assert response.status_code == 204
    with write_transaction() as w:
        assert {i for i, _r in order(w)} == {e.id for e in eps}
    assert activity.quiet_for() < 60


def test_nightly_walk_queues_the_rest(ctx, monkeypatch):
    with write_transaction() as w:
        turn_on(w, unknown="en")
        movies = [add_video(w, f"{n}.mp4", n).id for n in "abcde"]
        hidden = w.get(Video, movies[-1])
        hidden.visible = False
    bound = registry.get(KEY)
    small = replace(bound.spec.walks[0], batch=2, per_turn=2)
    bound = replace(bound, spec=replace(bound.spec, walks=(small,)))
    now = datetime(2026, 1, 2, 2).astimezone()
    walks.turn(bound, now)  # two batches of two: not done
    with write_transaction() as w:
        assert walks.state(w, KEY, small)[0]
    walks.turn(bound, now)
    with write_transaction() as w:
        assert not walks.state(w, KEY, small)[0]
        assert {i for i, _r in order(w)} == set(movies[:4])
        assert {r for _i, r in order(w)} == {"library"}
    walks.turn(bound, now)  # done for tonight
    with write_transaction() as w:
        assert not walks.state(w, KEY, small)[0]


# Making one video's captions


def test_process_moves_the_result_in_and_records_how(ctx, monkeypatch):
    with write_transaction() as w:
        turn_on(w, unknown="en")
        video = add_video(w, "film.mp4", "Film")
        queue.enqueue(w, [(video.id, "new")])
    monkeypatch.setitem(ctx.config, "CONTENT_DIR", ctx.config["DATA_DIR"])
    (ctx.config["DATA_DIR"] / "film.mp4").write_bytes(b"x")
    seen = {}

    def fake_run(command, should_stop, on_line, cwd=None):
        seen["command"] = command
        out = command[command.index("--out") + 1]
        with open(out, "w") as f:
            f.write("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n\n")
        on_line("progress 600.0")
        return ["progress 600.0", "done"]

    monkeypatch.setattr(worker, "run_child", fake_run)
    _job, outcome = run_once(KEY)
    assert outcome == Done(result={"language": "en"})
    assert "base.en" in seen["command"] and "transcribe" in seen["command"]
    video = get_db().get(Video, video.id)
    stored = track_file(ctx, video, "en.auto.vtt")
    assert stored.read_text().startswith("WEBVTT")
    note = subtitles.track_info(get_db(), video.file.fingerprint, "en")
    assert note["spoken"] == "en" and "timing" not in note
    assert not (ctx.config["DATA_DIR"] / "plugins" / "captions" / "partial").exists() or not any(
        (ctx.config["DATA_DIR"] / "plugins" / "captions" / "partial").iterdir()
    )
    with write_transaction() as w:
        job = job_of(w, KEY, video.id)
        assert (job.state, job.outcome, job.result) == ("finished", "done", {"language": "en"})
        assert store.status(w, KEY).night_done == 1


def test_a_file_moved_while_its_read_is_tried_again_at_its_new_place(ctx, monkeypatch):
    with write_transaction() as w:
        turn_on(w, unknown="en")
        video = add_video(w, "film.mp4", "Film")
        queue.enqueue(w, [(video.id, "new")])
    folder = ctx.config["DATA_DIR"]
    monkeypatch.setitem(ctx.config, "CONTENT_DIR", folder)
    (folder / "film.mp4").write_bytes(b"x")
    commands = []

    def fake_run(command, should_stop, on_line, cwd=None):
        commands.append(command)
        with open(command[command.index("--out") + 1], "a") as f:
            f.write("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n\n" if len(commands) == 1 else "")
        if len(commands) == 1:
            on_line("progress 300.0")
            (folder / "film.mp4").rename(folder / "moved.mp4")
            raise RuntimeError("subprocess.CalledProcessError: Command '['/usr/bin/ffmpeg', …]' returned non-zero exit status 254.")
        return ["done"]

    monkeypatch.setattr(worker, "run_child", fake_run)
    run_once(KEY)
    with write_transaction() as w:
        job = job_of(w, KEY, video.id)
        assert (job.state, job.attempts, job.detail) == ("queued", 1, "the file went missing while it was being read")
        # A scan finds it at its new place before the next attempt.
        w.get(Video, video.id).file.path = "moved.mp4"
        w.execute(QueueJob.__table__.update().values(retry_at=None))
    _job, outcome = run_once(KEY)
    assert outcome == Done(result={"language": "en"})
    second = commands[1]
    assert any(str(part).endswith("moved.mp4") for part in second) and second[second.index("--start") + 1] == "300.000"


def test_a_stopped_child_puts_the_video_back_to_resume(ctx, monkeypatch):
    with write_transaction() as w:
        turn_on(w, unknown="en")
        video = add_video(w, "film.mp4", "Film")
        queue.enqueue(w, [(video.id, "new")])
    monkeypatch.setitem(ctx.config, "CONTENT_DIR", ctx.config["DATA_DIR"])
    (ctx.config["DATA_DIR"] / "film.mp4").write_bytes(b"x")
    starts = []

    def stopped(command, should_stop, on_line, cwd=None):
        starts.append(command[command.index("--start") + 1])
        out = command[command.index("--out") + 1]
        open(out, "w").write("WEBVTT\n\n")
        on_line("progress 300.0")
        return None

    monkeypatch.setattr(worker, "run_child", stopped)
    assert run_once(KEY)[1] == Stopped()
    with write_transaction() as w:
        job = job_of(w, KEY, video.id)
        assert (job.state, job.checkpoint, job.done, job.of) == ("queued", {"resume_s": 300.0}, 300.0, 600.0)
    run_once(KEY)
    assert starts == ["0.000", "300.000"]


def test_a_video_that_gained_real_captions_is_skipped(ctx, monkeypatch):
    with write_transaction() as w:
        turn_on(w, unknown="en")
        video = add_video(w, "film.mp4", "Film")
        queue.enqueue(w, [(video.id, "new")])
    write_side(ctx, get_db().get(Video, video.id), "en.srt")
    monkeypatch.setattr(worker, "run_child", lambda *a, **k: pytest.fail("ran the model"))
    assert run_once(KEY)[1].outcome == "replaced"


def test_keep_before_drops_cues_after_the_resume_point(tmp_path):
    path = tmp_path / "en.vtt"
    path.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nOne\n\n00:05:01.000 --> 00:05:02.000\nTwo\n\n")
    keep_before(path, 300)
    assert path.read_text() == "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nOne\n\n"


def segment(*words):
    """A faster-whisper segment from (word, start, end) triples."""
    ws = [SimpleNamespace(word=w, start=start, end=end) for w, start, end in words]
    return SimpleNamespace(words=ws, text="".join(w for w, _s, _e in words), start=0.5, end=40.0)


def test_cues_are_timed_by_words_not_the_segment():
    # A segment spanning the opening credits: its first word was aligned to a noise half a minute before the rest.
    seg = segment((" It's", 1.5, 2.0), (" such", 33.8, 34.0), (" a", 34.0, 34.1), (" night.", 34.1, 34.9))
    assert cues_from(seg) == [(33.8, 34.9, "It's such a night.")]


def test_cues_split_where_speech_pauses():
    seg = segment((" Who's", 10.0, 10.3), (" there?", 10.3, 10.8), (" Nobody.", 14.0, 14.9))
    assert cues_from(seg) == [(10.0, 10.8, "Who's there?"), (14.0, 14.9, "Nobody.")]


def test_cues_without_words_keep_the_segment():
    seg = SimpleNamespace(words=None, text=" Hm.", start=3.0, end=4.0)
    assert cues_from(seg) == [(3.0, 4.0, "Hm.")]


def test_short_cues_linger_until_the_next():
    cues = [(1.0, 1.1, "Uh-huh."), (1.6, 3.0, "Go on."), (10.0, 10.2, "Oh.")]
    assert lingering(cues) == [(1.0, 1.6, "Uh-huh."), (1.6, 3.1, "Go on."), (10.0, 11.5, "Oh.")]


# Reads


def test_queue_reads_are_keyed(ctx):
    db = get_db()
    statements = {
        "next": (
            "SELECT id FROM videos WHERE series_id = 1 AND visible = 1 AND (season_no > 1 OR (season_no = 1 AND"
            " episode_no > 1)) ORDER BY season_no, episode_no, id LIMIT 3",
            {},
        ),
    }
    for name, (sql, params) in statements.items():
        steps = [row[3] for row in db.execute(text("EXPLAIN QUERY PLAN " + sql), params)]
        assert not any(s.startswith("SCAN") or "TEMP B-TREE" in s for s in steps), (name, steps)
    # One video's tracks, one track, and whether its streams were pulled: equality on the primary key.
    for sql in (
        "SELECT name FROM subtitle_tracks WHERE fingerprint = 'aa'",
        "SELECT language FROM subtitle_tracks WHERE fingerprint = 'aa' AND name = 'en.vtt'",
        "SELECT fingerprint FROM subtitle_extracted WHERE fingerprint = 'aa'",
        "SELECT probe FROM media_files WHERE fingerprint = 'aa' LIMIT 1",
    ):
        steps = [row[3] for row in db.execute(text("EXPLAIN QUERY PLAN " + sql))]
        assert not any(s.startswith("SCAN") or "TEMP B-TREE" in s for s in steps), (sql, steps)
    # A batch is one IN on the leading column. On a tiny table SQLite may scan it; it must not sort.
    batched = "SELECT name FROM subtitle_tracks WHERE fingerprint IN ('aa', 'bb')"
    steps = [row[3] for row in db.execute(text("EXPLAIN QUERY PLAN " + batched))]
    assert not any("TEMP B-TREE" in s for s in steps), steps


def test_video_count_is_unchanged(ctx):
    # The queue's jobs go with their video.
    with write_transaction() as w:
        video = add_video(w, "a.mp4", "A")
        queue.enqueue(w, [(video.id, "new")])
    with write_transaction() as w:
        w.delete(w.get(Video, video.id))
    with write_transaction() as w:
        assert order(w) == [] and store.status(w, KEY).queued == 0


def test_other_videos_wait_for_every_movie_and_episode(ctx):
    with write_transaction() as w:
        clip = add_video(w, "clip.mp4", "Clip", kind="video")
        movie = add_video(w, "movie.mp4", "Movie")
        show = episodes(w, 1)[0]
        # The clip is queued first and for a better reason, but still waits for the rest.
        queue.enqueue(w, [(clip.id, "continue")])
        queue.enqueue(w, [(movie.id, "library"), (show.id, "new")])
        assert [i for i, _r in order(w)] == [show.id, movie.id, clip.id]
        assert job_of(w, KEY, clip.id).tier == queue.OTHER
        # A signal still moves it up among other videos, never past a movie or episode.
        queue.enqueue(w, [(clip.id, "next_episode")])
        assert [i for i, _r in order(w)][-1] == clip.id
        # Moving it to the front puts it first.
        store.to_front(w, KEY, job_of(w, KEY, clip.id).id)
        assert order(w)[0][0] == clip.id


def test_a_video_whose_kind_changed_moves_across_the_line(ctx):
    with write_transaction() as w:
        turn_on(w, unknown="en")
        clip = add_video(w, "clip.mp4", "Clip", kind="video")
        movie = add_video(w, "movie.mp4", "Movie")
        queue.enqueue(w, [(clip.id, "library"), (movie.id, "library")])
        assert [i for i, _r in order(w)] == [movie.id, clip.id]
        queue.rekind(w, {clip.id: "movie"})
    with write_transaction() as w:
        assert job_of(w, KEY, clip.id).tier == 0
        assert [i for i, _r in order(w)] == [clip.id, movie.id]


def test_a_model_being_downloaded_counts_as_getting_on(tmp_path, monkeypatch):
    from types import SimpleNamespace

    said = []
    monkeypatch.setattr(worker, "still_working", said.append)
    models = tmp_path / "models"
    ask = worker._waiting(SimpleNamespace(models_dir=models), lambda: False)
    assert ask() is False  # no folder yet
    models.mkdir()
    (models / "model.bin.incomplete").write_bytes(b"x" * 10)
    ask()
    ask()
    (models / "model.bin.incomplete").write_bytes(b"x" * 30)
    ask()
    sizes = [size for _what, size in said]
    assert sizes == sorted(sizes) and sizes[0] == 0 and sizes[1] == sizes[2] < sizes[3]
