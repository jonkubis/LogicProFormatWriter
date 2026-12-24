#!/usr/bin/env python3
"""Assemble a DAW-agnostic **SessionModel** from a Logic `ProjectData` — the port-ready
extraction that a Logic→(Pro Tools / AAF / SMF / …) converter consumes.

It ties the verified decoders together into one model: the timeline (tempo/meter/markers),
and every AUDIO and MIDI region with its **absolute position, content, and edits**:

    from logicx.session import session_model
    m = session_model(pd)
    # m["audio_regions"]  -> [{track, position_tick, length_samples, trim_in_samples, file, name,
    #                          fade_in, fade_out, in_curve, out_curve, fade_out_type, muted,
    #                          gain_db, transpose, fine_tune, looped, loop_ticks}]
    # m["midi_regions"]   -> [{track, position_tick, length_ticks, name, notes:[(tick,pitch,vel,len)],
    #                          muted_notes:[same], muted, transpose, velocity_offset, dynamics_percent, looped, loop_ticks}]
    # m["take_folders"] / m["track_alternatives"] -> playlists (see logicx.takes)
    # m["tempo_map"] / ["meter_map"] / ["markers"] / ["initial_bpm"]

Positions are 960-PPQ ticks from song start (bar1 = 0), fractional when a region is off the
tick grid; audio trim/length and fade lengths are in SAMPLES of the source file. A fade may be
longer than its region (Logic allows it); fade_out_type 'out' = a plain fade, anything else = a
crossfade into the next region ('x', 'eqp', 'xs').

Region settings are reported, not applied: MUTED REGIONS ARE INCLUDED (check `muted`), a looped
region appears once (`loop_ticks` = total length with its repeats; None = until the next region),
and MIDI notes are as stored, before transpose, velocity and dynamics. Notes that start outside their
region (cropped away) are left out, and muted ones are listed apart. Plain folders are opened: their regions appear on the arrange
track with the same channel. Logic ignores `transpose` / `fine_tune` on audio without a flex mode.
Everything here is verified against real sessions (see PROJECTDATA_FORMAT.md §3–§8, §17/§35.1,
§36); the audio-region trim-in (`gRuA pay+0x06`) is §17.
"""
from __future__ import annotations

import struct

from .projectdata import ProjectData, _u32, REC_HEADER_SIZE, REC_SIZE_OFF, rtf_text
from . import inspect as _lx
from .sequences import AUDIO_PLACE, SequenceGraph, fade_type_name

MARKER_ORIGIN = 38400          # marker/tempo event position = 38400 + tick@960  (§3/§6)


def _u16(b, o): return struct.unpack_from("<H", b, o)[0]


_AUDIO_PLACE, _MIDI_PLACE = 0x24, 0x20


def _placements(pd, marker):
    """Every placement of `marker` (_AUDIO_PLACE / _MIDI_PLACE) in every sequence, as dicts. Kept because
    ptx2logic uses it; new code should read `SequenceGraph` directly. A MIDI region is identified by `child`."""
    audio = marker == _AUDIO_PLACE
    return [{"track": p.track, "position_tick": p.tick, "region_index": p.file_index if audio else 0,
             "region_k": p.region_k if audio else None, "seq": p.seq, "child": p.child, "flags": p.flags}
            for s in SequenceGraph(pd).seqs.values() for p in s.placements if p.status == marker]


