#!/usr/bin/env python3.12
"""Tests for logicx.sequences and logicx.playlist_writer (PROJECTDATA_FORMAT.md §41–§42).

The writer is judged against Logic itself: starting from Logic's own BEFORE save
(`fixtures/TAKES3.logicx` alternative 000) it must produce Logic's AFTER save (001, 004),
record for record, apart from ids, timestamps and view state.

Run: python3.12 test_playlists.py
"""
import struct
from collections import Counter
from pathlib import Path

from logicx.playlist_writer import PlaylistWriter, clear_track, write_take_folder, write_track_alternatives
from logicx.inspect import midi_notes
from logicx.projectdata import ProjectData, _baked_infra, iter_events, synthesize_midi_regions
from logicx.sequences import ARRANGE, fade_type_name, Fades, is_placement, pack_fades, pack_settings, parse_placement, sequence_records, SequenceGraph, Settings, structure_errors
from logicx.session import audio_regions, session_model
from logicx.takes import alternative_playlists, playlists, take_folders, track_alternatives

ROOT = Path(__file__).resolve().parent
PASS = 0
BAR, SPB = 3840, 88200          # ticks and samples per bar (4/4, 120 BPM, 44.1 kHz)


def ok(c, m):
    global PASS
    assert c, "FAIL " + m
    PASS += 1


def alt(n):
    return ProjectData.parse((ROOT / "fixtures/TAKES3.logicx/Alternatives" / f"{n:03d}" / "ProjectData").read_bytes())


def reparse(pd):
    raw = pd.serialize()
    out = ProjectData.parse(raw)
    assert out.serialize() == raw
    return out


def u16(b, o): return struct.unpack_from("<H", b, o)[0]
def u32(b, o): return struct.unpack_from("<I", b, o)[0]


