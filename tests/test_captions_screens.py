"""The caption screens: its queue's page (the core's, `templates/queues/`), its panel on Library's Overview, its
settings, and the Captions section of a video's and a series' metadata."""

import json
from datetime import datetime, time

import pytest
from sqlalchemy import event

from sanjuro import public_ids, schedule
from sanjuro.db import engine, get_db, write_transaction
from sanjuro.models import Series, Video
from sanjuro.plugin_host import context, lifecycle
from sanjuro_captions import config as cc, queue, worker
from sanjuro_captions.models import CaptionSeriesChoice, CaptionVideoChoice
from sanjuro.queues import registry, runner, store, walks

from tests.conftest import signup
from tests.library_helpers import add_video
from tests.queue_helpers import job_of, run_once
from .test_captions import KEY, episodes, track_file, turn_on, write_auto


def jobs(w):
    return store.page(w, KEY)


def finish(w, video_id, outcome, detail=None, result=None):
    job = job_of(w, KEY, video_id)
    store.finish(w, KEY, job.id, outcome, detail=detail, result=result)


@pytest.fixture
def ctx(app):
    # No app context held open: each request then reads in its own session, as on a server.
    with app.app_context():
        lifecycle.install("captions")
    return app


def tx(app):
    """A write transaction in its own app context."""
    from contextlib import contextmanager

    @contextmanager
    def run():
        with app.app_context(), write_transaction() as w:
            yield w

    return run()


def auto_file(app, video_id, language="en"):
    with app.app_context():
        video = get_db().get(Video, video_id)
        return track_file(app, video, f"{language}.auto.vtt")


def make_auto(app, video_id, language, spoken):
    with app.app_context():
        write_auto(app, get_db().get(Video, video_id), language, spoken)


@pytest.fixture
def admin(ctx):
    client = ctx.test_client()
    signup(client, "dana")  # the first account is the admin
    return client


def vid(app, video_id):
    with app.app_context():
        return public_ids.encode("video", video_id)


def statements(app, client, url):
    seen = []
    with app.app_context():
        target = engine()

    def count(conn, cursor, statement, params, context, executemany):
        seen.append(statement)

    event.listen(target, "before_cursor_execute", count)
    try:
        assert client.get(url).status_code == 200, url
    finally:
        event.remove(target, "before_cursor_execute", count)
    return len(seen)


# Administration → Captions


def test_settings_page_saves_and_restarts_the_walk(ctx, admin):
    page = admin.get("/plugins/captions/settings").data.decode()
    assert "Change it in Plugins › Manage" in page and "uninstall-captions" not in page
    walk = registry.get(KEY).spec.walks[0]
    with tx(ctx) as w:
        walks.restart(w, KEY, walk)
        row = w.get(walks.QueueWalk, (KEY, "library"))
        row.active, row.done_on = False, "2026-01-01"
    response = admin.post("/plugins/captions/settings", data={"lang": ["en"], "to": ["en"], "add": "ja", "unknown": "en"})
    assert response.status_code == 302
    with tx(ctx) as w:
        config = cc.load(w)
        assert config.enabled and config.unknown == "en"
        assert config.languages == [{"code": "en", "to": "en"}, {"code": "ja", "to": "en"}]
        assert walks.state(w, KEY, walk)[0]
    # Remove a language, and keep Japanese as a transcript.
    admin.post("/plugins/captions/settings", data={"lang": ["en", "ja"], "to": ["en", "ja"], "remove": "en", "unknown": "en"})
    with tx(ctx) as w:
        assert cc.load(w).languages == [{"code": "ja", "to": "ja"}]


def test_the_schedule_is_set_in_plugins_manage(ctx, admin):
    response = admin.post("/admin/plugins/schedule", data={"start": "23:30", "end": "05:00", "idle": "1"})
    assert response.status_code == 302
    with tx(ctx) as w:
        config = cc.load(w)
        assert config.window == (time(23, 30), time(5)) and config.idle
    bad = admin.post("/admin/plugins/schedule", data={"start": "1am", "end": "05:00"}, follow_redirects=True)
    assert "hours and minutes" in bad.data.decode()


def test_settings_are_for_admins_only(ctx, admin):
    other = ctx.test_client()
    signup(other, "ann")
    assert other.get("/plugins/captions/settings").status_code in (302, 403)
    assert other.get("/plugins/captions/queue").status_code in (302, 403)
    assert other.post("/plugins/captions/queue/videos/pause").status_code in (302, 403)
    with tx(ctx) as w:
        assert store.status(w, KEY).paused is None


