"""The reconciliation itself: what every entry is owed, and the one write that settles it.

The decision per entry is deliberately narrow. An entry whose file is there keeps everything but its genre,
which follows the file's genre tag when that tag says something else. An entry whose file is gone is either
**repointed** at the file that replaced it, or reported — as a duplicate the collection holds elsewhere, or as
a file that is not there and was not replaced. A file in a lane that no entry points at is **added**. Nothing
is ever removed: a file that is not there may be a detached drive, and an entry that is gone is cheaper to
look at than to lose.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from . import nml
from .config import Config
from .files import (
    Tags,
    facts_of,
    fold,
    lane,
    path_key,
    readable,
    stem_key,
    tags_of,
    unwritable,
)
from .nml import TraktorRunning, location

# The cue Traktor computes from the audio rather than one placed by hand: an auto grid is worth nothing on a
# file whose length the app has not measured.
AUTO_GRID = "4"

# Why an entry's file being gone reads the way it does. The two are different news: a lane file that vanished
# is a gap in the library, while a file outside both lanes was never this tool's to place — Traktor's own
# recordings live in `~/Music/Traktor/Recordings`, and their going missing is the app's business, not the
# pipeline's.
INSIDE = "nothing on disk carries the name"
OUTSIDE = "outside both lanes"


@dataclass
class Repoint:
    """One entry that describes a file a run replaced, and the file it made instead."""

    entry: ET.Element
    was: Path
    now: Path
    why: str


@dataclass
class Gone:
    """One entry whose file is not there, with the reason it is worth reading."""

    was: Path
    why: str


@dataclass
class Regenre:
    """One entry whose file is there and now carries a different genre tag than the collection shows."""

    entry: ET.Element
    path: Path
    genre: str


@dataclass
class Plan:
    """What reconciling the collection against the lanes comes to, before anything is written.

    A snapshot: the parsed entries, the files on disk, and the pipeline's records as they were read. Every
    report below is derived from it rather than from a previous run's output, so a reader sees what a writer
    would do right now.
    """

    where: Path
    volume: str
    entries: list[ET.Element] = field(default_factory=list, repr=False)
    # The document's root as parsed, so a purge can count the playlist references to a dead entry without
    # reading the file a second time.
    root: ET.Element | None = field(default=None, repr=False)
    total: int = 0
    kept: int = 0
    repoints: list[Repoint] = field(default_factory=list)
    additions: list[Path] = field(default_factory=list)
    regenres: list[Regenre] = field(default_factory=list)
    superseded: list[Gone] = field(default_factory=list)
    missing: list[Gone] = field(default_factory=list)
    # Lane files this tool will not write an entry for, with the reason: not readable audio at all, or a name
    # Traktor cannot keep (see `files.unwritable`). Both are reported rather than acted on.
    unsupported: list[tuple[Path, str]] = field(default_factory=list)

    def gone(self) -> list[Gone]:
        return self.superseded + self.missing

    def writes(self) -> int:
        return len(self.repoints) + len(self.additions) + len(self.regenres)

    def report(self) -> str:
        parts = [f"{len(self.repoints)} repointed", f"{len(self.additions)} added",
                 f"{len(self.regenres)} genre refreshed", f"{self.kept} left alone"]
        if self.gone():
            parts.append(f"{len(self.gone())} whose file is gone")
        if self.unsupported:
            parts.append(f"{len(self.unsupported)} it cannot place")
        return " · ".join(parts)

    def lines(self) -> list[str]:
        """The report as lines: every action named, then everything reported rather than acted on."""
        out: list[str] = []
        for repoint in self.repoints:
            out.append(f"repoint  {repoint.was.name}")
            out.append(f"    ->   {repoint.now.name}   ({repoint.why})")
        for path in self.additions:
            out.append(f"add      {path.name}")
        for regenre in self.regenres:
            out.append(f"genre    {regenre.path.name} — {regenre.entry.find('INFO').get('GENRE', '')!r} -> "
                       f"{regenre.genre!r}")
        for one in self.gone():
            out.append(f"gone     {one.was.name} — {one.why}")
        for path, why in self.unsupported:
            out.append(f"skip     {path.name} — {why}")
        return out


def identity(entry: ET.Element) -> tuple[str, str]:
    """What Traktor calls the track: the two names it displays, folded.

    The collection's own answer to "have I got this?", separate from the name a file carries, because the two
    copies of a track can be named quite differently (`… [Free DL].m4a` beside `… .aiff`). It only ever labels
    a report: nothing is written from it, and the pipeline's ±1 s length test is not available for a file that
    is gone.
    """
    return fold(entry.get("ARTIST") or ""), fold(entry.get("TITLE") or "")


def replacements(config: Config) -> dict[str, Path]:
    """Which file replaced which, out of music-agent's own records: `replaces` → `local_path`, newest last.

    Read as **data** rather than imported: the job state is a documented on-disk format — one JSON object per
    track — and a record carrying both fields is the pipeline's own word that a file took another's place, which
    is the strongest evidence a repoint can have. A later run's record for the same track overrides an earlier
    one's, which is why the runs are read oldest first.
    """
    found: dict[str, Path] = {}
    if not config.state.is_dir():
        return found
    for job in sorted(path for path in config.state.iterdir() if path.is_dir()):
        tracks = job / "tracks.jsonl"
        if not tracks.is_file():
            continue
        for line in tracks.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("replaces") and record.get("local_path"):
                found[path_key(record["replaces"])] = Path(record["local_path"])
    return found


def plan(config: Config) -> Plan:
    """Read the collection and the lanes, and decide per entry what to do — writing and moving nothing.

    Two things establish that a file replaced a file, in this order: the run that made it, and the name it
    carries. Only a file no entry points at can be a replacement, which is what keeps a repoint from putting
    the same track into the collection twice.
    """
    where = nml.find(config.collection)
    _text, root, entries = nml.read(where)
    found = Plan(where=where, volume=nml.volume_of(entries), entries=entries, root=root, total=len(entries))

    claimed = {path_key(location(entry)) for entry in entries}
    files = lane(config)
    found.unsupported = [(path, "not readable audio") for path in files if not readable(path)]
    found.unsupported += [(path, why) for path in files if (why := unwritable(path))]
    unsupported = {path_key(path) for path, _why in found.unsupported}
    spare = {path_key(path): path for path in files
             if path_key(path) not in claimed and path_key(path) not in unsupported}
    found.kept = sum(1 for entry in entries if location(entry).is_file())

    by_name: dict[str, list[Path]] = {}
    for path in spare.values():
        by_name.setdefault(stem_key(path), []).append(path)
    held = {identity(entry) for entry in entries if location(entry).is_file()}
    known = replacements(config)
    lanes = [path_key(folder) for folder in config.lanes()]

    for entry in entries:
        was = location(entry)
        if was.is_file():
            continue
        now = known.get(path_key(was))
        why = "the run that made it"
        if now is None or path_key(now) not in spare:
            candidates = by_name.get(stem_key(was), [])
            if len(candidates) > 1:
                found.missing.append(Gone(
                    was, "several files carry the name: " + ", ".join(one.name for one in candidates)))
                continue
            now = candidates[0] if candidates else None
            why = "the name it carries"
        if now is not None:
            found.repoints.append(Repoint(entry=entry, was=was, now=now, why=why))
            spare.pop(path_key(now), None)
            if (group := by_name.get(stem_key(now))) and now in group:
                group.remove(now)
            continue
        named = identity(entry)
        if named[1] and named in held:
            found.superseded.append(Gone(was, "the collection holds this track already"))
        elif any(path_key(was).startswith(f"{one}/") for one in lanes):
            found.missing.append(Gone(was, INSIDE))
        else:
            found.missing.append(Gone(was, f"{OUTSIDE} — {short(was.parent)}"))

    found.additions = sorted(spare.values())
    found.regenres = regenres(entries, files, unsupported)
    return found


def regenres(entries: list[ET.Element], files: list[Path], unsupported: set[str]) -> list[Regenre]:
    """Entries in a lane whose file's genre tag is set and differs from the collection's GENRE.

    A blank file genre leaves the collection's value alone: a file that says nothing is not news.
    """
    in_lane = {path_key(path): path for path in files if path_key(path) not in unsupported}
    found: list[Regenre] = []
    for entry in entries:
        path = in_lane.get(path_key(location(entry)))
        info = entry.find("INFO")
        if path is None or info is None:
            continue
        genre = tags_of(path).genre
        if genre and info.get("GENRE", "") != genre:
            found.append(Regenre(entry=entry, path=path, genre=genre))
    return found


def short(path: Path) -> str:
    """A directory with the home prefix abbreviated, for a report line."""
    text = str(path)
    home = str(Path.home())
    return text.replace(home, "~", 1) if text.startswith(home) else text


def numbers(info: ET.Element, facts) -> None:
    """The file-derived numbers on an INFO, replaced rather than left describing a file that is gone."""
    for name in ("FILESIZE", "BITRATE", "PLAYTIME", "PLAYTIME_FLOAT"):
        info.attrib.pop(name, None)
    if facts.size_kb:
        info.set("FILESIZE", str(facts.size_kb))
    if facts.bit_rate:
        info.set("BITRATE", str(facts.bit_rate))
    if facts.seconds:
        info.set("PLAYTIME", str(facts.seconds))
    if facts.length:
        info.set("PLAYTIME_FLOAT", f"{facts.length:.6f}")


def released(value: str) -> str:
    """A release date in the shape Traktor writes, or nothing at all.

    All 104 dates in the collection are a full `2024/12/4`, so a tag carrying only a year — or the `20211124`
    blob one of the files holds — is either filled out from the digits it does have or left off. Leaving it off
    loses a year from a column; writing a shape the app never writes puts a string into its collection that
    nothing has ever read.
    """
    digits = re.findall(r"\d+", value)
    if len(digits) == 1 and len(digits[0]) == 8:
        digits = [digits[0][:4], digits[0][4:6], digits[0][6:]]
    if len(digits) < 3:
        return ""
    return f"{digits[0]}/{int(digits[1])}/{int(digits[2])}"


def _tag_fields(info: ET.Element, written: Tags) -> None:
    """The file's genre replaces the old value; other tag fields only change when present."""
    info.attrib.pop("GENRE", None)
    for name, value in (("GENRE", written.genre), ("LABEL", written.label),
                        ("RELEASE_DATE", released(written.year))):
        if value:
            info.set(name, value)


