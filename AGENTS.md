# AGENTS.md

Guidance for coding agents working on `traktor-nml`.

## What this is

`traktor-nml` reconciles a Traktor `collection.nml` against the audio files in the lane directories: it repoints
entries whose file was replaced, adds lane files the collection has never seen, and reports entries whose file is
gone (`purge` is the one verb that removes them). The MCP surface over this library is the separate
[traktor-mcp](https://github.com/alchimestre/traktor-mcp) repository; reconciliation logic belongs here.

## Layout

- `src/traktor_nml/config.py` - `[paths]` in the TOML config: `collection`, `lossless`, `lossy`, `state`.
  Read from `config.toml` beside the checkout, or the file passed with `--config`.
- `src/traktor_nml/nml.py` - Traktor's file format: path escaping, `LOCATION` <-> `Path`, playlist keys,
  entry spans, backup and atomic replace.
- `src/traktor_nml/files.py` - lane scan, mutagen header/tag reading, name folding (`stem_key`).
- `src/traktor_nml/sync.py` - `plan`, `write`/`run`, `status`, `purge`; the per-entry decisions.
- `src/traktor_nml/cli.py` - the CLI (`traktor-nml`, `status`, `apply`, `purge`, `verify`).
- `config.example.toml` - documented example configuration.

## Invariants

- `plan`, `status`, and `purge` without `apply` write nothing.
- `apply` and `purge --apply` refuse while Traktor is running. Every write takes one backup
  (`collection.nml.<UTC stamp>.backup`) beside the collection first.
- A write is a text edit of the original file, never a re-serialize: entries nobody changes stay byte for byte as
  Traktor wrote them. Do not replace this with `ET.tostring` over the whole tree.
- Path encoding: `/` is `/:` and a literal `:` is `//`. `split`, `location`, and `key_of` must round-trip every
  `LOCATION` (see `tests/test_nml.py`).
- Windows: Traktor stores the drive in `LOCATION@VOLUME` (`X:`) and roots `DIR` at the volume (`/:_...`).
  `location()` prepends the drive for drive-letter volumes, `split(path, volume)` strips it, and a playlist key is
  `VOLUME` + encoded volume-rooted path (`X:/:_Music/:files/:...`).
- Lane scanning recurses through subfolders, skips dotfiles and dot-directories, and deduplicates by `path_key`
  across both lanes.
- A repoint keeps track metadata (cues, play count, import date, playlist membership) and drops audio-derived data
  (`AUDIO_ID`, `TEMPO`, `LOUDNESS`, `MUSICAL_KEY`, auto grid, analyzed `FLAGS`); the user re-analyzes in Traktor
  with Check Consistency -> Analyze.
- Unreadable audio and names Traktor would rewrite (`U+FEFF`) are reported, never guessed at or written. Two
  candidates carrying the same folded stem are never guessed between.
- `purge` moves playlist references to a kept entry with the same folded artist+title, or drops them; it reports
  cues and play counts that go with each entry.

## Development

```sh
uv sync
uv run pytest
```

Tests that need a real Traktor collection skip when none is installed. Release steps are in `README.md` under
Publishing.
