#!/usr/bin/env python3
"""Region placements and the sequence graph (PROJECTDATA_FORMAT.md §41–§42).

A Logic arrangement is a tree of SEQUENCES. Sequence `n` is the group of `qeSM` (name/meta),
`karT` (rows) and `qSvE` (events) records whose idx@0x08 == n << 18. A row is a track, a take
or comp lane, or a track alternative, depending on what the sequence is. Regions are 80-byte
placement events whose row number is `track`; a `0x20` placement owns a CHILD sequence
(+0x20 / 4): a MIDI region's events, a take folder, or an automation holder.

Only what is reachable from the arrange sequence plays. Track alternatives live in a separate
container that nothing references, so scanning every qSvE for regions counts them as playing.

Only records of classId 0x17 belong to this tree. Other classes reuse the same index numbers
(a class-0x16 'Untitled' set also sits at index 1), so an index alone is ambiguous.
"""
from __future__ import annotations

import struct
from collections import namedtuple

from .projectdata import _u32

REGION_ORIGIN = 34560          # placement position field = 34560 + tick@960 (§3)
AUDIO_PLACE, SEQ_PLACE = 0x24, 0x20
PLACEMENT_SIZE = 0x50
ARRANGE = 1                    # sequence index of the arrange window's track list
ROW_TRACK, ROW_COMP = 1, 6     # karT rowType raw[0x24]
ROW_STUB = 0x7FFFFFFF          # header +0x12 of the record ending a row list
INACTIVE = 0x10                # placement flags: inactive take / comp lane. On a plain arrange region it is
                               # NOT mute (Logic shows such a region unmuted, §42.7); meaning there unknown
NONE = 0xFFFFFFFF
META_LENGTH = 0x3C             # qeSM: u32 length in ticks, counted from the end of the (even-padded) name
META_START = 0xE0              # likewise: i32 position tick of the region or folder that owns the sequence
SEQUENCE_CLASS = 0x17          # classId@0x06 of arrange-type sequences (other classes reuse indices)

Row = namedtuple("Row", "number kind channel uuid alternative name_link inactive")
Placement = namedtuple("Placement", "seq offset status tick flags channel track child region_k file_index fades settings")

# Region fades (§42.7). Lengths in ms (they may exceed the region: Logic keeps and shows them), curves
# -99..99. An out_type in CROSSFADES makes the fade-out a crossfade into the next region; `follows` = the previous
# region crossfades into this one; `centre` is written on crossfades between OVERLAPPING regions.
Fades = namedtuple("Fades", "in_ms in_curve out_ms out_curve out_type follows centre", defaults=(0,) * 7)
FADE_TYPES = {0: "out", 4: "x", 5: "eqp", 6: "xs"}     # Logic's Out, X, EqP, X S; it shows 1, 2, 3, 7 as Out too
CROSSFADES = (4, 5, 6)
_FOLLOWS = 0x80                        # +0x42

# Region inspector settings (§42.8). `loop_ticks` = total length of a loop, the region itself included;
# None when not looped, or looped with no end of its own. gain_db is None on sequence (MIDI) regions,
# where the same byte is the velocity offset; velocity_offset and dynamics_percent are None on audio.
# dynamics_percent is None too for a code whose percentage is not known.
Settings = namedtuple("Settings", "muted gain_db transpose fine_tune looped loop_ticks velocity_offset dynamics_percent",
                      defaults=(False, 0.0, 0, 0, False, None, None, None))
DYNAMICS = {6: 100, 8: 112, 10: 150, 12: 200, 14: 400}     # +0x31 on MIDI regions; Logic shows 14 and up as 400%
MUTED, LOOPED, LOOP_END = 0x01, 0x200, 0x1000              # placement flags +0x0c
_NO_LOOP_END = 0x3FFFFFFF


def _u16(b, o):
    return struct.unpack_from("<H", b, o)[0] if o + 2 <= len(b) else 0


def is_placement(bd, o=0):
    """True if an 80-byte region placement starts at bd[o]. Tested on the status byte and the
    event's four constant word tags ONLY. Do not add a range test on the position: bytes
    +0x02..03 are a sub-tick fraction (nonzero for any region not exactly on a tick) and the
    tick itself is below REGION_ORIGIN for a region starting before bar 1."""
    return (o + PLACEMENT_SIZE <= len(bd) and bd[o] in (AUDIO_PLACE, SEQ_PLACE) and bd[o + 1] == 0
            and bd[o + 0x17] == 0x89 and bd[o + 0x37] == 0x8A
            and bd[o + 0x47] == (0x89 if bd[o] == AUDIO_PLACE else 0x88))


def position_tick(ev):
    """Tick from the sequence start: u32@+0x04 plus the u16 sub-tick fraction @+0x02 / 65536.
    An int when the region sits exactly on a tick, else a float (exact in binary)."""
    whole, frac = _u32(ev, 0x04) - REGION_ORIGIN, _u16(ev, 0x02)
    return whole + frac / 65536 if frac else whole