def repoint_entry(entry: ET.Element, path: Path, written: Tags, when: tuple[str, str]) -> None:
    """Move one entry onto the file that replaced the one it described.

    The location and the numbers that describe a file change; the cues, the play count, the last played and the
    import date do not, because they describe the track rather than the bytes. The fingerprint and everything
    the analyzer computed from the old encode go, so that what the app shows next was measured on the file it
    now points at — which is the mistake that was caught in rekordbox when a repointed row kept the old file's
    metadata.
    """
    entry.set("MODIFIED_DATE", when[0])
    entry.set("MODIFIED_TIME", when[1])
    entry.attrib.pop("AUDIO_ID", None)
    for name_of, value in (("TITLE", written.title), ("ARTIST", written.artist)):
        if value:
            entry.set(name_of, value)
    if (where := entry.find("LOCATION")) is not None:
        directory, name = nml.split(path, where.get("VOLUME") or "")
        where.set("DIR", directory)
        where.set("FILE", name)
    for name_of in ("TEMPO", "LOUDNESS", "MUSICAL_KEY"):
        if (child := entry.find(name_of)) is not None:
            entry.remove(child)
    for cue in entry.findall("CUE_V2"):
        if cue.get("TYPE") == AUTO_GRID:
            entry.remove(cue)
    if (info := entry.find("INFO")) is not None:
        info.attrib.pop("FLAGS", None)          # what said "analyzed", which it is not any more
        info.attrib.pop("KEY", None)            # the key the analysis found
        numbers(info, facts_of(path))
        _tag_fields(info, written)
    if (modified := entry.find("MODIFICATION_INFO")) is not None:
        modified.set("AUTHOR_TYPE", "importer")


