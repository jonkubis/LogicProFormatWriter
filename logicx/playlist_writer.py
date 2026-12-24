#!/usr/bin/env python3
"""Write playlists into a Logic arrangement as a TAKE FOLDER or as TRACK ALTERNATIVES
(PROJECTDATA_FORMAT.md §41–§42) — the write half of the Pro Tools playlist bridge.

    playlists = [{"name": "Lead v1", "main": True, "clips": [
                     {"file": "vox_01.wav", "position_tick": 0, "trim_in_samples": 0,
                      "length_samples": 88200, "name": "verse"}, ...]}, ...]
    clear_track(pd, 1)
    write_track_alternatives(pd, 1, playlists)     # one alternative per playlist (lossless)
    write_take_folder(pd, 1, playlists)            # or: one take lane per playlist, + comp

This is the same playlist shape `takes.playlists` / `takes.alternative_playlists` return, so a
read-modify-write round trip needs no conversion. Every file must already be in the project's
audio bin (an `lFuA` plus its first region); clip ticks are song ticks and may be fractional.

A clip may carry fades, as the readers return them: `fade_in` / `fade_out` in samples, `in_curve` /
`out_curve` (-99..99) and `fade_out_type` ('out', or 'x' / 'eqp' / 'xs' for a crossfade into the next
clip). Comp clips without any of these get Logic's own Quick Swipe crossfades. It may also carry `gain_db`
(-30..30, in tenths), `transpose`, `fine_tune`, `muted`, `looped` and `loop_ticks`. The last three are
refused in a take folder: Logic never has them on a lane.

A MIDI clip has `notes` [(tick, pitch, velocity, length)] and `length_ticks` instead of a file and a cut,
plus `name` and optionally `transpose`, `velocity_offset`, `dynamics_percent`. The track must be an
instrument track, and a MIDI playlist cannot be a comp (Logic has no MIDI comping).

Records are cloned from the project itself and only decoded fields are changed. The gnoS object
registry is left alone: Logic rebuilds it from the records on load (§10.7).
"""
from __future__ import annotations

import math
import os
import struct
import uuid

from .inspect import audio_files
from .projectdata import Record, _baked_infra, _instrument_arrange_positions, _u32, synthesize_midi_regions
from .sequences import ARRANGE, INACTIVE, META_LENGTH, META_START, NONE, REGION_ORIGIN, ROW_COMP, ROW_STUB, ROW_TRACK, SEQUENCE_CLASS
from .sequences import CROSSFADES, Fades, SequenceGraph, Settings, fade_type_number, iter_placements, pack_fades, pack_settings
from .session import MARKER_ORIGIN, _lfua_filename, _lfua_sample_rate, _region_records

_TAIL = bytes.fromhex("f1000000ffffff3f0000000000000000")       # end-of-events marker
_FADE_KEYS = ("fade_in", "fade_out", "in_curve", "out_curve", "fade_out_type")
_NAME_OFF = 0x62                                                # qSxT text offset
_IN_FOLDER, _REGION_INACTIVE = 0x1000, 0x0200                   # gRuA flags16_b


def _u16(b, o): return struct.unpack_from("<H", b, o)[0]


def _cls(r): return _u16(r.raw, 0x06)


def _seq(r): return _u32(r.raw, 0x08) >> 18


def _resize(raw):
    """Set the header's payload size to match the record."""
    struct.pack_into("<I", raw, 0x1c, len(raw) - 0x24)
    return bytes(raw)


def _fresh_uuid():
    """A version-1 UUID like Logic's, with a RANDOM node: uuid1's default would write this
    machine's network address into every file."""
    return uuid.uuid1(node=int.from_bytes(os.urandom(6), "big") | 1 << 40)


def _name_end(raw):
    n = _u16(raw, 0x24 + 0x4a)
    return 0x24 + 0x4c + n + (n & 1)


