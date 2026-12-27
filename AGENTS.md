# Captions

A Sanjuro plugin that makes captions, on the server, for videos that have none in their spoken language. `README.md` says what's here and
how it's tested and released; Sanjuro's `docs/plugins.md` says how a plugin works.

- Before every push, in a Sanjuro checkout: `bin/dev test-plugin path/to/plugin-captions` and
  `bin/dev flask plugins pack path/to/plugin-captions`. The first runs its tests, the second checks the plugin, and installs and
  uninstalls it in an empty library.
- It imports only `sanjuro.plugin_api` of Sanjuro. What it needs beyond that is added there first.
- `sanjuro_captions/transcribe.py` is a program of its own, and the only file that may import what `requirements.txt` names. That
  file is made from `requirements.in`, as the README says, never edited by hand.

This repository is public. The rules in `.cursor/rules/` apply to all agents, not only Cursor: read every file there before
working on a change, and follow them in files, commit messages and pull requests. They're copies of Sanjuro's: change them
there, then here. The **Check** workflow fails when they differ.