def _region_records(pd):
    """(gRuA by (file_idx, region_k), lFuA by file_idx) — record indices."""
    grua, lfua = {}, {}
    for i, r in enumerate(pd.records):
        if r.tag not in (b"gRuA", b"lFuA") or len(r.raw) < 0x10:
            continue
        rid, ordv = _u32(r.raw, 0x08), _u32(r.raw, 0x0c)
        if rid % 0x40000:
            continue
        if r.tag == b"gRuA" and ordv % 0x10000 == 0:
            grua[(rid // 0x40000, ordv >> 16)] = i
        elif r.tag == b"lFuA":
            lfua.setdefault(rid // 0x40000, i)
    return grua, lfua


def audio_regions(pd, graph=None) -> list:
    """Every plain audio region on an ARRANGE track, with its own trim/length/fades/name and
    source file. A placement names gRuA(file_idx << 18, k << 16): one file cut into several
    regions shares one file index, so resolving on the file alone returns an arbitrary sibling.
    Regions inside take folders and inactive track alternatives are not here (see `takes`)."""
    graph = graph or SequenceGraph(pd)
    grua, lfua = _region_records(pd)
    out = []
    for p in graph.arranged():
        if p.status != AUDIO_PLACE:
            continue
        out.append({"track": p.track, "position_tick": p.tick, **_placed_region(pd, grua, lfua, p)})
    return out


def _settings(p):
    keys = ("muted", "gain_db", "transpose", "fine_tune", "looped", "loop_ticks") if p.status == AUDIO_PLACE else \
        ("muted", "transpose", "velocity_offset", "dynamics_percent", "looped", "loop_ticks")
    return {k: getattr(p.settings, k) for k in keys}


def _placed_region(pd, grua, lfua, p):
    """File, cut, name, fades and settings of the audio region that placement `p` puts on a track."""
    gi, li = grua.get((p.file_index, p.region_k)), lfua.get(p.file_index)
    lf = pd.records[li].raw if li is not None else None
    out = {"file": _lfua_filename(lf) if lf else None, "file_index": p.file_index, "region_k": p.region_k,
           **_settings(p)}
    if gi is not None:
        out.update(_grua_region(pd.records[gi].raw))
    if not (out.get("fade_in") or out.get("fade_out")):       # no old-style EDAF: the placement has them
        f, per_ms = p.fades, _lfua_sample_rate(lf) / 1000
        out.update(fade_in=round(f.in_ms * per_ms), fade_out=round(f.out_ms * per_ms),
                   in_curve=f.in_curve, out_curve=f.out_curve, fade_out_type=fade_type_name(f.out_type))
    return out


def _grua_region(raw):
    """Audio-region edit params from a gRuA record (§17/§35.1)."""
    pay = raw[0x24:]
    nlen = _u16(pay, 0x4a)
    e = raw.find(b"EDAF")
    fin = fout = ic = oc = 0
    if e >= 0:
        fin, fout = _u32(raw, e + 0x10) or 0, _u32(raw, e + 0x14) or 0
        ic, oc = raw[e + 0x1c], raw[e + 0x1d]
    return {"trim_in_samples": _u32(pay, 0x06), "length_samples": _u32(pay, 0x16),
            "fade_in": fin, "fade_out": fout,
            "in_curve": ic - 256 if ic > 127 else ic, "out_curve": oc - 256 if oc > 127 else oc,
            "fade_out_type": "out",
            "name": pay[0x4c:0x4c + nlen].decode("latin-1", "replace")}


def _lfua_filename(raw):
    pay = raw[0x24:]
    n = _u16(pay, 0x08)
    return pay[0x0a:0x0a + n * 2].decode("utf-16-le", "replace")


def _lfua_sample_rate(raw, default=44100):
    """Sample rate of an audio file (§8.7: after the container tag); `default` if it has none."""
    d = max((raw.find(t) for t in (b"EVAW", b"ffac", b"FFIA", b" A4M")), default=-1) if raw else -1
    return (_u32(raw, d + 0x14) if d >= 0 else 0) or default


def markers(pd):
    """Song markers as [(tick, name)] (§6). Positions are always recovered; names are
    paired from the marker-name qSxT records by link-id."""
    idx = pd._find_marker_qsve()
    if idx is None:
        return []
    raw = pd.records[idx].raw
    ps = _u32(raw, REC_SIZE_OFF)
    body = raw[REC_HEADER_SIZE:REC_HEADER_SIZE + ps]
    evs, o = [], 0                                   # marker events start at payload offset 0
    while o + 48 <= len(body) and body[o:o + 4] == b"\x12\x00\x00\x00":
        evs.append((_u32(body, o + 0x10), _u32(body, o + 0x04) - MARKER_ORIGIN))
        o += 48
    names = {}
    for r in pd.records:
        if r.tag == b"qSxT":
            if b"{\\rtf" in r.raw:
                names[_u16(r.raw, 0x0a)] = rtf_text(r.raw).strip()
    return [(tick, names.get(lid, "")) for lid, tick in evs]


def session_model(pd) -> dict:
    """Full port-ready SessionModel (see module docstring)."""
    from . import takes as _tk
    graph = SequenceGraph(pd)
    folders = _tk.take_folders(pd, graph)
    alts = _tk.track_alternatives(pd, graph)
    stored = {r["idx"] >> 18: r for r in _lx.midi_notes(pd)}

    def midi_content(child, length=None):
        """Name, length and notes of a MIDI region; `length` if its take folder cuts it shorter."""
        s = graph.seqs[child]
        r, length = stored.get(child, {"notes": [], "muted": ()}), length or s.length_ticks
        inside = [(i in r["muted"], n) for i, n in enumerate(r["notes"]) if 0 <= n[0] < length]
        return {"name": s.name, "length_ticks": length, "notes": [n for m, n in inside if not m],
                "muted_notes": [n for m, n in inside if m]}

    def with_notes(playlists):
        for p in playlists:
            for c in p["clips"]:
                if c.get("kind") == "midi":
                    c.update(midi_content(c["child_seq"], c["length_ticks"]))
        return playlists

    # what PLAYS: plain regions on arrange tracks, plus each take folder's active comp/take.
    # Inactive takes, comps and track alternatives appear only under their own keys below.
    audio = audio_regions(pd, graph)
    midi = []
    for p in graph.arranged():
        if graph.kind(p) == "region":
            midi.append({"track": p.track, "position_tick": p.tick, **_settings(p), **midi_content(p.child)})
    for f in folders:
        for r in _tk.playing_regions(f):
            if r["kind"] == "audio":
                audio.append(r)
            else:
                midi.append({**{k: v for k, v in r.items() if k not in ("kind", "child_seq")},
                             **midi_content(r["child_seq"], r["length_ticks"])})

    si = _lx.song_info(pd)
    return {
        "ppq": 960,
        "initial_bpm": si.get("initial_bpm"),
        "sample_rate": si.get("sample_rate"),
        "tempo_map": pd.get_tempo_map(),       # [(tick, bpm)]
        "meter_map": pd.get_meter_map(),       # [(tick, num, den)]
        "markers": markers(pd),                # [(tick, name)]
        "tracks": sorted({r["track"] for r in audio} | {r["track"] for r in midi}),
        "audio_regions": audio,
        "midi_regions": midi,
        # DAW-neutral playlists (`main` = what Logic plays) — the Pro Tools playlist view (§42)
        "take_folders": [{"track": f["track"], "position_tick": f["position_tick"], "length_ticks": f["length_ticks"],
                          "name": f["name"], "muted": f["muted"],
                          "active": f["active"], "playlists": with_notes(_tk.playlists(f))} for f in folders],
        "track_alternatives": [{"track": a["track"], "playlists": with_notes(_tk.alternative_playlists(a))} for a in alts],
    }