class PlaylistWriter:
    """Edits `pd` in place. `new_uuid` is injectable so output can be made reproducible."""

    def __init__(self, pd, new_uuid=None):
        self.pd = pd
        self.new_uuid = new_uuid or _fresh_uuid
        self.sample_rate = next((a["sample_rate"] for a in audio_files(pd)), 44100)
        self.tempo = pd.get_tempo_map() or [(0, 120.0)]

    # --- time -----------------------------------------------------------------
    def end_tick(self, tick, samples):
        """Song tick `samples` after `tick`, through the tempo map."""
        left = samples / self.sample_rate
        for i, (_t0, bpm) in enumerate(self.tempo):
            t1 = self.tempo[i + 1][0] if i + 1 < len(self.tempo) else math.inf
            if tick >= t1:
                continue
            span = (t1 - tick) * 60 / (bpm * 960)
            if left <= span:
                return tick + left * bpm * 960 / 60
            left, tick = left - span, t1
        return tick

    # --- audio regions ----------------------------------------------------------
    def _bin(self):
        """(file name -> file index, gRuA map, lFuA map, regions already placed somewhere)."""
        grua, lfua = _region_records(self.pd)
        by_name = {_lfua_filename(self.pd.records[i].raw): f for f, i in lfua.items()}
        used = {(p.file_index, p.region_k) for s in SequenceGraph(self.pd).seqs.values()
                for p in s.placements if p.status == 0x24}
        return by_name, grua, lfua, used

    def region(self, clip, *, fresh=False):
        """(file_index, k) of a region for `clip`: an unplaced bin region with the same cut and
        name when there is one, else a new gRuA cloned from the file's first region."""
        by_name, grua, lfua, used = self._bin()
        f = clip.get("file_index") if clip.get("file") is None else by_name.get(clip["file"])
        if f is None or (f, 0) not in grua:
            raise ValueError(f"{clip.get('file')!r} is not in the project's audio bin")
        base = self.pd.records[grua[(f, 0)]].raw
        trim = clip.get("trim_in_samples", 0)
        length = clip.get("length_samples") or _u32(base, 0x24 + 0x16)
        name = clip.get("name")
        ks = sorted(k for ff, k in grua if ff == f)
        if not fresh:
            for k in ks:
                raw = self.pd.records[grua[(f, k)]].raw
                own = raw[0x24 + 0x4c:0x24 + 0x4c + _u16(raw, 0x24 + 0x4a)].decode("latin-1")
                if (f, k) not in used and (_u32(raw, 0x2a), _u32(raw, 0x3a), own) == (trim, length, name or own):
                    return f, k
        k = ks[-1] + 1
        raw = bytearray(base)
        struct.pack_into("<I", raw, 0x0c, k << 16)
        struct.pack_into("<H", raw, 0x28, 0)                       # not in a take folder (yet)
        struct.pack_into("<I", raw, 0x24 + 0x06, trim)
        struct.pack_into("<I", raw, 0x24 + 0x16, length)
        u = self.new_uuid()
        struct.pack_into("<Q", raw, 0x24 + 0x2a, u.time | 0x1000 << 48)  # = the UUID's timestamp half
        ne = _name_end(raw)
        raw[ne + 0x56:ne + 0x66] = u.bytes
        raw[ne + 0x30:ne + 0x46] = b"\0" * 0x16                    # section bounds
        raw[ne + 0x6a:ne + 0x70] = b"\0" * 6                       # source / own take ids
        self.pd.records.insert(grua[(f, ks[-1])] + 1, Record(b"gRuA", bytes(raw)))
        self.set_name(f, k, name if name is not None else (clip.get("file") or "region").rsplit(".", 1)[0])
        rec = self.pd.records[_region_records(self.pd)[1][f]]
        lf = bytearray(rec.raw)                                    # lFuA counts the regions using the file
        d = max(lf.find(t) for t in (b"EVAW", b"ffac", b"FFIA", b" A4M"))
        if d >= 0:
            struct.pack_into("<I", lf, d + 0x34, len(ks) + 1)
            rec.raw = bytes(lf)
        return f, k

    def midi_region(self, clip, track, parent, lane):
        """A new MIDI region sequence holding the clip's notes, set up as a child of sequence `parent` on
        its row `lane`. Returns its index. It is not placed anywhere yet."""
        ordinal = next((n for n, (row, _ch) in _instrument_arrange_positions(self.pd).items() if row == track), None)
        if ordinal is None:
            raise ValueError(f"track {track} is not an instrument track; it cannot hold MIDI clips")
        base = 1 + max(SequenceGraph(self.pd).seqs)
        notes = [tuple(n[:4]) for n in clip["notes"]]
        at = math.floor(clip["position_tick"])
        idx = synthesize_midi_regions(self.pd, [(ordinal, notes, at, clip.get("name") or "MIDI")],
                                      prototype=_baked_infra()["midi_region_proto"], region_index_base=base << 18)[0] >> 18
        self.set_placements(ARRANGE, [e for e in self.placements(ARRANGE) if not (e[0] == 0x20 and _u32(e, 0x20) == idx * 4)])
        self.adopt(idx, parent, lane, _u32(self.arrange_row(track).raw, 0x2c))
        self._meta(idx, META_LENGTH, struct.pack("<I", round(clip["length_ticks"])))
        return idx

    def _meta(self, index, offset, data):
        """Overwrite bytes of a sequence's qeSM, `offset` counted from the end of its name."""
        rec = self._records(index, b"qeSM")[-1]
        n = _u16(rec.raw, 0x34)
        o, raw = 0x36 + n + (n & 1) + offset, bytearray(rec.raw)
        raw[o:o + len(data)] = data
        rec.raw = bytes(raw)

    def adopt(self, index, parent, lane, channel):
        """Point a region sequence at the sequence and row that hold it (qeSM name end + 0xcc / 0xd4 / 0xd8)."""
        self._meta(index, 0xCC, struct.pack("<I", channel))
        self._meta(index, 0xD4, struct.pack("<h", -lane))
        self._meta(index, 0xD8, struct.pack("<I", parent * 4))

    def put(self, clip, track, parent, lane, tick, channel, inactive=False):
        """(placement, region) for one plain clip; region is (file, k), or None for MIDI."""
        flags = INACTIVE if inactive else 0
        if "notes" in clip:
            child = self.midi_region(clip, track, parent, lane)
            return self.placement(lane, tick, channel, child=child, flags=flags | 0x400), None
        region = self.region(clip)
        return self.placement(lane, tick, channel, region=region, flags=flags), region

    def _grua(self, f, k):
        return self.pd.records[_region_records(self.pd)[0][(f, k)]]

    def set_name(self, f, k, name):
        rec = self._grua(f, k)
        nb, raw = name.encode("latin-1", "replace"), rec.raw
        rec.raw = _resize(bytearray(raw[:0x24 + 0x4a] + struct.pack("<H", len(nb)) + nb + b"\0" * (len(nb) & 1)
                                    + raw[_name_end(raw):]))

    def mark_take(self, f, k, *, number, active, take_id=0, source_id=0, comp=0, bounds=None):
        """Set the take/comp fields of a region (§41.3)."""
        rec = self._grua(f, k)
        raw = bytearray(rec.raw)
        ne = _name_end(raw)
        struct.pack_into("<H", raw, 0x28, _IN_FOLDER | (0 if active else _REGION_INACTIVE) | number & 0xFF)
        raw[ne + 0x21] = 1
        struct.pack_into("<H", raw, ne + 0x30, comp)
        if bounds:
            struct.pack_into("<I", raw, ne + 0x36, MARKER_ORIGIN + round(bounds[0]))
            struct.pack_into("<I", raw, ne + 0x3e, MARKER_ORIGIN + round(bounds[1]))
        struct.pack_into("<HHH", raw, ne + 0x6a, source_id, 0, take_id)
        rec.raw = bytes(raw)

    # --- placements and rows ------------------------------------------------------
    @staticmethod
    def placement(row, tick, channel, *, region=None, child=None, flags=0, fades=None):
        """An 80-byte placement: an audio `region` (file, k), or a sequence region owning `child`."""
        whole = math.floor(tick)
        frac = round((tick - whole) * 65536)
        if frac == 65536:
            whole, frac = whole + 1, 0
        ev = bytearray(0x50)
        ev[0] = 0x24 if region else 0x20
        struct.pack_into("<HI", ev, 0x02, frac, REGION_ORIGIN + whole)
        struct.pack_into("<IIH", ev, 0x0c, flags, channel, row)
        ev[0x17], ev[0x37] = 0x89, 0x8A
        ev[0x36] = 0x06
        struct.pack_into("<I", ev, 0x1c, 0x3FFFFFFF)
        struct.pack_into("<I", ev, 0x20, NONE if child is None else child * 4)
        struct.pack_into("<I", ev, 0x30, 0x600)
        ev[0x27], ev[0x47] = (0xBC, 0x89) if region else (0x88, 0x88)
        if region:
            struct.pack_into("<II", ev, 0x28, region[1], region[0] * 4)
        if fades:
            pack_fades(ev, fades)
        return bytes(ev)

    def fades(self, clips, regions, active=True, comp=False):
        """One `Fades` per clip of a lane or track (clips in time order, `regions` their (file, k))."""
        out = []
        for j, (c, region) in enumerate(zip(clips, regions)):
            if region is None:                                 # a MIDI clip
                out.append((None, -math.inf))
                continue
            f, k = region
            if any(key in c for key in _FADE_KEYS):
                per_ms = _lfua_sample_rate(self.pd.records[_region_records(self.pd)[1][f]].raw) / 1000
                fd = Fades(round(c.get("fade_in", 0) / per_ms), c.get("in_curve", 0),
                           round(c.get("fade_out", 0) / per_ms), c.get("out_curve", 0),
                           fade_type_number(c.get("fade_out_type", "out")))
            else:
                fd = _quick_swipe_fades(j, len(clips)) if comp else Fades()
            end = self.end_tick(c["position_tick"], c.get("length_samples") or _u32(self._grua(f, k).raw, 0x3a))
            after = clips[j + 1]["position_tick"] if j + 1 < len(clips) else math.inf
            if fd.out_type in CROSSFADES and end - after > 1:               # overlapping clips: half the length, as Logic has it
                fd = fd._replace(centre=max(fd.out_ms // 2 - 1, 0))
            touched = bool(out) and out[-1][0] is not None and out[-1][0].out_type in CROSSFADES and out[-1][1] >= c["position_tick"] - 1
            out.append((fd._replace(follows=bool(active and touched)), end))
        return [fd for fd, _end in out]

    def _records(self, index, tag):
        return [r for r in self.pd.records if r.tag == tag and _seq(r) == index and _cls(r) == SEQUENCE_CLASS]

    def _event_record(self, index):
        """The qSvE holding sequence `index`'s placements."""
        qs = self._records(index, b"qSvE")
        if not qs:
            raise ValueError(f"sequence {index} has no event list")
        return next((q for q in qs if any(True for _ in iter_placements(q.raw))), qs[0])

    def set_placements(self, index, events):
        """Replace the placements of sequence `index`, kept in time order as Logic writes them."""
        q = self._event_record(index)
        events = sorted(events, key=lambda e: (_u32(e, 4), _u16(e, 2)))
        q.raw = _resize(bytearray(q.raw[:0x24] + b"".join(events) + _TAIL))

    def placements(self, index):
        return [ev for _o, ev in iter_placements(self._event_record(index).raw)]

    def _rows(self, index):
        rows = self._records(index, b"karT")
        return [r for r in rows if _u32(r.raw, 0x12) != ROW_STUB], next(r for r in rows if _u32(r.raw, 0x12) == ROW_STUB)

    def add_row(self, index, payload):
        """Append a karT row; returns its 1-based number."""
        rows, stub = self._rows(index)
        raw = bytearray(stub.raw[:0x24] + payload)
        struct.pack_into("<I", raw, 0x12, len(rows))
        at = next(i for i, r in enumerate(self.pd.records) if r is stub)
        self.pd.records.insert(at, Record(b"karT", _resize(raw)))
        meta = self._records(index, b"qeSM")[-1]                  # list height = 60 per row
        m = bytearray(meta.raw)
        n = _u16(m, 0x24 + 0x10)
        struct.pack_into("<H", m, 0x24 + 0x12 + n + (n & 1) + 0x0a, min(60 * (len(rows) + 1), 0xFFFF))
        meta.raw = bytes(m)
        return len(rows) + 1

    def arrange_row(self, track):
        rows, _ = self._rows(ARRANGE)
        for r in rows:
            if _u32(r.raw, 0x12) + 1 == track:
                return r
        raise ValueError(f"no arrange track {track}")

    def add_sequence(self, name, channel):
        """A new empty sequence cloned from an existing empty one; returns its index."""
        graph = SequenceGraph(self.pd)
        donor = next((i for i, s in sorted(graph.seqs.items()) if i > ARRANGE and not s.rows and not s.placements
                      and self._records(i, b"qeSM") and self._records(i, b"qSvE")), None)
        if donor is None:
            raise ValueError("no empty sequence to clone")
        index = next(i for i in range(1, 1 << 14) if i not in graph.seqs)
        serial = 1 + max(_u32(r.raw, 0x24 + 0x08) for r in self.pd.records if r.tag == b"qeSM")
        meta = self._records(donor, b"qeSM")[-1].raw
        n = _u16(meta, 0x24 + 0x10)
        nb = name.encode("latin-1", "replace")
        rest = bytearray(meta[0x24 + 0x12 + n + (n & 1):])
        for off, val in ((0x09, b"\x10"), (0x0a, b"\0\0"), (0x3d, b"\x3c\0"), (0x44, b"\x42"), (0x4f, b"\x04"),
                         (0xcc, struct.pack("<I", channel)), (0xd2, b"\x01"), (0xd4, b"\xff"), (0xd8, b"\x04"), (0xfa, b"\x01")):
            rest[off:off + len(val)] = val
        m = bytearray(meta[:0x24 + 0x10] + struct.pack("<H", len(nb)) + nb + b"\0" * (len(nb) & 1) + rest)
        struct.pack_into("<I", m, 0x24 + 0x08, serial)
        q = bytearray(self._records(donor, b"qSvE")[-1].raw[:0x24] + _TAIL)
        struct.pack_into("<I", q, 0x0c, serial << 16)
        new = [Record(b"qeSM", _resize(m)), Record(b"karT", self._rows(donor)[1].raw), Record(b"qSvE", _resize(q))]
        for r in new:
            raw = bytearray(r.raw)
            struct.pack_into("<I", raw, 0x08, index << 18)
            r.raw = bytes(raw)
        at = 1 + max(i for i, r in enumerate(self.pd.records)
                     if r.tag == b"qSvE" and _cls(r) == SEQUENCE_CLASS and _seq(r) < index)
        self.pd.records[at:at] = new
        return index


def _main_index(playlists):
    mains = [i for i, p in enumerate(playlists) if p.get("main")]
    if len(playlists) < 1 or len(mains) != 1:
        raise ValueError("exactly one playlist must have main=True")
    return mains[0]


def clear_track(pd, track) -> list:
    """Remove every region from an arrange track (the regions stay in the audio bin).
    Returns the removed 80-byte placements."""
    w = PlaylistWriter(pd)
    evs = w.placements(ARRANGE)
    gone = [e for e in evs if _u16(e, 0x14) == track]
    if gone:
        w.set_placements(ARRANGE, [e for e in evs if _u16(e, 0x14) != track])
    return gone


def write_take_folder(pd, track, playlists, *, name=None, new_uuid=None) -> int:
    """Create one take folder on `track`: a take lane per playlist, in order. Playlists with
    kind == 'comp' become comp lanes instead; each of their clips must be a cut of one of the
    takes' files. The `main` playlist is the lane Logic plays. Returns the child sequence index."""
    main = _main_index(playlists)
    takes = [(i, p) for i, p in enumerate(playlists) if p.get("kind") != "comp"]
    comps = [(i, p) for i, p in enumerate(playlists) if p.get("kind") == "comp"]
    if not takes or not all(p["clips"] for _, p in takes + comps):
        raise ValueError("a take folder needs at least one take, and every playlist needs clips")
    if any(c.get("muted") or c.get("looped") for p in playlists for c in p["clips"]):
        raise ValueError("a take folder cannot hold muted or looped clips; use track alternatives, or drop them")
    if any("notes" in c for _, p in comps for c in p["clips"]):
        raise ValueError("Logic cannot comp MIDI: a MIDI playlist must be a take")
    w = PlaylistWriter(pd, new_uuid)
    row = w.arrange_row(track)
    channel = _u32(row.raw, 0x2c)
    start = min(c["position_tick"] for _, p in takes + comps for c in p["clips"])
    child = w.add_sequence(name if name is not None else _track_name(pd, channel), channel)

    def lane(kind, active, first):
        u = w.new_uuid()
        raw = struct.pack("<BBBBIIQ", kind, 0, 0x14, 0 if active else 0x08, 0, channel, 0)
        raw += b"\0" * 4 + u.bytes
        link = 0 if first or kind == ROW_COMP else NONE
        raw += bytes([0x02 if kind == ROW_COMP else 0, 0, 0x10, 0x04 if active else 0]) + b"\0" * 8
        raw += struct.pack("<I", link) + b"\xff\0"
        return w.add_row(child, raw[:len(row.raw) - 0x24])     # 94-byte rows in schema 6, 93 before

    events, sources, ends = [], [], []
    base_id = _next_take_id(pd)
    for n, (i, p) in enumerate(takes):
        r = lane(ROW_TRACK, i == main, n == 0)
        clips, regions, at = sorted(p["clips"], key=lambda c: c["position_tick"]), [], len(events)
        for c in clips:
            ev, region = w.put(c, track, child, r, c["position_tick"] - start, channel, inactive=i != main)
            regions.append(region)
            events.append(ev)
            w.set_placements(child, events)
            if region is None:
                ends.append(c["position_tick"] + c["length_ticks"])
                continue
            f, k = region
            ends.append(w.end_tick(c["position_tick"], c.get("length_samples") or _u32(w._grua(f, k).raw, 0x3a)))
            w.mark_take(f, k, number=len(takes) - n, active=i == main, take_id=base_id + n)
            t0 = c.get("trim_in_samples", 0)
            sources.append((f, t0, t0 + (c.get("length_samples") or _u32(w._grua(f, k).raw, 0x3a)), base_id + n, len(takes) - n))
        events[at:] = _finish(events[at:], clips, w.fades(clips, regions, i == main))
    for n, (i, p) in enumerate(comps):
        r = lane(ROW_COMP, i == main, False)
        clips, regions, at = sorted(p["clips"], key=lambda c: c["position_tick"]), [], len(events)
        for j, c in enumerate(clips):
            f, k = w.region({**c, "name": p["name"]}, fresh=True)
            t0, t1 = c.get("trim_in_samples", 0), c.get("trim_in_samples", 0) + c["length_samples"]
            src = next((s for s in sources if s[0] == f and s[1] <= t0 and t1 <= s[2]), None)
            if src is None:
                raise ValueError(f"comp {p['name']!r}: clip {j} is not a cut of any take in the folder")
            end = w.end_tick(c["position_tick"], c["length_samples"])
            w.mark_take(f, k, number=src[4], active=i == main, source_id=src[3], comp=n + 1,
                        bounds=(c["position_tick"], end))
            events.append(w.placement(r, c["position_tick"] - start, channel, region=(f, k),
                                      flags=0 if i == main else INACTIVE))
            regions.append((f, k))
            w.set_placements(child, events)
        events[at:] = _finish(events[at:], clips, w.fades(clips, regions, i == main, comp=True))
    w.set_placements(child, events)
    w._meta(child, META_LENGTH, struct.pack("<I", math.ceil(max(ends) - start - 1e-6)))     # else Logic shows the donor's length
    w._meta(child, META_START, struct.pack("<i", math.floor(start)))
    w.set_placements(ARRANGE, w.placements(ARRANGE) + [w.placement(track, start, channel, child=child)])
    return child


def _finish(events, clips, fades):
    """The placements of `clips` with their fades and region settings filled in."""
    out = []
    for ev, c, f in zip(events, clips, fades):
        ev = bytearray(ev)
        if f is not None:
            pack_fades(ev, f)
        pack_settings(ev, Settings(**{k: c[k] for k in Settings._fields if k in c}))
        out.append(bytes(ev))
    return out


def _quick_swipe_fades(j, n):
    """What Logic 12.2 gives section `j` of `n` of a comp: 10 ms at the outer edges, 20 ms equal-power
    crossfades in between."""
    last = j == n - 1
    return Fades(in_ms=0 if j else 10, out_ms=10 if last else 20, out_type=0 if last else 5)


def _next_take_id(pd):
    ids = [_u16(r.raw, _name_end(r.raw) + 0x6e) for r in pd.records
           if r.tag == b"gRuA" and _name_end(r.raw) + 0x70 <= len(r.raw)]
    return 1 + max(ids, default=0)


def _track_name(pd, channel):
    from .inspect import environment
    return next((e["name"] for e in environment(pd) if e["slot"] == channel), "")


def _name_record(like, link, text):
    """A qSxT text record: name of the track alternative whose rows link to it."""
    body = bytearray(_NAME_OFF) + text.encode("latin-1", "replace") + b"\0"
    body += b"\0" * (len(body) & 1)
    struct.pack_into("<IIII", body, 0x10, _NAME_OFF, len(body), 0x01000011, 0)
    struct.pack_into("<I", body, 0x00, len(body))
    raw = bytearray(like[:0x24])                              # header form and links of this version
    raw[0:4] = b"qSxT"
    struct.pack_into("<HHII", raw, 0x04, 1, 0x20, link << 16, 0xFFFF0000)
    raw[0x10:0x16] = b"\xff" * 6
    return Record(b"qSxT", _resize(raw + body))


def write_track_alternatives(pd, track, playlists, *, new_uuid=None) -> None:
    """Give `track` one track alternative per playlist, in order; `main` becomes the active one
    (its regions go on the arrange track, the others into the alternatives container)."""
    main = _main_index(playlists)
    w = PlaylistWriter(pd, new_uuid)
    row = w.arrange_row(track)
    if _u16(row.raw, 0x30):
        raise ValueError(f"track {track} already has alternatives")
    channel = _u32(row.raw, 0x2c)
    graph = SequenceGraph(pd)
    box = graph.alternatives_container()
    index = box.index if box else next((i for i, s in graph.seqs.items() if s.name == "Track Alternatives"), None)
    if index is None:
        index = w.add_sequence("Track Alternatives", 0x10)
    links = [r for r in pd.records if r.tag == b"qSxT"]
    link = 4 * (1 + max([_seq(r) for r in links], default=0))
    like = row.raw                                            # any record: only its header form is used
    for i, p in enumerate(playlists):
        raw = bytearray(row.raw)
        struct.pack_into("<H", raw, 0x30, i + 1)              # alternative number (1 = A)
        struct.pack_into("<I", raw, 0x58, link)
        if i == main:
            row.raw = bytes(raw)
            seq, number = ARRANGE, track
        else:
            raw[0x4c:0x50] = b"\0\0\x10\0"
            seq, number = index, w.add_row(index, bytes(raw[0x24:]))
        clips = sorted(p["clips"], key=lambda c: c["position_tick"])
        regions, events, before = [], [], w.placements(seq)
        for c in clips:
            ev, region = w.put(c, track, seq, number, c["position_tick"], channel)
            regions.append(region)
            events.append(ev)
            w.set_placements(seq, before + events)
        w.set_placements(seq, before + _finish(events, clips, w.fades(clips, regions)))
        pd.records.append(_name_record(like, link, p["name"]))
        link += 4
