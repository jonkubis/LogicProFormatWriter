#!/usr/bin/env python3.12
"""Build the projects in `validate_in_logic/`, which are opened in Logic to check our work by eye.

    python3.12 tools/build_validation.py            # list them
    python3.12 tools/build_validation.py 5 [--force]

1-3 are written with the public playlist writer. 4 and 5 are PROBES: each region carries one known
value in a field whose meaning was uncertain, so Logic's inspector tells what the field is; 9 is the
same for MIDI regions. 6-8 are for one command and a save IN Logic; the ProjectData from before that is
kept in `validate_in_logic/before/` for diffing (PROJECTDATA_FORMAT.md §42.5, §42.7, §42.8). 10-12 check
what we write and assume about MIDI playlists, plain folders and folder lengths (all confirmed 2026-12-23).
An existing bundle is only replaced with --force.
"""
import plistlib
import shutil
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from logicx.playlist_writer import PlaylistWriter, clear_track, write_take_folder, write_track_alternatives  # noqa: E402
from logicx.projectdata import ProjectData, synthesize_av_region_bundle  # noqa: E402
from logicx.sequences import ARRANGE, Fades, SequenceGraph, structure_errors  # noqa: E402

SRC, OUT = ROOT / "fixtures/TAKES3.logicx", ROOT / "validate_in_logic"
BAR, SPB = 3840, 88200                       # ticks and samples per bar: 4/4, 120 BPM, 44.1 kHz


def clip(n, bar, trim_bars, bars, **k):
    return {"file": f"take{n}.wav", "position_tick": int((bar - 1) * BAR), "trim_in_samples": int(trim_bars * SPB),
            "length_samples": int(bars * SPB), **k}


def comp(name, main, *clips):
    return {"name": name, "kind": "comp", "main": main, "clips": list(clips)}


FOLDER = [{"name": f"take{n}", "main": False, "clips": [clip(n, 1, 0, 4)]} for n in (1, 2, 3)] + [
    comp("PT comp", True, clip(3, 1, 0, 1), clip(1, 2, 1, 2), clip(2, 4, 3, 1)),
    comp("PT comp 2", False, clip(2, 1, 0, 4))]
ALTERNATIVES = [
    {"name": "A", "main": False, "clips": [clip(1, 1, 0, 4, name="alt A")]},
    {"name": "LEAD", "main": True, "clips": [clip(2, 1, 0, 1, name="alt B part 1"), clip(3, 3, 2, 2, name="alt B part 2")]},
    {"name": "C", "main": False, "clips": [clip(3, 2, 0, 2, name="alt C")]}]


def probe(pd, regions):
    """`regions`: (track, clip, {"flags", "fades", "bytes": {placement offset: value}, "grua": {payload offset: value}})."""
    w, events = PlaylistWriter(pd), []
    for track, c, spec in regions:
        channel = struct.unpack_from("<I", w.arrange_row(track).raw, 0x2C)[0]
        f, k = w.region(c, fresh=True)
        ev = bytearray(w.placement(track, c["position_tick"], channel, region=(f, k), flags=spec.get("flags", 0),
                                   fades=spec.get("fades")))
        for off, val in spec.get("bytes", {}).items():
            ev[off:off + len(val)] = val
        rec = w._grua(f, k)
        raw = bytearray(rec.raw)
        for off, val in spec.get("grua", {}).items():
            raw[0x24 + off] = val
        rec.raw = bytes(raw)
        events.append(bytes(ev))
    w.set_placements(ARRANGE, w.placements(ARRANGE) + events)


def fade_probe(pd):
    both = dict(in_ms=500, out_ms=1000)
    plain = [{"fades": Fades(in_ms=500)}, {"fades": Fades(out_ms=1000)}, {"fades": Fades(**both, in_curve=50, out_curve=-50)},
             {"fades": Fades(out_ms=3000)}, {"flags": 0x10}, {"fades": Fades(**both), "bytes": {0x42: b"\x80"}},
             {"fades": Fades(**both), "bytes": {0x42: b"\x20"}}]
    out = [(1, clip(1, 1 + 2 * i, 0, 1, name=str(i + 1)), s) for i, s in enumerate(plain)]
    for i, bits in enumerate((b"\0", b"\x80", b"\x20", b"\xa0")):
        x = Fades(out_ms=500, out_type=5)
        out += [(2, clip(1, 1 + 4 * i, 1, 1, name=str(8 + i)), {"fades": x, "bytes": {0x42: bits}}),
                (2, clip(2, 2 + 4 * i, 1, 1, name=f"{8 + i}b"), {}),
                (3, clip(1, 1 + 4 * i, 1, 1, name=str(12 + i)), {"fades": x._replace(centre=249), "bytes": {0x42: bits}}),
                (3, clip(2, 1.75 + 4 * i, 1, 1.25, name=f"{12 + i}b"), {})]
    probe(pd, out)