# Library → Captions


def test_queue_page_moves_to_front_and_pauses(ctx, admin, monkeypatch):
    monkeypatch.setattr(worker, "available", lambda: True)
    with tx(ctx) as w:
        turn_on(w, unknown="en")
        eps = episodes(w, 4)
        queue.enqueue(w, [(e.id, "library") for e in eps])
    # Its sidebar item opens the queue; its old address does too.
    assert admin.get("/plugins/captions/").headers["Location"].endswith("/plugins/captions/queue")
    page = admin.get("/plugins/captions/queue").data.decode()
    assert "Up next" in page and "Episode 1" in page and "Library" in page and "Settings" in page
    # Every row but the first has a Move to front button.
    assert page.count("data-queue-front hidden>") == 1 and page.count("data-queue-front>") == 3
    with tx(ctx) as w:
        ids = {j.subject: j.id for j in jobs(w)}
    response = admin.post(f"/plugins/captions/queue/videos/jobs/{ids[eps[2].id]}/front")
    assert response.status_code == 302
    assert admin.post(f"/plugins/captions/queue/videos/jobs/{ids[eps[3].id]}/front", headers={"X-Requested-With": "fetch"}).status_code == 204
    with tx(ctx) as w:
        assert [j.subject for j in jobs(w)][:2] == [eps[3].id, eps[2].id]
        assert jobs(w)[0].reason == "moved"
    assert admin.post("/plugins/captions/queue/videos/pause").status_code == 302
    with tx(ctx) as w:
        assert store.status(w, KEY).paused["name"] == "dana"
    page = admin.get("/plugins/captions/queue").data.decode()
    assert "Paused" in page and "Resume" in page
    admin.post("/plugins/captions/queue/videos/resume")
    with tx(ctx) as w:
        assert store.status(w, KEY).paused is None


def test_queue_pages_and_recently_finished(ctx, admin, monkeypatch):
    monkeypatch.setattr(store, "PAGE", 2)
    with tx(ctx) as w:
        turn_on(w, unknown="en")
        eps = episodes(w, 5)
        queue.enqueue(w, [(e.id, "library") for e in eps])
        finish(w, eps[0].id, "failed", "the file couldn’t be read")
        finish(w, eps[1].id, "replaced")
    page = admin.get("/plugins/captions/queue").data.decode()
    assert "Recently finished" in page and "failed: the file couldn’t be read" in page and "real captions arrived" in page
    more = page.split('class="cap-more"><a href="')[1].split('"')[0].replace("&amp;", "&")
    second = admin.get(more).data.decode()
    assert "Episode 5" in second and "Episode 3" not in second and "Recently finished" not in second


def test_queue_page_reads_in_bulk(ctx, admin):
    with tx(ctx) as w:
        turn_on(w, unknown="en")
        few = episodes(w, 2, series="A")
        queue.enqueue(w, [(e.id, "library") for e in few])
        finish(w, few[0].id, "done", result={"language": "en"})
    admin.get("/plugins/captions/queue")  # the first visit writes the session's details
    before = statements(ctx, admin, "/plugins/captions/queue")
    with tx(ctx) as w:
        more = episodes(w, 6, series="B")
        queue.enqueue(w, [(e.id, "my_list") for e in more])
        for e in more[:3]:
            finish(w, e.id, "done", result={"language": "en"})
    assert statements(ctx, admin, "/plugins/captions/queue") == before


def test_live_part_and_now_captioning(ctx, admin):
    with tx(ctx) as w:
        turn_on(w, unknown="en")
        video = add_video(w, "a.mp4", "Stalker")
        w.get(Video, video.id).duration_s = 100.0
        queue.enqueue(w, [(video.id, "continue")])
        job = job_of(w, KEY, video.id)
        store.set_checkpoint(w, KEY, job.id, {"resume_s": 40.0})
        w.execute(store.QueueJob.__table__.update().where(store.QueueJob.id == job.id).values(done=40.0, of=100.0))
    live = admin.get("/plugins/captions/queue/videos/live").data.decode()
    assert "Stopped partway" in live and "40%" in live and 'data-open="true"' in live


