#!/usr/bin/env python3
"""Tempo, meter and markers outside the plain case: events before bar 1, marker names with any text, and
MIDI region numbers that are already taken."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from logicx.projectdata import ProjectData, TimeMap, _baked_infra, _u32, rtf_escape, rtf_text, synthesize_midi_regions
from logicx.session import markers, session_model

PASS = 0
BAR = 3840


def ok(cond, msg):
    global PASS
    assert cond, msg
    PASS += 1


def project(name="fixtures/TAKES3.logicx/Alternatives/001/ProjectData"):
    return ProjectData.parse((ROOT / name).read_bytes())


def tempo_events(pd):
    return [(pos - 38400, (alt - 7_200_000) / 2000) for pos, _f, _bpm, alt in
            pd.decode_tempo_events(pd.records[pd._find_tempo_qsve()].raw)]


# --- events before bar 1 ----------------------------------------------------------------------------------------
pd = project()
T = [(-2 * BAR, 60.0), (-BAR, 120.0), (BAR // 2, 90.0)]
ok(pd.set_tempo_map(T) == 3 and pd.get_tempo_map() == T, "tempo events before bar 1 stay in order, nothing is added")
ok(tempo_events(pd) == [(-2 * BAR, -6.0), (-BAR, -2.0), (BAR // 2, 1.0)], "their clock counts back from bar 1")
pd.set_tempo_map([(-BAR, 60.0), (0, 120.0)])
ok(tempo_events(pd) == [(-BAR, -4.0), (0, 0.0)], "bar 1 keeps its clock position")
pd.set_tempo_map([(BAR, 100.0)])
ok(pd.get_tempo_map() == [(0, 100.0), (BAR, 100.0)], "a map that starts after bar 1 still gets a point there")
M = [(-BAR - 2880, 3, 4), (-BAR, 4, 4), (2 * BAR, 6, 8)]
pd.set_meter_map(M)
ok(pd.get_meter_map() == M, "meter changes before bar 1 stay in order")
tm = TimeMap(T, M)
ok(tm.bar_to_tick(3) == 2 * BAR and tm.tick_to_seconds(BAR // 2) == 1.0 and tm.tick_to_bar_beat(BAR) == (2, 1.0),
   "TimeMap counts from bar 1 with the tempo and meter in force there")

# --- marker names -----------------------------------------------------------------------------------------------
NAMES = ["Verse 1", "Café “Ω”", "日本 😀 end", "a\\b {c}", "Refrão – 2ª vez", "line one\nline two", "\u017dižek"]
pd = project("fixtures/F13_settled_or_not.logicx/Alternatives/000/ProjectData")
pd.set_markers([(i * BAR, n) for i, n in enumerate(NAMES)])
pd = ProjectData.parse(pd.serialize())
ok(markers(pd) == [(i * BAR, n) for i, n in enumerate(NAMES)], "any marker name survives, and none loses the others")
ok(rtf_escape("é ’ 日本 {x}\nΩ") == b"\\'e9 \\'92 \\uc0\\u26085 \\u26412  \\{x\\}\\\n\\uc0\\u937 ", "escaped as macOS does it")
ok(rtf_text(b"{\\rtf1{\\fonttbl\\f0 Arial;}{\\*\\gen x;}\\cf1 A\\u8217 ?B\\par\nC}\xd0junk") == "A’B\nC",
   "other writers' RTF: any colour, stand-in characters, trailing bytes")
if sys.platform == "darwin":
    text = "\n".join(NAMES)
    mac = subprocess.run(["textutil", "-stdin", "-inputencoding", "UTF-8", "-convert", "rtf", "-stdout"],
                         input=text.encode(), capture_output=True, check=True).stdout
    ok(rtf_escape(text) + b"}" == mac.rstrip(b"\n").split(b"\\cf0 ", 1)[1], "escaping equals textutil's")

# --- region numbers ---------------------------------------------------------------------------------------------
pd = project("fixtures/logic_saves/MIDITAKES_before.ProjectData")
proto = _baked_infra()["midi_region_proto"]
spec = lambda i: (1, [(0, 40 + i, 80, 240)], (8 + i) * BAR, f"r{i}")
first = synthesize_midi_regions(pd, [spec(0), spec(1)], prototype=proto)
second = synthesize_midi_regions(pd, [spec(2), spec(3), spec(4)], prototype=proto)
ok(len({*first, *second}) == 5, "numbers already in use are skipped")
got = {r["name"]: r["notes"][0][1] for r in session_model(ProjectData.parse(pd.serialize()))["midi_regions"] if r["name"][0] == "r"}
ok(got == {f"r{i}": 40 + i for i in range(5)}, "so every region keeps its own notes")

print(f"OK — {PASS} assertions passed (tempo, meter, markers and region numbers)")