def iter_placements(raw):
    """(offset, 80-byte event) for every region placement in one qSvE record."""
    bd = raw[0x24:0x24 + (_u32(raw, 0x1c) or 0)]
    o = 0
    while o + PLACEMENT_SIZE <= len(bd):                  # events are 16-byte aligned
        if is_placement(bd, o):
            yield o, bd[o:o + PLACEMENT_SIZE]
            o += PLACEMENT_SIZE
        else:
            o += 16


def _signed(b):
    return b - 256 if b > 127 else b


def parse_fades(ev):
    return Fades(_u32(ev, 0x4c) & 0xFFFFFF, _signed(ev[0x4f]), _u32(ev, 0x48) & 0xFFFFFF, _signed(ev[0x4b]),
                 ev[0x43], bool(ev[0x42] & _FOLLOWS), _u32(ev, 0x44) & 0xFFFFFF)


def pack_fades(ev, f):
    """Write `f` into the 80-byte event `ev` (a bytearray), leaving its +0x47 word tag alone."""
    if not (0 <= f.in_ms <= 0xFFFFFF and 0 <= f.out_ms <= 0xFFFFFF and abs(f.in_curve) <= 99 and abs(f.out_curve) <= 99):
        raise ValueError(f"fade out of range: {f}")
    ev[0x42] = ev[0x42] & ~_FOLLOWS | (_FOLLOWS if f.follows else 0)
    ev[0x43] = f.out_type
    ev[0x44:0x47] = f.centre.to_bytes(3, "little")
    ev[0x48:0x50] = (f.out_ms.to_bytes(3, "little") + bytes([f.out_curve & 0xFF])
                     + f.in_ms.to_bytes(3, "little") + bytes([f.in_curve & 0xFF]))


def parse_settings(ev):
    flags, end, tenths = _u32(ev, 0x0c), _u32(ev, 0x1c), ev[0x30] & 0x1F
    gain = (_signed(ev[0x34]) * 10 + (tenths - 32 if tenths > 15 else tenths)) / 10
    looped = bool(flags & LOOPED)
    audio = ev[0] == AUDIO_PLACE
    return Settings(bool(flags & MUTED), gain if audio else None, _signed(ev[0x35]), _signed(ev[0x32]),
                    looped, end if looped and end != _NO_LOOP_END else None,
                    None if audio else _signed(ev[0x34]), None if audio else DYNAMICS.get(min(ev[0x31], 14)))


def pack_settings(ev, s):
    """Write `s` into the 80-byte placement `ev` (a bytearray), as an audio or a MIDI region."""
    audio = ev[0] == AUDIO_PLACE
    if not (-30 <= (s.gain_db or 0) <= 30 and abs(s.transpose) <= 36 and abs(s.fine_tune) <= 50
            and abs(s.velocity_offset or 0) <= 99):
        raise ValueError(f"region setting out of Logic's range: {s}")
    if s.loop_ticks is not None and not (s.looped and 0 < s.loop_ticks < _NO_LOOP_END):
        raise ValueError(f"loop_ticks needs looped=True and a positive length: {s}")
    flags = _u32(ev, 0x0c) & ~(MUTED | LOOPED | LOOP_END)
    flags |= MUTED * s.muted | LOOPED * s.looped | LOOP_END * (s.loop_ticks is not None)
    struct.pack_into("<I", ev, 0x0c, flags)
    struct.pack_into("<I", ev, 0x1c, _NO_LOOP_END if s.loop_ticks is None else round(s.loop_ticks))
    ev[0x35], ev[0x32] = s.transpose & 0xFF, s.fine_tune & 0xFF
    if not audio:
        ev[0x34] = (s.velocity_offset or 0) & 0xFF
        ev[0x31] = next(k for k, v in DYNAMICS.items() if v == (s.dynamics_percent or 100))
        return
    whole = int(round(s.gain_db * 10) / 10)                   # both parts carry the sign
    ev[0x34] = whole & 0xFF
    ev[0x30] = ev[0x30] & 0xE0 | (round(s.gain_db * 10) - whole * 10) & 0x1F


def fade_type_name(n):
    return FADE_TYPES.get(n, "out")


def fade_type_number(name):
    for n, s in FADE_TYPES.items():
        if s == name:
            return n
    raise ValueError(f"unknown fade type {name!r}")


def parse_placement(ev, seq=None, offset=0):
    child = _u32(ev, 0x20)
    return Placement(seq, offset, ev[0], position_tick(ev), _u32(ev, 0x0c), _u32(ev, 0x10), _u16(ev, 0x14),
                     None if child == NONE else child // 4, _u32(ev, 0x28), _u32(ev, 0x2c) // 4,
                     parse_fades(ev) if ev[0] == AUDIO_PLACE else None, parse_settings(ev))


def _parse_row(raw):
    n = _u32(raw, 0x12)
    if n in (None, ROW_STUB) or len(raw) < 0x4c:
        return None
    link = _u32(raw, 0x58) if len(raw) >= 0x5c else NONE
    return Row(n + 1, raw[0x24], _u32(raw, 0x2c), raw[0x3c:0x4c].hex(), _u16(raw, 0x30), link, bool(raw[0x27] & 0x08))


