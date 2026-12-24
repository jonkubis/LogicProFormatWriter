#!/usr/bin/env python3
"""Take folders, Quick Swipe comps and Track Alternatives — read path (§41–§42).

TAKE FOLDER. A `0x20` placement whose child sequence is a mini-arrangement of LANES (karT
rows): rowType 1 = take lane, 6 = comp lane. Lane placements are FOLDER-RELATIVE; placement
flag 0x10 = not audible. The folder's own length cuts off what its lanes hold (cropping a folder in Logic
leaves the takes alone): `playing_regions` and `playlists` give what is left, `take_folders` the whole
regions. A comp SECTION is its own gRuA cut from the source take (trim/length
are the section), named after the comp; tail+0x6a = the source take's id, which the take
itself carries at tail+0x6e. So a comp is a list of clips — a Pro Tools comp playlist — and
each take lane is an alternate playlist.

TRACK ALTERNATIVES. The active alternative is simply what is on the arrange track. Each
INACTIVE one is a row of a separate container sequence: the row repeats the track's UUID and
channel, and its placements (song-absolute ticks) are that alternative's regions, take folders
included. Every alternative's row, active or not, carries its number at raw +0x30 (1 = 'A'; 0 =
the track has no alternatives) and its name through raw +0x58 / 4 = the index of a `qSxT` text
record. One alternative = one Pro Tools playlist.
"""
from __future__ import annotations

import math
import struct

from .projectdata import _u32
from .sequences import AUDIO_PLACE, INACTIVE, NONE, ROW_COMP, ROW_TRACK, SEQ_PLACE, SequenceGraph
from .session import _lfua_sample_rate, _placed_region, _region_records, _settings


def _u16(b, o): return struct.unpack_from("<H", b, o)[0] if o + 2 <= len(b) else 0


class _Context:
    """Everything needed to turn a Placement into a region dict."""

    def __init__(self, pd, graph=None):
        self.pd, self.graph = pd, graph or SequenceGraph(pd)
        self.grua, self.lfua = _region_records(pd)
        self.tempo = pd.get_tempo_map() or [(0, 120.0)]

    def seconds(self, a, b):
        """Time from song tick `a` to song tick `b`."""
        starts = [-math.inf] + [t for t, _bpm in self.tempo[1:]] + [math.inf]
        return sum(max(0, min(b, t1) - max(a, t0)) * 60 / (bpm * 960)
                   for (_t, bpm), t0, t1 in zip(self.tempo, starts, starts[1:]))

    def cut(self, r, p, length):
        """The fields of lane region `r` that change because its folder `p` is only `length` ticks long
        ({} if it fits; region ends fall between ticks, so 2 ticks over is a fit)."""
        left = max(length - r["position_tick"], 0)
        if r["kind"] == "midi":
            return {"length_ticks": left} if (r["length_ticks"] or 0) > left + 2 else {}
        at, rate = p.tick + r["position_tick"], _lfua_sample_rate(self.lfua_raw(r["file_index"]))
        if r.get("length_samples", 0) <= self.seconds(at, at + left + 2) * rate:
            return {}
        return {"length_samples": round(self.seconds(at, at + left) * rate), "fade_out": 0, "out_curve": 0,
                "fade_out_type": "out"}

    def lfua_raw(self, f):
        return self.pd.records[self.lfua[f]].raw if f in self.lfua else None

    def region(self, p):
        s = self.graph.seqs.get(p.child)
        out = {"kind": "midi", "child_seq": p.child, "position_tick": p.tick, "name": s.name if s else "",
               "length_ticks": s.length_ticks if s else None, **_settings(p)}
        if p.status == AUDIO_PLACE:
            out = {"kind": "audio", "position_tick": p.tick, **_placed_region(self.pd, self.grua, self.lfua, p)}
        out["active"] = not p.flags & INACTIVE
        return out

    def tail(self, p):
        """Take/comp fields of an audio region, relative to its gRuA name end."""
        gi = self.grua.get((p.file_index, p.region_k)) if p.status == AUDIO_PLACE else None
        if gi is None:
            return {}
        raw = self.pd.records[gi].raw
        nl = _u16(raw, 0x24 + 0x4a)
        ne = 0x24 + 0x4c + nl + (nl & 1)
        return {"take_number": _u16(raw, 0x28) & 0xFF, "take_id": _u16(raw, ne + 0x6e),
                "source_take_id": _u16(raw, ne + 0x6a),
                "abs_start": _u32(raw, ne + 0x36) or 0, "abs_end": _u32(raw, ne + 0x3e) or 0}