def added_entry(path: Path, volume: str, when: tuple[str, str]) -> ET.Element:
    """A new entry for a file the collection has never seen, in the shape Traktor writes for an importer's
    work: the names and the numbers the file carries, and nothing the analyzer would have to measure."""
    written = tags_of(path)
    directory, name = nml.split(path, volume)
    entry = ET.Element("ENTRY", {"MODIFIED_DATE": when[0], "MODIFIED_TIME": when[1]})
    entry.set("TITLE", written.title or path.stem)
    if written.artist:
        entry.set("ARTIST", written.artist)
    ET.SubElement(entry, "LOCATION",
                  {"DIR": directory, "FILE": name, "VOLUME": volume, "VOLUMEID": volume})
    if written.album:
        ET.SubElement(entry, "ALBUM", {"TITLE": written.album})
    ET.SubElement(entry, "MODIFICATION_INFO", {"AUTHOR_TYPE": "importer"})
    info = ET.SubElement(entry, "INFO", {"IMPORT_DATE": when[0]})
    numbers(info, facts_of(path))
    _tag_fields(info, written)
    return entry


def write(found: Plan, *, backup: bool = True) -> Path | None:
    """Write the plan into the collection: one backup, one edit, and the app's own bytes everywhere else.

    The edits are made on the text rather than by re-serializing the document, so an entry nobody is repointing
    comes out exactly as Traktor left it — including the fingerprint that would otherwise be re-encoded on
    every entry in the file.
    """
    if nml.running():
        raise TraktorRunning(
            "Traktor is running, and it rewrites the collection as it exits — over anything written while it "
            "was up: close it, then run this again"
        )
    if not found.writes():
        return None

    where = found.where
    text = where.read_text(encoding="utf-8")
    spans = nml.entry_spans(text, found.entries)
    when = nml.stamp()

    edits: list[tuple[int, int, str]] = []
    for repoint in found.repoints:
        where_at = spans.get(id(repoint.entry))
        if where_at is None:
            raise nml.Changed(
                f"{where} is not the collection that was read: {repoint.was.name} is not in it")
        repoint_entry(repoint.entry, repoint.now, tags_of(repoint.now), when)
        edits.append((where_at[0], where_at[1], nml.entry_text(repoint.entry)))
    for regenre in found.regenres:
        where_at = spans.get(id(regenre.entry))
        if where_at is None:
            raise nml.Changed(f"{where} is not the collection that was read: {regenre.path.name} is not in it")
        regenre.entry.find("INFO").set("GENRE", regenre.genre)
        edits.append((where_at[0], where_at[1], nml.entry_text(regenre.entry)))
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]

    # A playlist references a track by its volume and path, so an entry that moved has to move in every
    # playlist that held it, or the track drops out of them.
    for repoint in found.repoints:
        was = nml.key_of(repoint.was, found.volume)
        text = text.replace(f'KEY="{was}"', f'KEY="{nml.key_of(repoint.now, found.volume)}"')

    if found.additions:
        added = "".join(f"{nml.entry_text(added_entry(path, found.volume, when))}\n"
                        for path in found.additions)
        anchor = "</COLLECTION>"
        if anchor not in text:
            raise nml.CollectionMissing(f"{where} holds no COLLECTION to add to")
        text = text.replace(anchor, f"{added}{anchor}", 1)

    counted = f'<COLLECTION ENTRIES="{found.total}">'
    if counted not in text:
        raise nml.Changed(f"{where} says something other than {counted}")
    text = text.replace(counted, f'<COLLECTION ENTRIES="{found.total + len(found.additions)}">', 1)

    written = nml.backup(where) if backup else None
    nml.replace(where, text)
    return written