def test_state_says_when_this_server_runs_no_worker(ctx, monkeypatch):
    monkeypatch.setattr(worker, "available", lambda: True)
    monkeypatch.setattr(runner, "local_now", lambda: datetime(2026, 1, 1, 2).astimezone())
    with tx(ctx) as w:
        turn_on(w)
    bound = registry.get(KEY)
    with ctx.app_context():
        ctx.config["NIGHTLY"] = False
        assert runner.current_state(get_db(), bound) == "no_worker"
        ctx.config["NIGHTLY"] = True
        assert runner.current_state(get_db(), bound) == "empty"
        ctx.config["NIGHTLY"] = False


def test_the_size_of_the_models_counts_each_file_once(ctx, admin):
    with ctx.app_context():
        folder = context("captions").files / worker.MODELS
    (folder / "snapshots").mkdir(parents=True)
    (folder / "model").write_bytes(b"0" * 20_000_000)
    (folder / "snapshots" / "model.bin").symlink_to(folder / "model")
    assert "0.02 GB is there now" in admin.get("/plugins/captions/settings").data.decode()


def test_it_waits_for_its_libraries_and_says_so(ctx, admin, without_libraries):
    with ctx.app_context():
        assert runner.decide(get_db(), registry.get(KEY)) == "libraries"
    page = admin.get("/plugins/captions/settings").data.decode()
    assert "Nothing is captioned yet" in page and "can’t make captions" not in page
    assert "Its libraries aren’t here" in admin.get("/admin/plugins").data.decode()


def test_a_server_without_ffmpeg_says_so(ctx, admin, monkeypatch):
    monkeypatch.setattr(worker, "available", lambda: False)
    page = admin.get("/plugins/captions/queue").data.decode()
    assert "Not available on this server" in page and "ffmpeg isn’t installed" in page
    manage = admin.get("/admin/plugins").data.decode()
    assert "ffmpeg isn’t installed here" in manage
    assert "can’t make captions" in admin.get("/plugins/captions/settings").data.decode()


# Manage library's panel


def test_manage_library_shows_the_panel_while_captions_are_on(ctx, admin):
    with ctx.app_context():
        lifecycle.disable("captions")
    assert 'id="queue-captions-videos-h"' not in admin.get("/library").data.decode()
    with ctx.app_context():
        lifecycle.enable("captions")
    with tx(ctx) as w:
        turn_on(w, unknown="en")
        video = add_video(w, "a.mp4", "Ikiru")
        queue.enqueue(w, [(video.id, "new")])
    page = admin.get("/library").data.decode()
    assert 'id="queue-captions-videos-h"' in page and "Ikiru" in page and "In the queue" in page


# The Captions section of metadata


def _video_form(app, video_id, **extra):
    with app.app_context():
        video = get_db().get(Video, video_id)
        data = {"title": video.title, "kind": video.kind, "year": "", "series": "", "season_no": "", "episode_no": "", "description": ""}
        data.update(extra)
    return data


def test_video_settings_remove_what_no_longer_fits_and_requeue(ctx, admin):
    with tx(ctx) as w:
        turn_on(w, unknown="en", languages=[{"code": "en", "to": "en"}, {"code": "ja", "to": "en"}])
        video = add_video(w, "spirited.mp4", "Spirited Away")
    make_auto(ctx, video.id, "en", "en")
    page = admin.get(f"/library/videos/{vid(ctx, video.id)}").data.decode()
    assert "Auto-generated" in page and "Generate captions" in page
    # Japanese speech: the English made from English speech doesn't fit; it's queued again to translate.
    response = admin.post(f"/library/videos/{vid(ctx, video.id)}", data=_video_form(ctx, video.id, cap_spoken="ja", cap_make=""))
    assert response.status_code == 302
    assert not auto_file(ctx, video.id).exists()
    with tx(ctx) as w:
        assert job_of(w, KEY, video.id).state == "queued"
    # Burned in: nothing to make, so it leaves the queue.
    admin.post(f"/library/videos/{vid(ctx, video.id)}", data=_video_form(ctx, video.id, cap_spoken="ja", cap_make="burned"))
    with tx(ctx) as w:
        assert job_of(w, KEY, video.id) is None
        assert w.get(CaptionVideoChoice, w.get(Video, video.id).id).captions == "burned"