def sequence_records(pd):
    """(index, record) for every qeSM, karT and qSvE of the arrange-type sequences, in file order.

    Sequences of other classes reuse the same indices, and a karT says class 0x17 whatever sequence
    it is in, so a row belongs to the qeSM it follows, not to the first one with its number."""
    ours = False
    for r in pd.records:
        if r.tag not in (b"qSvE", b"qeSM", b"karT") or len(r.raw) < 0x24:
            continue
        if r.tag == b"qeSM":
            ours = _u16(r.raw, 0x06) == SEQUENCE_CLASS
        if ours if r.tag == b"karT" else _u16(r.raw, 0x06) == SEQUENCE_CLASS:
            yield _u32(r.raw, 0x08) >> 18, r


def structure_errors(pd) -> list:
    """What breaks the rules every real project keeps (581 checked): a sequence's rows are numbered
    0, 1, 2..., each placement is on a row its own sequence has, and the sequence it plays exists.
    A list of messages, empty if all is well. Logic may refuse a file that breaks them."""
    graph, out = SequenceGraph(pd), []
    for i, s in sorted(graph.seqs.items()):
        if [r.number for r in s.rows] != list(range(1, len(s.rows) + 1)):
            out.append(f"sequence {i} ({s.name}): rows are not numbered in order")
        lost = sum(not 1 <= p.track <= len(s.rows) for p in s.placements)
        if lost:
            out.append(f"sequence {i} ({s.name}): {lost} placements on rows it does not have")
        gone = sum(p.status == SEQ_PLACE and p.child is not None and p.child not in graph.seqs for p in s.placements)
        if gone:
            out.append(f"sequence {i} ({s.name}): {gone} placements of sequences that do not exist")
    return out


class Sequence:
    """One sequence: `name`, `length_ticks`, `rows` [Row], `placements` [Placement]."""

    def __init__(self, index):
        self.index, self.name, self.length_ticks, self.rows, self.placements = index, "", None, [], []

    def on_row(self, number):
        return [p for p in self.placements if p.track == number]


class SequenceGraph:
    """Every sequence of a ProjectData, with roles resolved structurally."""

    def __init__(self, pd):
        self.seqs = {}
        for i, r in sequence_records(pd):
            s = self.seqs.get(i) or self.seqs.setdefault(i, Sequence(i))
            if r.tag == b"qSvE":
                s.placements += [parse_placement(ev, i, o) for o, ev in iter_placements(r.raw)]
            elif r.tag == b"karT":
                row = _parse_row(r.raw)
                if row:
                    s.rows.append(row)
            elif len(r.raw) > 0x36:
                n = _u16(r.raw, 0x34)
                s.name = s.name or r.raw[0x36:0x36 + n].split(b"\0", 1)[0].decode("latin-1", "replace")
                s.length_ticks = _u32(r.raw, 0x36 + n + (n & 1) + META_LENGTH)
        self.children = {p.child for s in self.seqs.values() for p in s.placements
                         if p.status == SEQ_PLACE and p.child is not None}

    @property
    def arrange(self):
        return self.seqs.get(ARRANGE) or Sequence(ARRANGE)

    def kind(self, p):
        """What a 0x20 placement is: 'take_folder' | 'automation' | 'folder' | 'region' (MIDI) |
        None (no such child). A take folder's lanes all play through the folder's own channel;
        a plain folder's rows are tracks with channels of their own."""
        s = self.seqs.get(p.child)
        if p.status != SEQ_PLACE or s is None:
            return None
        if s.name.startswith("*Automation"):
            return "automation"
        if not s.rows:
            return "region"
        if any(r.kind == ROW_COMP for r in s.rows) or all(r.channel == p.channel for r in s.rows):
            return "take_folder"
        return "folder"

    def arranged(self):
        """Every placement on an arrange track, with plain folders opened: a region inside one comes out
        at its song tick, on the arrange track that has its row's channel (else the folder's), and muted
        if the folder is. Take folders come out whole; see `takes`."""
        by_channel = {}
        for r in self.arrange.rows:
            by_channel.setdefault(r.channel, r.number)

        def walk(seq, base, muted, tracks, inside):
            for p in seq.placements:
                q = p._replace(track=tracks.get(p.track, p.track) if inside else p.track, tick=base + p.tick,
                               settings=p.settings._replace(muted=muted or p.settings.muted))
                if self.kind(p) == "folder" and p.child not in inside:
                    child = self.seqs[p.child]
                    yield from walk(child, q.tick, q.settings.muted,
                                    {r.number: by_channel.get(r.channel, q.track) for r in child.rows}, inside | {p.child})
                else:
                    yield q
        return walk(self.arrange, 0, False, {}, frozenset())

    def alternatives_container(self):
        """The sequence holding the INACTIVE track alternatives, or None if it has no rows.
        Nothing references it. Each row repeats the UUID of the arrange track it belongs to;
        rows of since-deleted tracks can remain, so a row without a track is not an error."""
        return next((s for _i, s in sorted(self.seqs.items())
                     if s.name == "Track Alternatives" and s.rows and s.index not in self.children), None)