def _letters(n):
    """0 -> 'A', 25 -> 'Z', 26 -> 'AA' ..."""
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _decode_folder(ctx, p):
    seq = ctx.graph.seqs[p.child]
    takes, comps, active = [], [], None
    comp_rows = [r.number for r in seq.rows if r.kind == ROW_COMP]
    for row in seq.rows:
        ps = sorted(seq.on_row(row.number), key=lambda q: q.tick)
        regs, tails = [ctx.region(q) for q in ps], [ctx.tail(q) for q in ps]
        for r in regs if seq.length_ticks else ():
            r["folder_cut"] = ctx.cut(r, p, seq.length_ticks)
        is_active = any(r["active"] for r in regs)
        if row.kind == ROW_COMP:
            sections = []
            for r, t in zip(regs, tails):
                # the [start,end) cache has a project-dependent origin, so only its span is used
                span = t["abs_end"] - t["abs_start"] if t.get("abs_end") else None
                sections.append({"start_tick": r["position_tick"],
                                 "end_tick": r["position_tick"] + span if span else None,
                                 "source_take_id": t.get("source_take_id"), "region": r})
            names = sorted({r.get("name") for r in regs if r.get("name")})
            letter = _letters(comp_rows.index(row.number))
            comps.append({"lane": row.number, "letter": letter, "active": is_active,
                          "name": names[0] if len(names) == 1 else names, "sections": sections})
            if is_active:
                active = {"kind": "comp", "lane": row.number, "letter": letter}
        else:
            t = tails[0] if tails else {}
            takes.append({"lane": row.number, "take_id": t.get("take_id"), "take_number": t.get("take_number"),
                          "name": regs[0].get("name", "") if regs else "", "active": is_active,
                          "empty": not regs, "regions": regs})
            if is_active and active is None:
                active = {"kind": "take", "lane": row.number, "letter": None}
    lane_of = {t["take_id"]: t["lane"] for t in takes if t["take_id"]}
    for c in comps:                       # None = the source take was deleted from the folder
        for s in c["sections"]:
            s["source_lane"] = lane_of.get(s["source_take_id"])
    return {"track": p.track, "position_tick": p.tick, "child_seq": p.child, "name": seq.name,
            "length_ticks": seq.length_ticks, "muted": p.settings.muted, "expanded": bool(p.flags & 0x100), "has_comp": bool(comps),
            "lanes": [{"lane": r.number, "kind": {ROW_TRACK: "take", ROW_COMP: "comp"}.get(r.kind, f"row{r.kind}"),
                       "active": not r.inactive} for r in seq.rows],
            "takes": takes, "comps": comps, "active": active}


def _folders_in(ctx, seq, row=None):
    return [_decode_folder(ctx, p) for p in seq.placements
            if (row is None or p.track == row) and ctx.graph.kind(p) == "take_folder"]


def take_folders(pd, graph=None) -> list:
    """Every take folder in the ARRANGEMENT (folders inside inactive track alternatives are in
    `track_alternatives`). Section and region ticks are folder-relative; a region's `folder_cut` holds the
    fields that differ in what the folder lets through:

      [{track, position_tick, length_ticks, child_seq, name, muted, expanded, has_comp,
        lanes:  [{lane, kind: 'take'|'comp', active}],
        takes:  [{lane, take_id, take_number, name, active, empty, regions:[region]}],
        comps:  [{lane, letter, name, active,
                  sections:[{start_tick, end_tick, source_take_id, source_lane, region}]}],
        active: {'kind': 'comp'|'take', 'lane': n, 'letter': 'A'|None} | None}]"""
    ctx = _Context(pd, graph)
    return [_decode_folder(ctx, p) for p in ctx.graph.arranged() if ctx.graph.kind(p) == "take_folder"]


def playing_regions(folder) -> list:
    """What the folder plays, as plain regions on the folder's track at song ticks: the active
    comp's sections, else the active take's regions."""
    a = folder.get("active")
    if not a:
        return []
    if a["kind"] == "comp":
        regs = [s["region"] for c in folder["comps"] if c["lane"] == a["lane"] for s in c["sections"]]
    else:
        regs = [r for t in folder["takes"] if t["lane"] == a["lane"] for r in t["regions"]]
    return [{**{k: v for k, v in r.items() if k != "active"}, "track": folder["track"],
             "position_tick": folder["position_tick"] + r["position_tick"],
             "muted": folder["muted"] or r["muted"], "take_folder": folder["child_seq"], "comp": a["letter"], "lane": a["lane"]}
            for r in _heard(regs)]