def raises(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


# --- placements: sub-tick fractions, positions before bar 1, tracks past 255 -----------------
P = PlaylistWriter.placement
for tick in (0, 3840, 0.5, 1234.25, 7680 + 40157 / 65536, -84, -83.5):
    ev = P(3, tick, 0x58, region=(2, 5))
    q = parse_placement(ev)
    ok(is_placement(ev) and q.tick == tick and (q.file_index, q.region_k, q.track) == (2, 5, 3),
       f"placement round-trips tick {tick} ({q})")
ok(isinstance(parse_placement(P(1, 3840, 0, region=(0, 0))).tick, int), "an on-grid tick stays an int")
ok(parse_placement(P(700, 0, 0, child=9)).track == 700 and parse_placement(P(700, 0, 0, child=9)).child == 9,
   "track is a u16; child link decoded")
ok(P(1, 1 - 1e-9, 0, region=(0, 0)) == P(1, 1, 0, region=(0, 0)), "a fraction rounding up carries into the tick")

# an off-grid region in a real file must not vanish from the model
pd = alt(0)
w = PlaylistWriter(pd)
evs = w.placements(ARRANGE)
w.set_placements(ARRANGE, [P(1, 100.5, 0x58, region=(0, 0))] + evs[:2])
got = audio_regions(reparse(pd))
ok(len(got) == 3 and any(r["position_tick"] == 100.5 for r in got), f"off-grid region is kept ({len(got)})")

# --- take folder: reproduce Logic's own saves -----------------------------------------------------
VOLATILE = {b"gnoS", b"ivnE"}           # object registry (rebuilt on load); selected-channel flag


def keyed(pd):
    seen, out = Counter(), {}
    for r in pd.records:
        k = (r.tag, u32(r.raw, 0x08), u16(r.raw, 0x06), u32(r.raw, 0x12) if r.tag == b"karT" else
             u32(r.raw, 0x0c) if r.tag == b"gRuA" else 0)
        out[k + (seen[k],)] = r.raw
        seen[k] += 1
    return out


def masked(k, raw):
    """`raw` with ids, timestamps and view state blanked."""
    b, tag, child = bytearray(raw), k[0], k[1] >> 18 > ARRANGE

    def blank(a, z):
        b[a:z] = b"\0" * (z - a)
    if tag == b"gRuA":
        ne = 0x70 + u16(raw, 0x6e) + (u16(raw, 0x6e) & 1)
        blank(0x26, 0x28); b[0x29] &= 0x7F                      # edit-history flags
        blank(0x4a, 0x56); blank(ne + 0x4c, ne + 0x66)          # timestamp, edit history, UUID
    elif tag == b"karT" and len(b) > 0x50:                     # not the 36-byte end-of-list stub
        blank(0x3c, 0x4c)                                       # UUID
        b[0x4f] &= 0x04 if child else 0
        if not child:
            blank(0x26, 0x27); blank(0x4c, 0x4d)
    elif tag == b"qeSM":
        blank(0x2c, 0x30); blank(0x34 + 0x12, 0x34 + 0x1a) if child else None
    elif tag == b"qSvE":
        blank(0x0c, 0x10)                                       # object serial
        for o in range(0x24, len(b) - 0x4f, 0x50):
            if is_placement(raw, o):
                b[o + 0x0d:o + 0x10] = b"\0" * 3                # selected / expanded
                blank(o + 0x1c, o + 0x20)
            else:
                b[o + 0x0f] = 0
    return bytes(b)


def same_as_logic(mine, logic, label):
    a, b = keyed(mine), keyed(logic)
    ok([r.tag for r in mine.records] == [r.tag for r in logic.records], f"{label}: same records in the same order")
    ok(set(a) == set(b), f"{label}: same record identities")
    skip = lambda k: k[0] in VOLATILE or (k[0] == b"qeSM" and k[1] >> 18 <= ARRANGE)      # project name
    bad = [k for k in b if not skip(k) and masked(k, a[k]) != masked(k, b[k])]
    ok(not bad, f"{label}: every record matches Logic's ({bad[:3]})")


TAKES = [{"name": f"take{i}", "main": i == 3, "clips": [{"file": f"take{i}.wav", "position_tick": 0}]} for i in (1, 2, 3)]


def emptied():
    pd = alt(0)
    for t in (1, 2, 3):
        clear_track(pd, t)
    return pd


pd = emptied()
ok(audio_regions(pd) == [], "clear_track empties the arrange tracks")
write_take_folder(pd, 1, TAKES, name="Audio 1")
same_as_logic(reparse(pd), alt(1), "3 takes vs Logic's Pack Take Folder")

pd, logic = emptied(), alt(4)
want = playlists(take_folders(logic)[0])
write_take_folder(pd, 1, [p for p in want if p["kind"] == "take"] + [p for p in want if p["kind"] == "comp"], name="Audio 1")
pd = reparse(pd)
same_as_logic(pd, logic, "3 takes + Comp A + Comp B vs Logic's Quick Swipe")
ok(playlists(take_folders(pd)[0]) == want, "playlists read back equal Logic's")

# a folder that does not start at bar 1, with an off-grid comp cut
pd = emptied()
late = [{**p, "clips": [{**c, "position_tick": 2 * BAR + 0.25} for c in p["clips"]], "main": False} for p in TAKES]
comp = {"name": "Best", "kind": "comp", "main": True, "clips": [
    {"file": "take2.wav", "position_tick": 2 * BAR + 0.25, "trim_in_samples": 0, "length_samples": 30001},
    {"file": "take1.wav", "position_tick": 2 * BAR + 0.25 + 30001 * 1920 / 44100, "trim_in_samples": 30001,
     "length_samples": 4 * SPB - 30001}]}
write_take_folder(pd, 2, late + [comp])
f = take_folders(reparse(pd))[0]
ok((f["track"], f["position_tick"], f["active"]["letter"]) == (2, 2 * BAR + 0.25, "A"), "off-grid folder on track 2, comp active")
ok([s["source_lane"] for s in f["comps"][0]["sections"]] == [2, 1], "comp sections point at their source takes")
m = session_model(reparse(pd))
ok([(r["file"], r["trim_in_samples"], r["length_samples"]) for r in m["audio_regions"]] ==
   [("take2.wav", 0, 30001), ("take1.wav", 30001, 4 * SPB - 30001)], "session_model plays the comp only")

ok(raises(lambda: write_take_folder(emptied(), 1, TAKES[:2])), "no main playlist is refused")
ok(raises(lambda: write_take_folder(emptied(), 1, late + [{**comp, "clips": [{**comp["clips"][0], "trim_in_samples": 10 ** 9}]}])),
   "a comp clip that is not a cut of any take is refused")
ok(raises(lambda: write_take_folder(emptied(), 1, [{"name": "x", "main": True, "clips": [{"file": "nope.wav", "position_tick": 0}]}])),
   "a file missing from the audio bin is refused")

# --- track alternatives -----------------------------------------------------------------------------
ALTS = [
    {"name": "A", "main": False, "clips": [{"file": "take1.wav", "position_tick": 0, "trim_in_samples": 0, "length_samples": 4 * SPB}]},
    {"name": "LEAD", "main": True, "clips": [
        {"file": "take2.wav", "position_tick": 0, "trim_in_samples": 0, "length_samples": SPB},
        {"file": "take3.wav", "position_tick": BAR + 0.5, "trim_in_samples": SPB, "length_samples": SPB}]},
    {"name": "02", "main": False, "clips": []},
]
pd = emptied()
write_track_alternatives(pd, 1, ALTS)
pd = reparse(pd)
ta = track_alternatives(pd)
ok(len(ta) == 1 and ta[0]["track"] == 1, "one track carries alternatives")
ok([(a["number"], a["name"], a["active"]) for a in ta[0]["alternatives"]] == [(1, "A", False), (2, "LEAD", True), (3, "02", False)],
   "numbers, names and the active alternative")


def shape(pls):
    return [(p["name"], p["main"], [(c["file"], c["position_tick"], c["trim_in_samples"], c["length_samples"]) for c in p["clips"]]) for p in pls]


ok(shape(alternative_playlists(ta[0])) == shape(ALTS), "alternative playlists round-trip, order and empty one included")
m = session_model(pd)
ok([r["file"] for r in m["audio_regions"]] == ["take2.wav", "take3.wav"],
   "inactive alternatives do not play (their regions used to be counted)")
ok(len(m["track_alternatives"][0]["playlists"]) == 3, "session_model exposes every alternative")
write_track_alternatives(pd, 3, ALTS[:2])
ta = track_alternatives(reparse(pd))
ok([(t["track"], len(t["alternatives"])) for t in ta] == [(1, 3), (3, 2)], "a second track reuses the container")
ok(raises(lambda: write_track_alternatives(pd, 1, ALTS)), "a track that already has alternatives is refused")
g = SequenceGraph(pd)
ok(g.alternatives_container().index not in g.children, "nothing references the alternatives container")

# --- fades ---------------------------------------------------------------------------------------------
# Bytes +0x40..0x4f of regions in `validate_in_logic/4 FADE PROBE`, and what Logic's Region inspector
# showed for them when the project was opened (2026-12-23). The expected side is Logic's, not ours.
READ_BACK = [
    ("00000000 00000089 00000000 f4010000", dict(in_ms=500)),
    ("00000000 00000089 e8030000 00000000", dict(out_ms=1000)),
    ("00000000 00000089 e80300ce f4010032", dict(in_ms=500, in_curve=50, out_ms=1000, out_curve=-50)),
    ("00000000 00000089 b80b0000 00000000", dict(out_ms=3000)),                 # on a 2-second region
    ("00000005 00000089 f4010000 00000000", dict(out_ms=500, out_type=5)),       # type EqP
    ("00000005 f9000089 f4010000 00000000", dict(out_ms=500, out_type=5, centre=249)),
]
for raw, shown in READ_BACK:
    ev = bytearray(P(1, 0, 0, region=(0, 0)))
    ev[0x40:0x50] = bytes.fromhex(raw)
    want = Fades(**shown)
    ok(is_placement(ev) and parse_placement(ev).fades == want, f"fades read as Logic shows them: {shown}")
    back = bytearray(P(1, 0, 0, region=(0, 0)))
    pack_fades(back, want)
    ok(back == ev, f"fades written as in the probe: {shown}")
ok(raises(lambda: pack_fades(bytearray(80), Fades(out_curve=100))), "a curve beyond 99 is refused")

HALF = SPB // 4                                             # 500 ms
FADED = [{"name": "A", "main": True, "clips": [
    {"file": "take1.wav", "position_tick": 0, "trim_in_samples": SPB, "length_samples": SPB, "name": "x",
     "fade_in": HALF, "in_curve": 50, "fade_out": HALF, "out_curve": -99, "fade_out_type": "eqp"},
    {"file": "take2.wav", "position_tick": BAR * 3 // 4, "trim_in_samples": SPB, "length_samples": SPB, "name": "y",
     "fade_in": 0, "in_curve": 0, "fade_out": 3 * SPB, "out_curve": 0, "fade_out_type": "out"}]},
    {"name": "B", "main": False, "clips": []}]
pd = emptied()
write_track_alternatives(pd, 1, FADED)
pd = reparse(pd)
got = alternative_playlists(track_alternatives(pd)[0])[0]["clips"]
ok([{k: g[k] for k in c} for g, c in zip(got, FADED[0]["clips"], strict=True)] == FADED[0]["clips"], "clip fades round-trip")
a, b = [p.fades for p in SequenceGraph(pd).arrange.placements if p.track == 1]
ok((a.centre, a.follows, b.follows) == (249, False, True), "overlapping crossfade: centre, and the next region is marked")
m = session_model(pd)["audio_regions"]
ok([(r["fade_in"], r["fade_out"], r["fade_out_type"]) for r in m] == [(HALF, HALF, "eqp"), (0, 3 * SPB, "out")],
   "session_model reports fades in samples")
ok(not parse_placement(P(1, 0, 0, region=(0, 0), flags=0x10)).settings.muted, "flag 0x10 on an arrange region is not mute")
comp = [p for p in playlists(take_folders(alt(4))[0]) if p["kind"] == "comp" and len(p["clips"]) > 1][0]
ok([c["fade_out_type"] for c in comp["clips"]] == ["eqp"] * (len(comp["clips"]) - 1) + ["out"],
   "Logic's Quick Swipe sections are joined by equal-power crossfades")

# --- region settings: `validate_in_logic/5 REGION PROBE` as Logic's inspector showed it (2026-12-23) ----------
SHOWN = [
    ({}, dict()),
    ({0x0c: "01000000"}, dict(muted=True)),
    ({0x0c: "00120000", 0x1c: "003c0000"}, dict(looped=True, loop_ticks=4 * BAR)),       # 4 bars, the first included
    ({0x34: "f4"}, dict(gain_db=-12.0)),
    ({0x30: "1e"}, dict(gain_db=-0.2)),
    ({0x35: "02"}, dict(transpose=2)),
    ({0x32: "ec"}, dict(fine_tune=-20)),
    ({0x0c: "00002000"}, dict()), ({0x0c: "00000800"}, dict()), ({0x0c: "00000020"}, dict()),    # no visible effect
]
for raw, shown in SHOWN:
    ev = bytearray(P(1, 0, 0, region=(0, 0)))
    for off, h in raw.items():
        ev[off:off + len(h) // 2] = bytes.fromhex(h)
    ok(is_placement(ev) and parse_placement(ev).settings == Settings(**shown), f"settings read as Logic shows them: {raw} {shown}")
    if shown:
        back = bytearray(P(1, 0, 0, region=(0, 0)))
        pack_settings(back, Settings(**shown))
        ok(back == ev, f"settings written as in the probe: {shown}")
ok([fade_type_name(n) for n in range(8)] == ["out"] * 4 + ["x", "eqp", "xs", "out"], "fade types as Logic names them")
for tenths in range(-300, 301):
    ev = bytearray(P(1, 0, 0, region=(0, 0)))
    pack_settings(ev, Settings(gain_db=tenths / 10))
    whole, frac = (ev[0x34] ^ 128) - 128, ((ev[0x30] & 31) ^ 16) - 16
    if parse_placement(ev).settings.gain_db != tenths / 10 or whole * frac < 0 or abs(frac) > 9:
        ok(False, f"gain {tenths / 10}")
ok(True, "every gain from -30.0 to 30.0 dB round-trips, both parts with the same sign")
ok(raises(lambda: pack_settings(bytearray(80), Settings(gain_db=30.1))), "gain beyond Logic's range is refused")
SET = {"muted": True, "gain_db": -3.7, "transpose": -5, "fine_tune": 34, "looped": True, "loop_ticks": 2 * BAR}
pd = emptied()
write_track_alternatives(pd, 1, [{"name": n, "main": n == "A", "clips": [{"file": "take1.wav", "position_tick": 0,
                                                                         "trim_in_samples": 0, "length_samples": SPB, **SET}]} for n in "AB"])
pd = reparse(pd)
for a in alternative_playlists(track_alternatives(pd)[0]):
    ok({k: a["clips"][0][k] for k in SET} == SET, f"clip settings round-trip in alternative {a['name']}")
r = session_model(pd)["audio_regions"][0]
ok({k: r[k] for k in SET} == SET, "session_model reports region settings")
ok(raises(lambda: write_take_folder(emptied(), 1, [{**p, "clips": [{**p["clips"][0], "muted": True}]} for p in TAKES])),
   "a muted clip is refused in a take folder, not silently dropped")

# --- Logic's own saves: MIDI take folder, plain folder, Unpack to Track Alternatives (fixtures/logic_saves) --------
def saved(name):
    return ProjectData.parse((ROOT / "fixtures/logic_saves" / f"{name}.ProjectData").read_bytes())


def anonymous(pls):                                         # child_seq is an id, it differs from project to project
    return [{**p, "clips": [{k: v for k, v in c.items() if k != "child_seq"} for c in p["clips"]]} for p in pls]


logic = session_model(saved("MIDITAKES"))
pls = logic["take_folders"][0]["playlists"]
ok([(p["name"], p["main"], len(p["clips"][0]["notes"]), p["clips"][0]["notes"][0][1]) for p in pls] ==
   [("Inst 1.3", True, 16, 67), ("Inst 1.2", False, 16, 64), ("Inst 1.1", False, 16, 60)], "Logic's MIDI takes: names, notes, active one")
ok([(r["track"], r["length_ticks"], len(r["notes"])) for r in logic["midi_regions"]] == [(1, 4 * BAR, 16)], "only the active MIDI take plays")
pd = saved("MIDITAKES_before")
for t in (1, 3, 4):
    clear_track(pd, t)
write_take_folder(pd, 1, pls, name="Inst 1")
pd = reparse(pd)
mine = session_model(pd)
ok(anonymous(mine["take_folders"][0]["playlists"]) == anonymous(pls), "written MIDI take folder reads back equal to Logic's")


def lanes(pd):
    """The folder's rows and lane placements, and each take's lane/parent links and events, ids aside."""
    g = SequenceGraph(pd)
    f = next(p for p in g.arrange.placements if g.kind(p) == "take_folder")
    out = [len(r.raw) for r in pd.records if r.tag == b"karT" and u32(r.raw, 0x08) >> 18 == f.child]
    for p in sorted(g.seqs[f.child].placements, key=lambda p: p.track):
        for r in pd.records:
            if u32(r.raw, 0x08) >> 18 == p.child and u16(r.raw, 0x06) == 0x17 and r.tag in (b"qeSM", b"qSvE"):
                n = 0x36 + u16(r.raw, 0x34) + (u16(r.raw, 0x34) & 1)
                parent = u32(r.raw, n + 0xD8) == f.child * 4 if r.tag == b"qeSM" else None
                out.append((p.track, p.tick, p.flags, parent, r.raw[n + 0xCC:n + 0xD8] if r.tag == b"qeSM" else r.raw[0x24:]))
    return out


ok(lanes(pd) == lanes(saved("MIDITAKES")), "MIDI lanes, links and note bytes match Logic's Pack Take Folder")
ok(raises(lambda: write_take_folder(saved("MIDITAKES_before"), 1, [pls[0], {**pls[1], "kind": "comp"}])), "a MIDI comp is refused")
ok(raises(lambda: write_take_folder(emptied(), 1, pls)), "MIDI clips on an audio track are refused")
pd = saved("MIDITAKES_before")
clear_track(pd, 1)
SETM = {"transpose": -12, "velocity_offset": 20, "dynamics_percent": 150, "muted": True}
MC = {"name": "verse", "position_tick": BAR + 0.5, "length_ticks": 2 * BAR, "notes": [(0.25, 60, 90, 479.5), (2 * BAR - 1, 62, 1, 1)], **SETM}
write_track_alternatives(pd, 1, [{"name": "A", "main": True, "clips": [MC]}, {"name": "B", "main": False, "clips": [{**MC, "name": "b"}]}])
got = session_model(reparse(pd))["track_alternatives"][0]["playlists"]
ok([{k: p["clips"][0][k] for k in MC} for p in got] == [MC, {**MC, "name": "b"}], "MIDI clips round-trip as track alternatives")

m = session_model(saved("FOLDER"))
ok([(r["track"], r["name"], r["position_tick"]) for r in m["audio_regions"]] == [(1, "take1", 0), (2, "take2", 0), (4, "take3", 0)],
   "regions in a plain folder come out on their own tracks (the folder's new track is 3)")
pd = saved("FOLDER")
w = PlaylistWriter(pd)
ev = bytearray(next(e for e in w.placements(ARRANGE) if e[0] == 0x20))
struct.pack_into("<I", ev, 0x04, 34560 + 2 * BAR)
ev[0x0c] |= 1
w.set_placements(ARRANGE, [bytes(ev)])
m = session_model(pd)
ok([(r["position_tick"], r["muted"]) for r in m["audio_regions"]] == [(2 * BAR, True)] * 3, "a moved, muted folder moves and mutes its regions")

want = alternative_playlists(track_alternatives(saved("UNPACK"))[0])
ok([(p["name"], p["main"], [c["file"] for c in p["clips"]]) for p in want] ==
   [("A", False, ["take2.wav"]), ("B", False, ["take3.wav"]), ("C", False, ["take2.wav"]), ("D", False, ["take1.wav"]),
    ("E", True, ["take3.wav", "take1.wav", "take2.wav"])], "Logic's Unpack to Track Alternatives: comp active, last")
pd = emptied()
write_track_alternatives(pd, 1, want)
pd = reparse(pd)
ok(alternative_playlists(track_alternatives(pd)[0]) == want, "written alternatives read back equal to Logic's")


def alt_rows(pd):
    g = SequenceGraph(pd)
    box = g.alternatives_container()
    return [(r.number, r.kind, r.channel, r.alternative, r.name_link, r.inactive) for r in box.rows + g.arrange.rows], [
        (p.track, p.tick, p.flags & 0x7FFFFFFF, p.file_index, p.fades, p.settings) for s in (box, g.arrange) for p in s.placements]


ok(alt_rows(pd) == alt_rows(saved("UNPACK")), "alternative rows, links and placements match Logic's Unpack")

# --- a take folder is as long as its contents, wherever it starts --------------------------------------------------
pd = emptied()
long = [{"name": "t", "main": True, "clips": [{"file": "take1.wav", "position_tick": (2 + 4 * i) * BAR, "trim_in_samples": 0,
                                               "length_samples": 4 * SPB} for i in range(3)]}]
write_take_folder(pd, 1, long)
f = take_folders(reparse(pd))[0]
ok((f["position_tick"], f["length_ticks"]) == (2 * BAR, 12 * BAR), "a 12-bar folder at bar 3 is stored as 12 bars")
ok(take_folders(alt(7))[0]["length_ticks"] == 4 * BAR, "Logic's own 4-bar folder")

# --- cropping a folder cuts what it plays, not its takes (seen in Logic: 12 FOLDER LENGTHS) ------------------------
pd = emptied()
pd.set_tempo_map([(0, 120.0), (3 * BAR, 60.0)])
child = write_take_folder(pd, 1, [{"name": n, "main": n == "b", "clips": [
    {"file": f, "position_tick": BAR, "trim_in_samples": 0, "length_samples": 4 * SPB, "fade_out": 441},
    {"file": f, "position_tick": 20 * BAR, "trim_in_samples": 0, "length_samples": SPB}]} for n, f in (("a", "take1.wav"), ("b", "take2.wav"))])
PlaylistWriter(pd)._meta(child, 0x3C, struct.pack("<I", 2 * BAR + BAR // 2))          # 2.5 bars: half a bar at 60 bpm
pd = reparse(pd)
f = take_folders(pd)[0]
ok([[r["length_samples"] for r in t["regions"]] for t in f["takes"]] == [[4 * SPB, SPB]] * 2, "the takes keep their full length")
heard = [r for r in session_model(pd)["audio_regions"] if r["track"] == 1]
ok([(r["position_tick"], r["length_samples"], r["fade_out"]) for r in heard] == [(BAR, 3 * SPB, 0)],
   "the playing take stops where the folder does, through a tempo change")
ok([[c["length_samples"] for c in p["clips"]] for p in playlists(f)] == [[3 * SPB]] * 2, "so do its playlists")

# --- MIDI event lists: notes among controllers, extended and off-grid notes --------------------------------------
note = lambda tick, pitch, n=0: ProjectData._enc_note_event(tick, pitch, 100, 480.5, last=False) + (bytes(7) + b"\xa3" + bytes(8)) * n
cc = lambda tick, n=0: struct.pack("<BBHI", 0xB0, 0x40, 0, 38400 + tick) + bytes([0, 0, 0, 64, 1, 0, 0, 1]) + (bytes(7) + b"\xa7" + bytes(8)) * n
body = cc(0) + note(0, 60, 3) + cc(10, 2) + note(960.5, 62) + bytes([0x91]) + note(1000, 63)[1:] + ProjectData.NOTE_QSVE_TAIL
raw = bytearray(0x24)
struct.pack_into("<I", raw, 0x1c, len(body))
raw = bytes(raw) + body
ok([len(e) for e in iter_events(raw)] == [16, 80, 48, 32, 32], "events are split by their continuation words")
ok([n[:4] for n in ProjectData.decode_note_events(raw)] == [(0, 60, 100, 480.5), (960.5, 62, 100, 480.5), (1000, 63, 100, 480.5)],
   "every note is read: after a controller, extended, off the grid, on another channel")

# --- muted notes (seen in Logic: 10 MIDI CHECK, the note at beat 4) ------------------------------------------------
pd = saved("MIDITAKES_before")
clear_track(pd, 1)
MN = {"name": "m", "position_tick": 0, "length_ticks": BAR, "notes": [(0, 60, 90, 480), (960, 60, 90, 480)], "muted_notes": [(960, 60, 90, 480)]}
write_track_alternatives(pd, 1, [{"name": "A", "main": True, "clips": [MN]}, {"name": "B", "main": False, "clips": [MN]}])
m = session_model(reparse(pd))
ok([{k: p["clips"][0][k] for k in MN} for p in m["track_alternatives"][0]["playlists"]] == [MN, MN], "muted notes round-trip")
got = next(r for r in m["midi_regions"] if r["track"] == 1)
ok((got["notes"], got["muted_notes"]) == (MN["notes"], MN["muted_notes"]), "and are kept apart from what plays, even beside an equal note")
pd = saved("MIDITAKES")
child = take_folders(pd)[0]["child_seq"]
PlaylistWriter(pd)._meta(child, 0x3C, struct.pack("<I", BAR))
r = session_model(pd)["midi_regions"][0]
ok((r["length_ticks"], len(r["notes"])) == (BAR, 4), "a cropped folder cuts MIDI takes too")

# --- rows belong to the sequence they follow (a bundle that broke this did not open in Logic) ----------------------
pd = saved("MIDITAKES_before")                                       # has a class-5 sequence numbered like the container
clear_track(pd, 1)
write_track_alternatives(pd, 1, [{"name": n, "main": n == "A", "clips": [MN]} for n in "ABC"])
pd, owner, under = reparse(pd), None, {}
for r in pd.records:
    if r.tag == b"qeSM":
        owner = struct.unpack_from("<H", r.raw, 6)[0], struct.unpack_from("<I", r.raw, 8)[0] >> 18
    elif r.tag == b"karT" and struct.unpack_from("<I", r.raw, 0x12)[0] != 0x7FFFFFFF:
        under[owner] = under.get(owner, 0) + 1
box = next(i for i, s in SequenceGraph(pd).seqs.items() if s.name == "Track Alternatives")
ok((under.get((0x17, box)), under.get((5, box))) == (2, None), "an alternative's row goes into the container, not its namesake")
ok(structure_errors(pd) == [], "and every region is on a row that exists")
rows = [r for i, r in sequence_records(pd) if i == box and r.tag == b"karT"][:2]
at = 1 + next(i for i, r in enumerate(pd.records) if r.tag == b"qeSM" and r.raw[6:12] == b"\5\0" + struct.pack("<I", box << 18))
pd.records = [r for r in pd.records if not any(r is x for x in rows)]
pd.records[at:at] = rows
ok(structure_errors(pd) == [f"sequence {box} (Track Alternatives): 2 placements on rows it does not have"], "misplaced rows are caught")

# --- a MIDI region's bar number must not leak into its settings (it used to land in Dynamics) -----------------------
pd = saved("MIDITAKES_before")
clear_track(pd, 1)
synthesize_midi_regions(pd, [(1, [(0, 60, 80, 480)], b * BAR, f"bar {b + 1}") for b in (0, 2, 7, 20)],
                        prototype=_baked_infra()["midi_region_proto"], region_index_base=500 << 18)
got = [r for r in session_model(reparse(pd))["midi_regions"] if r["track"] == 1]
ok([r["position_tick"] for r in got] == [0, 2 * BAR, 7 * BAR, 20 * BAR]
   and all((r["dynamics_percent"], r["looped"], r["muted"], r["velocity_offset"]) == (100, False, False, 0) for r in got),
   "exported MIDI regions are at 100% dynamics wherever they start")
for code, shown in ((6, 100), (8, 112), (10, 150), (12, 200), (14, 400), (16, 400), (18, 400), (2, None)):
    ev = bytearray(P(1, 0, 0, child=9))
    ev[0x31] = code
    ok(parse_placement(ev).settings.dynamics_percent == shown, f"dynamics code {code} = {shown}% as Logic shows it")

print(f"OK — {PASS} assertions passed (logicx.sequences / logicx.playlist_writer)")