def run(config: Config, *, apply: bool = False, backup: bool = True) -> tuple[Plan, Path | None]:
    """Read, decide, and write only when asked — the whole tool in one call, for both front ends."""
    found = plan(config)
    if not apply or not found.writes():
        return found, None
    return found, write(found, backup=backup)


def status(config: Config) -> str:
    """Where the collection and the lanes stand, in one paragraph and without listing anything."""
    found = plan(config)
    return (
        f"{found.where}\n"
        f"{found.total} entries · {found.kept} whose file is there · {len(lane(config))} files in the lanes\n"
        f"{len(found.repoints)} to repoint · {len(found.additions)} to add · "
        f"{len(found.regenres)} genre to refresh · "
        f"{len(found.superseded)} duplicate · {len(found.missing)} missing · "
        f"{len(found.unsupported)} it cannot place · {len(removals(config))} to purge"
    )


# --- taking the incoherent entries out --------------------------------------------------------------------


@dataclass
class Removal:
    """One entry a purge would take out of the collection, and what goes with it."""

    entry: ET.Element
    was: Path
    why: str
    playlist_keys: int = 0
    held_by: Path | None = None
    cues: int = 0
    played: int = 0

    def cost(self) -> str:
        """What removing this entry costs, in the words the report uses — nothing, usually."""
        parts: list[str] = []
        if self.playlist_keys and self.held_by is not None:
            parts.append(f"{self.playlist_keys} playlist "
                         f"{'entry' if self.playlist_keys == 1 else 'entries'} moved to "
                         f"{self.held_by.name}")
        elif self.playlist_keys:
            parts.append(f"{self.playlist_keys} playlist "
                         f"{'entry' if self.playlist_keys == 1 else 'entries'} dropped")
        if self.cues:
            parts.append(f"{self.cues} {'cue' if self.cues == 1 else 'cues'}")
        if self.played:
            parts.append(f"played {self.played}")
        return ", ".join(parts)

    def line(self) -> str:
        cost = self.cost()
        return f"remove   {self.was.name} — {self.why}" + (f"  ({cost})" if cost else "")


