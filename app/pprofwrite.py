"""Stream a minimal, legal pprof Profile encoding (target - baseline).

The exported profile contains exactly the supported subset:
  * one sample_type (the session-locked type/unit),
  * one Sample per normalized folded stack whose net value != 0,
  * one Location per distinct frame identity ``(name, file, line)``, each
    carrying a single ordered Line, shared by every stack containing it,
  * one Function per distinct ``(name, file)``,
  * a string table whose first entry is "" and only referenced strings.

A Sample's ``location_id`` list is the exact leaf->root ordered chain of
frame locations; repeated ids preserve recursive / repeated inline frames
(e.g. 500 layers of ``descend:180`` become the same location id repeated
500 times).  Re-import therefore reconstructs the identical frame
sequence, line numbers and net value.

Why the previous layout blew up: it emitted one Location *per stack* with
the whole 502-line chain duplicated inside it.  For 10 000 stacks that
serialized to ~33.6 MiB uncompressed — past the parser's 32 MiB cap, so
the re-imported export failed with DECOMPRESS_TOO_LARGE.  The shared
frame-location encoding cuts the same scenario to a few MiB while staying
a conventional pprof wire layout.

Serialization is incremental: each Sample payload is accumulated in one
small bytearray and table records are written as they are built, so export
memory stays flat even for very deep chains.
"""

from __future__ import annotations

import gzip
from typing import BinaryIO

from .engine import DiffSnapshot
from .pprofio import decode_varints, encode_varint

INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1


def _tag(field_no: int, wire: int) -> bytes:
    return encode_varint((field_no << 3) | wire)


def _varint_field(field_no: int, value: int) -> bytes:
    return _tag(field_no, 0) + encode_varint(value)


def _msg_field(field_no: int, payload: bytes) -> bytes:
    return _tag(field_no, 2) + encode_varint(len(payload)) + payload


def _append_varint(buf: bytearray, value: int) -> None:
    """Append a protobuf varint directly (no per-value bytes allocation)."""
    if value < 0:
        value &= (1 << 64) - 1
    while value >= 0x80:
        buf.append((value & 0x7F) | 0x80)
        value >>= 7
    buf.append(value)


class _StringTable:
    def __init__(self):
        self.strings: list[str] = [""]
        self.index: dict[str, int] = {"": 0}

    def intern(self, s: str) -> int:
        idx = self.index.get(s)
        if idx is None and s not in self.index:
            idx = len(self.strings)
            self.index[s] = idx
            self.strings.append(s)
        return self.index[s]


def write_profile_raw(snap: DiffSnapshot, out: BinaryIO) -> None:
    """Write the uncompressed Profile protobuf to ``out`` incrementally."""
    if snap.metric is None:
        raise ValueError("快照没有锁定样本类型，无法导出")

    st = _StringTable()
    type_idx = st.intern(snap.metric["type"])
    unit_idx = st.intern(snap.metric["unit"])

    # 1) sample_type { type=idx, unit=idx }
    vt = _varint_field(1, type_idx) + _varint_field(2, unit_idx)
    out.write(_msg_field(1, vt))

    frame_table = snap.frame_table

    # Output tables are deduplicated by their normalized identity.  Output
    # ids are 1-based (id 0 is illegal in this workbench's validator).
    func_id_by_key: dict[tuple[str, str], int] = {}
    func_records: list[tuple[int, int, int]] = []  # (out fid, name idx, file idx)
    loc_id_by_frame: dict[tuple[str, str, int], int] = {}
    loc_records: list[tuple[int, int, int]] = []  # (out lid, out fid, line)

    def intern_function(name: str, fname: str) -> int:
        key = (name, fname)
        fid = func_id_by_key.get(key)
        if fid is None:
            fid = len(func_records) + 1
            func_id_by_key[key] = fid
            func_records.append((fid, st.intern(name), st.intern(fname)))
        return fid

    def intern_location(name: str, fname: str, line: int) -> int:
        frame_key = (name, fname, line)
        lid = loc_id_by_frame.get(frame_key)
        if lid is None:
            fid = intern_function(name, fname)
            lid = len(loc_records) + 1
            loc_id_by_frame[frame_key] = lid
            loc_records.append((lid, fid, line))
        return lid

    # 2) samples { location_id=[chain of shared frame locs...], value=[net] }.
    #    Location/function ids are assigned while walking the chains; the
    #    matching table records are emitted afterwards (protobuf fields are
    #    order-independent and the importer does two streaming passes).
    for es in snap.export_stacks:
        if not (INT64_MIN <= es.value <= INT64_MAX):
            raise ValueError(
                f"导出差值 {es.value} 超出 int64 范围，无法编码为合法 pprof 值")
        # Accumulate the whole Sample payload in one bytearray so a
        # 502-frame chain costs one small buffer instead of hundreds of
        # transient field bytes objects.
        payload = bytearray()
        for frame_fid in decode_varints(es.key):
            try:
                name, fname, line = frame_table[frame_fid]
            except IndexError as exc:  # pragma: no cover - internal invariant
                raise ValueError(
                    f"导出栈键引用了不存在的帧 id={frame_fid}") from exc
            lid = intern_location(name, fname, line)
            # field 1 (location_id), wire type 0 — unpacked repeated
            # varint, accepted by every conforming protobuf reader and
            # handled directly by this parser's hot Sample path.
            payload.append(0x08)
            _append_varint(payload, lid)
        # field 2 (value), wire type 0.
        payload.append(0x10)
        _append_varint(payload, es.value)
        out.write(_msg_field(2, bytes(payload)))

    # 4) locations { id, line[] { function_id, line } } — one Line each.
    for lid, fid, line in loc_records:
        line_payload = _varint_field(1, fid) + _varint_field(2, line)
        loc_payload = _varint_field(1, lid) + _msg_field(4, line_payload)
        out.write(_msg_field(4, loc_payload))

    # 5) functions { id, name, filename }
    for fid, name_idx, file_idx in func_records:
        fn_payload = (_varint_field(1, fid)
                      + _varint_field(2, name_idx)
                      + _varint_field(4, file_idx))
        out.write(_msg_field(5, fn_payload))

    # 6) string_table (first entry is the mandatory empty string)
    for s in st.strings:
        out.write(_msg_field(6, s.encode("utf-8")))


def write_diff_gzip(snap: DiffSnapshot, out: BinaryIO,
                    compresslevel: int = 6) -> None:
    """Stream a gzip-compressed minimal diff Profile to ``out``."""
    gz = gzip.GzipFile(filename="", mode="wb", fileobj=out,
                       compresslevel=compresslevel, mtime=0)
    try:
        write_profile_raw(snap, gz)
        gz.flush()
    finally:
        gz.close()