REGION_PROBE = {
    1: [{}, {"flags": 0x01}, {"flags": 0x2000}, {"flags": 0x80000}, {"flags": 0x200000}, {"flags": 0x10000000},
        {"flags": 0x20000000}, {"flags": 0x1200, "bytes": {0x1C: struct.pack("<I", 4 * BAR)}}],     # 0-7
    2: [{"bytes": {0x34: b"\xf4"}}, {"bytes": {0x35: b"\x02"}}, {"bytes": {0x32: b"\xec"}}, {"bytes": {0x30: b"\x1e"}},
        {"bytes": {0x30: b"\x80", 0x38: b"\x01"}}, {"bytes": {0x38: b"\x10"}}, {"grua": {0x26: 1}}],  # 8-14
    3: [{"fades": Fades(in_ms=500, out_ms=500, out_type=t)} for t in (1, 2, 3, 4, 6, 7)],             # 15-20
}


def region_probe(pd):
    n, out = 0, []
    for track, specs in REGION_PROBE.items():
        for i, s in enumerate(specs):
            out.append((track, clip(track, 1 + 2 * i, 0, 1, name=str(n)), s))
            n += 1
    probe(pd, out)


def three_takes(pd):
    probe(pd, [(n, clip(n, 1, 0, 4, name=f"take{n}"), {}) for n in (1, 2, 3)])


def notes(pitch, beats, velocity=80):
    return [(b * 960, pitch, velocity, 480) for b in range(beats)]


MIDI_TAKES = [(n, notes(p, 16), 0, name) for n, p, name in ((1, 60, "midi C"), (2, 64, "midi E"), (3, 67, "midi G"))]
MIDI_PROBE = [{}, {0x0C: 0x01}, {0x35: 2}, {0x34: 20}, {0x33: 0x06}, {0x33: 0x0B}, {0x0D: 0x12, 0x1C: struct.pack("<I", 4 * BAR)}]


def build_midi(name, regions, patches=None, force=False):
    d = OUT / f"{name}.logicx"
    if d.exists():
        if not force:
            raise SystemExit(f"{d.name} exists; pass --force to replace it")
        shutil.rmtree(d)
    synthesize_av_region_bundle(None, d, instruments=max(r[0] for r in regions), midi_regions=regions, seed=1, verbose=False)
    f = d / "Alternatives/000/ProjectData"
    pd = ProjectData.parse(f.read_bytes())
    if callable(patches):
        patches(pd)
        f.write_bytes(pd.serialize())
    elif patches:
        g = SequenceGraph(pd)
        w = PlaylistWriter(pd)
        at = {p.tick: p for p in g.arrange.placements if g.kind(p) == "region"}
        q = w._event_record(ARRANGE)
        raw = bytearray(q.raw)
        for i, spec in enumerate(patches):
            for off, val in spec.items():
                o = 0x24 + at[2 * i * BAR].offset + off
                if isinstance(val, bytes):
                    raw[o:o + len(val)] = val
                else:
                    raw[o] |= val
        q.raw = bytes(raw)
        f.write_bytes(pd.serialize())
    print("built", d.relative_to(ROOT))


def midi_clip(name, pitch, bar, bars, **k):
    return {"name": name, "position_tick": (bar - 1) * BAR, "length_ticks": bars * BAR, "notes": notes(pitch, 4 * bars), **k}


def midi_check(pd):
    """Track 1: take folder at bar 3. Track 3: alternatives. Track 4: plain regions. Track 5: note-flag probe."""
    write_take_folder(pd, 1, [{"name": n, "main": n == "take G", "clips": [midi_clip(n, p, 3, 8)]}
                              for n, p in (("take C", 60), ("take E", 64), ("take G", 67))])
    write_track_alternatives(pd, 3, [{"name": n, "main": n == "SECOND", "clips": [midi_clip(n.lower(), p, 3, 2)]}
                                     for n, p in (("FIRST", 60), ("SECOND", 64))])
    g = SequenceGraph(pd)
    child = next(p.child for p in g.arrange.placements if g.kind(p) == "region" and g.seqs[p.child].name == "note flags")
    q = next(r for r in pd.records if r.tag == b"qSvE" and struct.unpack_from("<I", r.raw, 8)[0] == child << 18
             and struct.unpack_from("<H", r.raw, 6)[0] == 0x17)
    raw = bytearray(q.raw)
    for n, (off, val) in enumerate(((0x01, 0x00), (0x01, 0x20), (0x01, 0x40), (0x0F, 0x11), (0x0F, 0x04), (0x0F, 0x00))):
        raw[0x24 + 32 * n + off] = val
    q.raw = bytes(raw)