def _playlist_keys(root: ET.Element | None) -> dict[str, int]:
    """How many playlist entries reference each track key."""
    counted: dict[str, int] = {}
    if root is None:
        return counted
    playlists = root.find("PLAYLISTS")
    if playlists is None:
        return counted
    for node in playlists.findall(".//PRIMARYKEY"):
        key = node.get("KEY")
        if key:
            counted[key] = counted.get(key, 0) + 1
    return counted


def removals(config: Config) -> list[Removal]:
    """Every entry whose file is gone, with what removing it would cost and where its references would go.

    A collection is an index of files that exist, and an entry pointing at nothing is residue: the user's word is
    that a missing file is incoherence rather than a detached drive. This says what a purge would take out
    without writing anything — which is what the `purge` verb shows before `--apply` is given.
    """
    return _removals(plan(config))


def _removals(found: Plan) -> list[Removal]:
    """The same, off a plan already read — so that a purge writes from the very elements it decided on."""
    by_path = {location(entry): entry for entry in found.entries}
    surviving = {identity(entry): location(entry) for entry in found.entries if location(entry).is_file()}
    keys = _playlist_keys(found.root)

    out: list[Removal] = []
    for one in found.gone():
        entry = by_path.get(one.was)
        if entry is None:
            continue
        info = entry.find("INFO")
        out.append(Removal(
            entry=entry,
            was=one.was,
            why=one.why,
            playlist_keys=keys.get(nml.key_of(one.was, found.volume), 0),
            held_by=surviving.get(identity(entry)) if (entry.get("TITLE") or "") else None,
            cues=sum(1 for cue in entry.findall("CUE_V2") if cue.get("HOTCUE", "-1") != "-1"),
            played=int((info.get("PLAYCOUNT") if info is not None else None) or 0),
        ))
    return out


def _drop_playlist_entries(text: str, key: str) -> str:
    """Take the playlist entries that reference a key out of the document entirely."""
    marker = f'KEY="{key}"'
    while (at := text.find(marker)) >= 0:
        start, end = text.rfind("<ENTRY", 0, at), text.find("</ENTRY>", at)
        if start < 0 or end < 0:
            break
        text = text[:start] + text[end + len("</ENTRY>"):]
    return text


def purge(config: Config, *, apply: bool = False, backup: bool = True) -> tuple[list[Removal], Path | None]:
    """Take every entry whose file is gone out of the collection: one backup, one edit, nothing else touched.

    What referenced a removed entry is **moved to the entry that keeps the track** where the collection holds it
    elsewhere, and dropped where nothing does — a playlist is a list of what the user wants to play, and the track is
    either in the collection or it is not. The entries it does not remove are left byte for byte, exactly as
    `write` leaves them, and the count on the COLLECTION element follows.
    """
    found = plan(config)
    found_removals = _removals(found)
    if not apply or not found_removals:
        return found_removals, None

    if nml.running():
        raise TraktorRunning(
            "Traktor is running, and it rewrites the collection as it exits — over anything written while it "
            "was up: close it, then run this again"
        )
    where = found.where
    text = where.read_text(encoding="utf-8")
    spans = nml.entry_spans(text, found.entries)

    cuts: list[tuple[int, int]] = []
    for removal in found_removals:
        span = spans.get(id(removal.entry))
        if span is None:
            raise nml.Changed(f"{where} is not the collection that was read: {removal.was.name} is not in it")
        cuts.append(span)
    for start, end in sorted(cuts, reverse=True):
        text = text[:start] + text[end:]

    for removal in found_removals:
        was = nml.key_of(removal.was, found.volume)
        if removal.held_by is not None:
            text = text.replace(f'KEY="{was}"', f'KEY="{nml.key_of(removal.held_by, found.volume)}"')
        else:
            text = _drop_playlist_entries(text, was)

    counted = f'<COLLECTION ENTRIES="{found.total}">'
    if counted not in text:
        raise nml.Changed(f"{where} says something other than {counted}")
    text = text.replace(counted, f'<COLLECTION ENTRIES="{found.total - len(found_removals)}">', 1)

    written = nml.backup(where) if backup else None
    nml.replace(where, text)
    return found_removals, written
