# Captions for Sanjuro

Makes captions on the server for videos that have none in their spoken language, so nothing is sent anywhere to be
transcribed. They're marked as auto-generated, and replaced as soon as a scan finds real ones.

It works at night or while nobody's watching, one video at a time and at low priority: about 25 minutes for an hour of English
video on a small server. In its settings, an admin chooses the languages to caption, and whether other languages are translated
into English. A series or a video can have its own setting. Your files are only read.

## Installing it

In Sanjuro, an admin installs it from **Library → Plugins → Browse**. The server then downloads the libraries that turn speech
into text (about 120 MB, 280 MB unpacked), and with the first video, the speech models (about 0.6 GB).

## What's here

| Path | What it is |
|---|---|
| `sanjuro_captions/__init__.py` | Its manifest (`PLUGIN`): everything it does and uses. |
| `sanjuro_captions/plan.py` | What a video should get: its spoken language, and the language of its captions. |
| `sanjuro_captions/config.py` | Its settings: the languages captioned, and what an unknown language becomes. |
| `sanjuro_captions/queue.py`, `signals.py`, `walk.py` | Which videos wait for captions, and what moves one up. |
| `sanjuro_captions/worker.py` | Captioning one video. |
| `sanjuro_captions/transcribe.py` | The program that listens to a video, run beside the server. |
| `sanjuro_captions/edits.py`, `web.py` | Its fields and panel on the edit pages, and its settings page. |
| `sanjuro_captions/backup.py` | Its part of a backup: the settings and the choices. |
| `sanjuro_captions/licenses/` | The licenses of what it uses that comes without a copy. |
| `requirements.txt` | The Python packages `transcribe.py` uses, made from `requirements.in`. |
| `tests/` | Its tests, which run on Sanjuro's own test server. |

## Working on it

With a checkout of Sanjuro beside this one:

```
cd path/to/sanjuro
SANJURO_PLUGIN_PATH=path/to/plugin-captions bin/dev run
bin/dev test-plugin path/to/plugin-captions
```

There, `flask plugins libraries captions` downloads its libraries, and `flask plugins run captions` takes one turn of its queue.

## Changing its libraries

Change `requirements.in`, then make `requirements.txt` again with the Python of Sanjuro's image:

```
docker run --rm -v "$PWD":/w -w /w python:3.13-slim sh -c 'pip install -q pip-tools &&
  pip-compile -q -U --generate-hashes --strip-extras --no-emit-index-url --allow-unsafe requirements.in'
```

The **Check** workflow downloads them as a server does, and fails for a package under a license Sanjuro doesn't know. Caption
something with the new ones before releasing.

## Releasing

1. Change `VERSION` in `sanjuro_captions/__init__.py`, and commit.
2. Tag the commit `v` and the version (`v1.0.1`), and push the tag.

The release's notes are the titles of the pull requests since the one before that changed the plugin itself. People read
them when they're offered the update, so write those titles for them.

The **Release** workflow makes `captions-<version>.zip` and publishes the release with it attached. Sanjuro's list of plugins
has it within about an hour.

## Licence

Apache License 2.0: see `LICENSE`.