MIDI_CHECK = [(3, notes(72, 4), b * BAR, f"bar {b + 1}") for b in (0, 2, 7)] + [
    (4, [(960 * i, 60 + i, 100, 480) for i in range(8)], 0, "note flags")]


def moved_folder(pd):
    """Logic's own plain folder (fixtures/logic_saves/FOLDER) moved to bar 3 by us."""
    pd = ProjectData.parse((ROOT / "fixtures/logic_saves/FOLDER.ProjectData").read_bytes())
    w = PlaylistWriter(pd)
    events = [bytearray(e) for e in w.placements(ARRANGE)]
    for e in events:
        if e[0] == 0x20:
            struct.pack_into("<I", e, 4, 34560 + 2 * BAR)
            w._meta(struct.unpack_from("<I", e, 0x20)[0] // 4, 0xE0, struct.pack("<I", 2 * BAR))
    w.set_placements(ARRANGE, [bytes(e) for e in events])
    return pd


def folder_lengths(pd):
    """Track 1: a 12-bar take folder at bar 3. Track 2: 4-bar takes in a folder cropped to 2 bars."""
    write_take_folder(pd, 1, [{"name": f"take{n}", "main": n == 1, "clips": [clip(n, 3 + 4 * i, 0, 4) for i in range(3)]} for n in (1, 2)])
    child = write_take_folder(pd, 2, [{"name": f"short{n}", "main": n == 3, "clips": [clip(n, 1, 0, 4, name=f"short{n}")]} for n in (2, 3)])
    PlaylistWriter(pd)._meta(child, 0x3C, struct.pack("<I", 2 * BAR))


def both(pd):
    write_take_folder(pd, 1, FOLDER)
    write_track_alternatives(pd, 3, ALTERNATIVES)


BUNDLES = {
    "1": ("1 TAKE FOLDER", lambda pd: write_take_folder(pd, 1, FOLDER)),
    "2": ("2 TRACK ALTERNATIVES", lambda pd: write_track_alternatives(pd, 1, ALTERNATIVES)),
    "3": ("3 BOTH", both),
    "4": ("4 FADE PROBE", fade_probe),
    "5": ("5 REGION PROBE", region_probe),
    "6": ("6 MIDI - PACK TAKE FOLDER", MIDI_TAKES),
    "7": ("7 AUDIO - PACK FOLDER", three_takes),
    "8": ("8 UNPACK TO TRACK ALTERNATIVES", lambda pd: write_take_folder(pd, 1, FOLDER)),
    "9": ("9 MIDI PROBE", [(1, notes(60, 4), 2 * i * BAR, str(i)) for i in range(len(MIDI_PROBE))]),
    "10": ("10 MIDI CHECK", MIDI_CHECK),
    "11": ("11 MOVED FOLDER", moved_folder),
    "12": ("12 FOLDER LENGTHS", folder_lengths),
}


def build(name, fill, force=False):
    d = OUT / f"{name}.logicx"
    if d.exists() and not force:
        raise SystemExit(f"{d.name} exists; pass --force to replace it")
    pd = ProjectData.parse((SRC / "Alternatives/000/ProjectData").read_bytes())
    for t in (1, 2, 3):
        clear_track(pd, t)
    out = fill(pd)
    data = (out if isinstance(out, ProjectData) else pd).serialize()
    assert ProjectData.parse(data).serialize() == data
    assert not structure_errors(ProjectData.parse(data)), structure_errors(ProjectData.parse(data))
    if d.exists():
        shutil.rmtree(d)
    (d / "Alternatives").mkdir(parents=True)
    shutil.copytree(SRC / "Media", d / "Media")
    shutil.copytree(SRC / "Resources", d / "Resources")
    shutil.copytree(SRC / "Alternatives/000", d / "Alternatives/000",
                    ignore=shutil.ignore_patterns("Autosave", "Project File Backups", "WindowImage.jpg", "Undo Data*"))
    (d / "Alternatives/000/ProjectData").write_bytes(data)
    p = d / "Resources/ProjectInformation.plist"
    info = plistlib.loads(p.read_bytes())
    info.update(VariantNames={"0": name}, VariantNamesV2={"0": "{PROJECT_NAME}"}, ActiveVariant=0)
    p.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
    print("built", d.relative_to(ROOT))


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--force"]
    if not args:
        print(__doc__, *(f"  {k}  {n}" for k, (n, _f) in BUNDLES.items()), sep="\n")
    for a in args:
        name, what = BUNDLES[a]
        if callable(what):
            build(name, what, force="--force" in sys.argv)
        else:
            build_midi(name, what, {"9": MIDI_PROBE, "10": midi_check}.get(a), force="--force" in sys.argv)
        if a in ("6", "7", "8"):
            (OUT / "before").mkdir(exist_ok=True)
            shutil.copy(OUT / f"{name}.logicx/Alternatives/000/ProjectData", OUT / f"before/{name}.ProjectData")