def test_an_unchanged_plan_keeps_the_queue_row(ctx, admin):
    with tx(ctx) as w:
        turn_on(w, unknown="en")
        video = add_video(w, "a.mp4", "A")
        queue.enqueue(w, [(video.id, "next_episode")])
    admin.post(f"/library/videos/{vid(ctx, video.id)}", data=_video_form(ctx, video.id, cap_spoken="en", cap_make=""))
    with tx(ctx) as w:
        assert job_of(w, KEY, video.id).reason == "next_episode"


def test_series_settings_apply_to_its_episodes(ctx, admin):
    with tx(ctx) as w:
        turn_on(w, unknown="en")
        eps = episodes(w, 3)
        queue.enqueue(w, [(e.id, "library") for e in eps])
        series_id = eps[0].series_id
    for e in eps:
        make_auto(ctx, e.id, "en", "en")
    with ctx.app_context():
        url = f"/series/{public_ids.encode('series', series_id)}/edit"
    assert "Save captions" in admin.get(url).data.decode()
    with ctx.app_context():
        save = f"/plugins/captions/series/{public_ids.encode('series', series_id)}"
    assert admin.post(save, data={"cap_spoken": "none", "cap_make": "off", "next": url}).status_code == 302
    with tx(ctx) as w:
        assert w.get(CaptionSeriesChoice, series_id).captions == "off"
    assert admin.post(save, data={"cap_spoken": "none", "cap_make": "", "next": url}).status_code == 302
    with tx(ctx) as w:
        assert w.get(Series, series_id).spoken_language == "none"
        assert jobs(w) == []
    assert not any(auto_file(ctx, e.id).exists() for e in eps)


# Backups


def test_caption_settings_go_with_the_settings_backup(ctx):
    with tx(ctx) as w:
        turn_on(w, idle=True, languages=[{"code": "ru", "to": "en"}])
        saved = cc.export(w)
        saved_schedule = schedule.export(w)
    assert json.loads(json.dumps(saved))["languages"] == [{"code": "ru", "to": "en"}]
    # The window and "while nobody's watching" are the server's schedule, backed up on its own.
    assert "idle" not in saved and saved_schedule["idle"] is True
    with tx(ctx) as w:
        cc.save(w, cc.Config())
        schedule.save(w, schedule.Schedule())
    with tx(ctx) as w:
        cc.restore(w, saved)
        assert schedule.restore(w, saved_schedule)
        config = cc.load(w)
        assert config.enabled and config.idle and config.languages == [{"code": "ru", "to": "en"}]


def test_the_panel_refreshes_on_its_own(ctx, admin):
    with tx(ctx) as w:
        turn_on(w, unknown="en")
        video = add_video(w, "a.mp4", "Ikiru")
        queue.enqueue(w, [(video.id, "new")])
    panel = admin.get("/plugins/captions/queue/videos/panel").data.decode()
    assert "data-queue-panel" in panel and "Ikiru" in panel
    assert "js/queue.js" in admin.get("/library").data.decode()


def test_progress_shows_within_a_chunk(ctx, monkeypatch):
    with tx(ctx) as w:
        turn_on(w, unknown="en")
        video = add_video(w, "film.mp4", "Film")
        video_id = video.id
        queue.enqueue(w, [(video.id, "new")])
    monkeypatch.setitem(ctx.config, "CONTENT_DIR", ctx.config["DATA_DIR"])
    (ctx.config["DATA_DIR"] / "film.mp4").write_bytes(b"x")
    shown = []
    monkeypatch.setattr(runner, "SHOW_S", 0)
    real = runner._set_state
    monkeypatch.setattr(runner, "_set_state", lambda key, state, **values: shown.append(values.get("progress_done")) or real(key, state, **values))

    def stopped(command, should_stop, on_line, cwd=None):
        out = command[command.index("--out") + 1]
        open(out, "w").write("WEBVTT\n\n")
        for line in ("heard 12.5", "heard 40.0", "progress 300.0", "heard 320.0"):
            on_line(line)
        return None  # stopped: back in the queue at the last whole chunk

    monkeypatch.setattr(worker, "run_child", stopped)
    with ctx.app_context():
        assert run_once(KEY)[1] == runner.Stopped()
    with tx(ctx) as w:
        assert job_of(w, KEY, video_id).checkpoint == {"resume_s": 300.0}
    assert [12.5, 40.0, 300.0, 320.0] == [s for s in shown if s][:4]