def _heard(regions):
    """Lane regions as their folder lets them through; those past its end are dropped."""
    for r in regions:
        cut = r.get("folder_cut") or {}
        if cut.get("length_samples", 1) and cut.get("length_ticks", 1):
            yield {k: v for k, v in {**r, **cut}.items() if k != "folder_cut"}


def _clip(r, base=0):
    keys = ("kind", "file", "file_index", "trim_in_samples", "length_samples", "name", "fade_in", "fade_out",
            "in_curve", "out_curve", "fade_out_type", "muted", "gain_db", "transpose", "fine_tune", "looped", "loop_ticks",
            "length_ticks", "velocity_offset", "dynamics_percent")
    out = {k: r[k] for k in keys if k in r}
    out["position_tick"] = base + r["position_tick"]
    if r.get("kind") == "midi":
        out["child_seq"] = r["child_seq"]
    return out


def playlists(folder) -> list:
    """One take folder as DAW-neutral playlists (the Pro Tools view): one per comp and one per
    non-empty take, clips at song ticks, cut where the folder ends. `main` marks the one Logic plays."""
    a, base, out = folder.get("active") or {}, folder["position_tick"], []
    for c in folder["comps"]:
        out.append({"name": c["name"] if isinstance(c["name"], str) else f"Comp {c['letter']}",
                    "kind": "comp", "letter": c["letter"], "main": a.get("lane") == c["lane"],
                    "clips": [_clip(r, base) for r in _heard(s["region"] for s in c["sections"])]})
    for t in folder["takes"]:
        if not t["empty"]:
            out.append({"name": t["name"], "kind": "take", "take_number": t["take_number"],
                        "main": a.get("lane") == t["lane"], "clips": [_clip(r, base) for r in _heard(t["regions"])]})
    return out


def _alternative_names(pd):
    """qSxT index -> text. Payload +0x10 = text offset; the text is NUL-terminated ASCII."""
    out = {}
    for r in pd.records:
        if r.tag == b"qSxT" and len(r.raw) > 0x38:
            off = 0x24 + (_u32(r.raw, 0x34) or 0)
            out[(_u32(r.raw, 0x08) or 0) >> 18] = r.raw[off:].split(b"\0", 1)[0].decode("latin-1", "replace")
    return out


def track_alternatives(pd, graph=None) -> list:
    """Tracks that have alternatives, each with ALL of them (the active one included), in
    Logic's own order:

      [{track, uuid, channel,
        alternatives: [{number, name, active, regions:[region], take_folders:[folder]}]}]

    Regions are at song ticks; an alternative's regions list holds its plain audio/MIDI regions
    and its take folders are decoded separately."""
    ctx = _Context(pd, graph)
    box = ctx.graph.alternatives_container()
    if box is None:
        return []
    names = _alternative_names(pd)

    def one(seq, row, track, active):
        regs = [ctx.region(p) for p in sorted(seq.on_row(row.number), key=lambda q: q.tick)
                if p.status == AUDIO_PLACE or ctx.graph.kind(p) == "region"]
        folders = _folders_in(ctx, seq, row.number)
        for f in folders:
            f["track"] = track
        link = None if row.name_link == NONE else row.name_link // 4
        return {"number": row.alternative, "name": names.get(link, ""), "active": active,
                "regions": regs, "take_folders": folders}

    by_uuid = {}
    for row in box.rows:
        by_uuid.setdefault(row.uuid, []).append(row)
    out = []
    for row in ctx.graph.arrange.rows:
        if row.uuid not in by_uuid:
            continue
        alts = [one(ctx.graph.arrange, row, row.number, True)]
        alts += [one(box, r, row.number, False) for r in by_uuid[row.uuid]]
        alts.sort(key=lambda a: a["number"])
        out.append({"track": row.number, "uuid": row.uuid, "channel": row.channel, "alternatives": alts})
    return out


def alternative_playlists(entry) -> list:
    """One track's alternatives as DAW-neutral playlists: one per alternative, clips at song
    ticks with take folders resolved to what they play. `main` marks the active one."""
    return [{"name": a["name"], "kind": "alternative", "main": a["active"],
             "clips": sorted([_clip(r) for r in a["regions"]]
                             + [_clip(r) for f in a["take_folders"] for r in playing_regions(f)],
                             key=lambda c: c["position_tick"])} for a in entry["alternatives"]]
