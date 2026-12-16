"""Read-only probe of an installer initrd: does its casper script understand ``iso-url=``?

An Ubuntu initrd is a concatenation of an uncompressed early cpio (microcode) and one
compressed main cpio (zstd, gzip, xz, bzip2 or lz4).  The probe walks that structure, finds
``scripts/casper`` and looks for ``iso-url=<glob>)`` / ``url=<glob>)`` branches of its command-line
``case`` (for example Ubuntu 24.04 uses ``iso-url=*.iso)``); the glob text is recorded so a caller
can check the value it is about to pass against it.

Nothing here writes files, runs the extracted script or needs a binary: gzip/xz/bzip2 come from
the standard library; zstd uses ``compression.zstd`` (Python 3.14+) or the ``zstandard`` module
when importable and otherwise a bundled pure-Python decoder (the runtime image is Python 3.12
without either); lz4 uses a small bundled decoder.  Input size, output size and wall time are
bounded.  Any failure is reported as ``unknown`` and callers must then keep the default ``url=``.

Run as ``python -I -m pxeye.services.initrd_probe <initrd>`` to get one JSON object on stdout
(``OSLibrary`` does this in a niced subprocess with a hard timeout).
"""

import bz2
import hashlib
import json
import lzma
import os
import re
import sys
import time
import zlib

MAX_INPUT = 768 * 1024**2
MAX_OUTPUT = 1536 * 1024**2
MAX_WINDOW = 256 * 1024**2
MAX_SCRIPT = 2 * 1024**2
DEFAULT_SECONDS = 600

# Bump when the detection rules change: stored results of another version are probed again.
PROBE_VERSION = 2

SUPPORTED, UNSUPPORTED, UNKNOWN = "supported", "unsupported", "unknown"
SCRIPT_SUFFIX = b"scripts/casper"
# The pattern list of a ``case`` arm, e.g. ``iso-url=*.iso)`` or ``url=*|iso-url=*.iso)``; anything
# after the closing parenthesis (a command on the same line) is ignored.  Comment lines are skipped
# and patterns that contain quotes or substitutions are not treated as plain globs.
_ARM_LINE = re.compile(rb"^((?:[^\s|()]+\|)*[^\s|()]+)\)")


class ProbeError(Exception):
    """The initrd cannot be read with the bounded, supported decoders."""


# ---- casper script ---------------------------------------------------------------------------
def inspect_script(body):
    """``(iso_url_globs, url_globs)``: the shell globs after ``iso-url=`` / ``url=`` in case arms."""
    iso_globs, url_globs = [], []
    for line in body.splitlines():
        text = line.strip()
        if not text or text.startswith(b"#"):
            continue
        arm = _ARM_LINE.match(text)
        if not arm:
            continue
        for pattern in arm.group(1).split(b"|"):
            if b'"' in pattern or b"'" in pattern or b"$" in pattern or b"`" in pattern:
                continue
            if pattern.startswith(b"iso-url="):
                target = iso_globs
            elif pattern.startswith(b"url="):
                target = url_globs
            else:
                continue
            glob = pattern.split(b"=", 1)[1].decode("utf-8", "replace")
            if glob and glob not in target:
                target.append(glob)
    return iso_globs, url_globs


# ---- zstd (RFC 8878), streaming, pure Python -----------------------------------------------------
_LL_BASE = [*range(16), 16, 18, 20, 22, 24, 28, 32, 40, 48, 64, 128, 256, 512, 1024, 2048, 4096,
            8192, 16384, 32768, 65536]
_LL_BITS = [0] * 16 + [1, 1, 1, 1, 2, 2, 3, 3, 4, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]
_ML_BASE = [*range(3, 35), 35, 37, 39, 41, 43, 47, 51, 59, 67, 83, 99, 131, 259, 515, 1027, 2051,
            4099, 8195, 16387, 32771, 65539]
_ML_BITS = [0] * 32 + [1, 1, 1, 1, 2, 2, 3, 3, 4, 4, 5, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16]
_LL_DEFAULT = (6, [4, 3, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2, 2, 3, 2,
                   1, 1, 1, 1, 1, -1, -1, -1, -1])
_ML_DEFAULT = (6, [1, 4, 3, 2, 2, 2, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1,
                   1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, -1, -1, -1, -1, -1,
                   -1, -1])
_OF_DEFAULT = (5, [1, 1, 1, 1, 1, 1, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, -1, -1,
                   -1, -1, -1])


class _Bits:
    """Backward bit reader of the zstd FSE/Huffman streams (zero-fills past the start)."""

    __slots__ = ("d", "idx", "acc", "n", "over")

    def __init__(self, data):
        if not data or data[-1] == 0:
            raise ProbeError("zstd bitstream without end mark")
        last = data[-1]
        h = last.bit_length() - 1
        self.d, self.idx, self.acc, self.n, self.over = data, len(data) - 2, last & ((1 << h) - 1), h, 0

    def read(self, k):
        if k == 0:
            return 0
        n = self.n
        if n < k:
            idx = self.idx
            if idx >= 0:
                take = idx + 1 if idx < 7 else 8
                self.acc = (self.acc << (8 * take)) | int.from_bytes(self.d[idx - take + 1 : idx + 1], "little")
                n += 8 * take
                self.idx = idx - take
            if n < k:
                self.acc <<= k - n
                self.over += k - n
                n = k
        n -= k
        value = (self.acc >> n) & ((1 << k) - 1)
        self.acc &= (1 << n) - 1
        self.n = n
        return value


def _fse_counts(data, pos, max_symbol, max_log):
    seg = bytes(data[pos : pos + 160])
    v, bp = int.from_bytes(seg, "little"), 0

    def rd(n):
        nonlocal bp
        r = (v >> bp) & ((1 << n) - 1)
        bp += n
        return r

    log = rd(4) + 5
    if log > max_log:
        raise ProbeError("zstd FSE accuracy too large")
    remaining, threshold, nbits, counts, prev0 = (1 << log) + 1, 1 << log, log + 1, [], False
    while remaining > 1:
        if len(counts) > max_symbol:
            raise ProbeError("zstd FSE symbol overflow")
        if prev0:
            rep = rd(2)
            run = rep
            while rep == 3:
                rep = rd(2)
                run += rep
            counts.extend([0] * run)
            prev0 = False
            continue
        mx = (2 * threshold - 1) - remaining
        low = (v >> bp) & (threshold - 1)
        if low < mx:
            c, bp = low, bp + nbits - 1
        else:
            c = (v >> bp) & (2 * threshold - 1)
            if c >= threshold:
                c -= mx
            bp += nbits
        c -= 1
        remaining -= -c if c < 0 else c
        counts.append(c)
        prev0 = c == 0
        while remaining < threshold:
            nbits -= 1
            threshold >>= 1
        if bp > len(seg) * 8:
            raise ProbeError("zstd FSE header truncated")
    if len(counts) > max_symbol + 1:
        raise ProbeError("zstd FSE symbol overflow")
    return log, counts, pos + (bp + 7) // 8


def _fse_table(log, counts):
    size = 1 << log
    sym, nxt, high = [0] * size, [0] * len(counts), size - 1
    for s, p in enumerate(counts):
        if p == -1:
            sym[high] = s
            high -= 1
            nxt[s] = 1
        else:
            nxt[s] = p
    step, mask, position = (size >> 1) + (size >> 3) + 3, size - 1, 0
    for s, p in enumerate(counts):
        for _ in range(p if p > 0 else 0):
            sym[position] = s
            position = (position + step) & mask
            while position > high:
                position = (position + step) & mask
    nb, base = [0] * size, [0] * size
    for i in range(size):
        s = sym[i]
        n = nxt[s]
        nxt[s] = n + 1
        bits = log - (n.bit_length() - 1)
        nb[i], base[i] = bits, (n << bits) - size
    return log, sym, nb, base


def _huf_table(weights):
    total = sum(1 << (w - 1) for w in weights if w)
    if not total:
        raise ProbeError("zstd empty Huffman tree")
    maxbits = total.bit_length()
    rest = (1 << maxbits) - total
    if rest & (rest - 1) or maxbits > 12:
        raise ProbeError("zstd invalid Huffman tree")
    weights = list(weights) + [rest.bit_length()]
    start, nextstart = [0] * (maxbits + 2), 0
    for w in range(1, maxbits + 1):
        start[w] = nextstart
        nextstart += sum(1 for x in weights if x == w) << (w - 1)
    table = [0] * (1 << maxbits)
    for sym, w in enumerate(weights):
        if w:
            span = 1 << (w - 1)
            table[start[w] : start[w] + span] = [sym | ((maxbits + 1 - w) << 8)] * span
            start[w] += span
    return maxbits, table


def _huf_stream(data, table, maxbits, count):
    if not data or data[-1] == 0:
        raise ProbeError("zstd Huffman stream without end mark")
    last = data[-1]
    h = last.bit_length() - 1
    acc, n, idx = last & ((1 << h) - 1), h, len(data) - 2
    out, mask = bytearray(count), (1 << maxbits) - 1
    for i in range(count):
        if n < maxbits:
            if idx >= 0:
                take = idx + 1 if idx < 7 else 8
                acc = ((acc & ((1 << n) - 1)) << (8 * take)) | int.from_bytes(data[idx - take + 1 : idx + 1], "little")
                n += 8 * take
                idx -= take
            if n < maxbits:
                acc <<= maxbits - n
                n = maxbits
        e = table[(acc >> (n - maxbits)) & mask]
        n -= e >> 8
        out[i] = e & 255
    return out


def _huf_weights(data, pos):
    header = data[pos]
    pos += 1
    if header >= 128:
        count = header - 127
        raw = data[pos : pos + (count + 1) // 2]
        if len(raw) < (count + 1) // 2:
            raise ProbeError("zstd Huffman header truncated")
        weights = []
        for byte in raw:
            weights += [byte >> 4, byte & 15]
        return weights[:count], pos + len(raw)
    seg = bytes(data[pos : pos + header])
    if len(seg) < header:
        raise ProbeError("zstd Huffman header truncated")
    log, counts, used = _fse_counts(seg, 0, 255, 6)
    log, sym, nb, base = _fse_table(log, counts)
    bits = _Bits(seg[used:])
    s1, s2, weights = bits.read(log), bits.read(log), []
    while True:
        weights.append(sym[s1])
        s1 = base[s1] + bits.read(nb[s1])
        if bits.over:
            weights.append(sym[s2])
            break
        weights.append(sym[s2])
        s2 = base[s2] + bits.read(nb[s2])
        if bits.over:
            weights.append(sym[s1])
            break
        if len(weights) > 255:
            raise ProbeError("zstd Huffman weights overflow")
    return weights, pos + header


class _ZstdFrames:
    def __init__(self):
        self.huf = None
        self.fse = {}
        self.rep = [1, 4, 8]

    def block(self, data, hist):
        pos = 0
        lits, pos = self.literals(data, pos)
        self.sequences(data, pos, lits, hist)

    def literals(self, data, pos):
        b0 = data[pos]
        kind, fmt = b0 & 3, (b0 >> 2) & 3
        if kind < 2:
            if fmt in (0, 2):
                size, pos = b0 >> 3, pos + 1
            elif fmt == 1:
                size, pos = (b0 | (data[pos + 1] << 8)) >> 4, pos + 2
            else:
                size, pos = (b0 | (data[pos + 1] << 8) | (data[pos + 2] << 16)) >> 4, pos + 3
            if kind == 0:
                return bytes(data[pos : pos + size]), pos + size
            return bytes(data[pos : pos + 1]) * size, pos + 1
        if fmt <= 1:
            word, pos0 = b0 | (data[pos + 1] << 8) | (data[pos + 2] << 16), 3
            regen, comp, streams = (word >> 4) & 0x3FF, (word >> 14) & 0x3FF, 1 if fmt == 0 else 4
        elif fmt == 2:
            word, pos0 = int.from_bytes(data[pos : pos + 4], "little"), 4
            regen, comp, streams = (word >> 4) & 0x3FFF, (word >> 18) & 0x3FFF, 4
        else:
            word, pos0 = int.from_bytes(data[pos : pos + 5], "little"), 5
            regen, comp, streams = (word >> 4) & 0x3FFFF, (word >> 22) & 0x3FFFF, 4
        pos += pos0
        end = pos + comp
        if kind == 2:
            weights, pos = _huf_weights(data, pos)
            self.huf = _huf_table(weights)
        elif self.huf is None:
            raise ProbeError("zstd treeless literals without a tree")
        maxbits, table = self.huf
        body = bytes(data[pos:end])
        if streams == 1:
            return bytes(_huf_stream(body, table, maxbits, regen)), end
        sizes = [int.from_bytes(body[i * 2 : i * 2 + 2], "little") for i in range(3)]
        sizes.append(len(body) - 6 - sum(sizes))
        per, out, at = (regen + 3) // 4, bytearray(), 6
        for i, size in enumerate(sizes):
            count = per if i < 3 else regen - 3 * per
            if size < 0 or count < 0:
                raise ProbeError("zstd bad literal streams")
            out += _huf_stream(body[at : at + size], table, maxbits, count)
            at += size
        return bytes(out), end

    def table_for(self, name, mode, data, pos, default, max_symbol, max_log):
        if mode == 0:
            self.fse[name] = _fse_table(*default)
        elif mode == 1:
            symbol = data[pos]
            pos += 1
            self.fse[name] = (0, [symbol], [0], [0])
        elif mode == 2:
            log, counts, pos = _fse_counts(data, pos, max_symbol, max_log)
            self.fse[name] = _fse_table(log, counts)
        elif name not in self.fse:
            raise ProbeError("zstd repeat table without previous table")
        return pos

    def sequences(self, data, pos, lits, hist):
        b0 = data[pos]
        if b0 == 0:
            hist += lits
            return
        if b0 < 128:
            nseq, pos = b0, pos + 1
        elif b0 < 255:
            nseq, pos = ((b0 - 128) << 8) + data[pos + 1], pos + 2
        else:
            nseq, pos = data[pos + 1] + (data[pos + 2] << 8) + 0x7F00, pos + 3
        modes = data[pos]
        pos += 1
        pos = self.table_for("ll", modes >> 6, data, pos, _LL_DEFAULT, 35, 9)
        pos = self.table_for("of", (modes >> 4) & 3, data, pos, _OF_DEFAULT, 31, 8)
        pos = self.table_for("ml", (modes >> 2) & 3, data, pos, _ML_DEFAULT, 52, 9)
        bits = _Bits(bytes(data[pos:]))
        (lg_l, ll_sym, ll_nb, ll_base), (lg_o, of_sym, of_nb, of_base), (lg_m, ml_sym, ml_nb, ml_base) = (
            self.fse["ll"], self.fse["of"], self.fse["ml"],
        )
        read = bits.read
        s_ll, s_of, s_ml = read(lg_l), read(lg_o), read(lg_m)
        r0, r1, r2 = self.rep
        li, size = 0, len(lits)
        for i in range(nseq):
            of_code, ml_code, ll_code = of_sym[s_of], ml_sym[s_ml], ll_sym[s_ll]
            if of_code > 31:
                raise ProbeError("zstd offset code too large")
            value = (1 << of_code) + read(of_code)
            match = _ML_BASE[ml_code] + read(_ML_BITS[ml_code])
            ll = _LL_BASE[ll_code] + read(_LL_BITS[ll_code])
            if i + 1 < nseq:
                s_ll = ll_base[s_ll] + read(ll_nb[s_ll])
                s_ml = ml_base[s_ml] + read(ml_nb[s_ml])
                s_of = of_base[s_of] + read(of_nb[s_of])
            if value > 3:
                offset, r2, r1, r0 = value - 3, r1, r0, value - 3
            else:
                idx = value - 1 + (1 if ll == 0 else 0)
                if idx == 0:
                    offset = r0
                elif idx == 1:
                    offset, r1, r0 = r1, r0, r1
                elif idx == 2:
                    offset, r2, r1, r0 = r2, r1, r0, r2
                else:
                    offset = r0 - 1
                    r2, r1, r0 = r1, r0, offset
            if ll:
                hist += lits[li : li + ll]
                li += ll
            if offset <= 0 or offset > len(hist):
                raise ProbeError("zstd offset outside window")
            start = len(hist) - offset
            if offset >= match:
                hist += hist[start : start + match]
            else:
                hist += (bytes(hist[start:]) * (match // offset + 1))[:match]
        self.rep = [r0, r1, r2]
        if li > size:
            raise ProbeError("zstd literal overrun")
        hist += lits[li:]


def zstd_pure_chunks(data):
    """Yield decoded chunks of consecutive zstd frames (pure Python, bounded memory)."""
    mv, pos = memoryview(data), 0
    while pos + 4 <= len(mv):
        magic = int.from_bytes(mv[pos : pos + 4], "little")
        if 0x184D2A50 <= magic <= 0x184D2A5F:
            pos += 8 + int.from_bytes(mv[pos + 4 : pos + 8], "little")
            continue
        if magic != 0xFD2FB528:
            return
        pos += 4
        fhd = mv[pos]
        pos += 1
        single, dict_flag = (fhd >> 5) & 1, fhd & 3
        if dict_flag:
            raise ProbeError("zstd dictionaries are not supported")
        window = 0
        if not single:
            wd = mv[pos]
            pos += 1
            window = (1 << (10 + (wd >> 3))) + ((1 << (10 + (wd >> 3))) >> 3) * (wd & 7)
        fcs_size = {0: 1 if single else 0, 1: 2, 2: 4, 3: 8}[fhd >> 6]
        if fcs_size:
            content = int.from_bytes(mv[pos : pos + fcs_size], "little") + (256 if fhd >> 6 == 1 else 0)
            pos += fcs_size
            if single:
                window = content
        if window > MAX_WINDOW:
            raise ProbeError("zstd window too large")
        keep = max(window, 1 << 17)
        state, hist, last = _ZstdFrames(), bytearray(), False
        while not last:
            head = int.from_bytes(mv[pos : pos + 3], "little")
            pos += 3
            last, kind, size = head & 1, (head >> 1) & 3, head >> 3
            if kind == 0:
                hist += mv[pos : pos + size]
                pos += size
            elif kind == 1:
                hist += bytes(mv[pos : pos + 1]) * size
                pos += 1
            elif kind == 2:
                state.block(mv[pos : pos + size], hist)
                pos += size
            else:
                raise ProbeError("zstd reserved block type")
            if pos > len(mv):
                raise ProbeError("zstd frame truncated")
            if len(hist) - keep > (1 << 22):
                cut = len(hist) - keep
                yield bytes(hist[:cut])
                del hist[:cut]
        if fhd & 4:
            pos += 4
        if hist:
            yield bytes(hist)


def _zstd_chunks(mv):
    """Prefer an installed zstd implementation; the bundled decoder is the fallback."""
    try:
        from compression import zstd  # Python 3.14+

        decompressor = zstd.ZstdDecompressor
    except ImportError:
        try:
            import zstandard

            decompressor = None
        except ImportError:
            zstandard = None
            decompressor = None
    if decompressor is not None:
        yield from _native_zstd(decompressor, mv)
        return
    if zstandard is not None:
        reader = zstandard.ZstdDecompressor().stream_reader(bytes(mv), read_across_frames=True)
        while True:
            block = reader.read(1 << 20)
            if not block:
                return
            yield block
    yield from zstd_pure_chunks(mv)


def _native_zstd(factory, mv):
    d, i, step = factory(), 0, 1 << 18
    while i < len(mv):
        piece = bytes(mv[i : i + step])
        i += len(piece)
        while True:
            out = d.decompress(piece)
            if out:
                yield out
            if d.eof:
                rest = d.unused_data
                d = factory()
                if rest.strip(b"\0"):
                    piece = rest
                    continue
            break


# ---- lz4 ------------------------------------------------------------------------------------------
def _lz4_block(src, hist):
    """Append one decoded LZ4 block to ``hist`` (which also serves as the match window)."""
    i, n = 0, len(src)
    while i < n:
        token = src[i]
        i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = src[i]
                i += 1
                lit += b
                if b != 255:
                    break
        hist += src[i : i + lit]
        i += lit
        if i >= n:
            return
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        match = token & 15
        if match == 15:
            while True:
                b = src[i]
                i += 1
                match += b
                if b != 255:
                    break
        match += 4
        if offset == 0 or offset > len(hist):
            raise ProbeError("lz4 offset outside window")
        start = len(hist) - offset
        if offset >= match:
            hist += hist[start : start + match]
        else:
            hist += (bytes(hist[start:]) * (match // offset + 1))[:match]


def lz4_chunks(data):
    mv, pos = memoryview(data), 0
    while pos + 4 <= len(mv):
        magic = int.from_bytes(mv[pos : pos + 4], "little")
        if magic == 0x184C2102:  # legacy frame: independent blocks of up to 8 MiB
            pos += 4
            while pos + 4 <= len(mv):
                size = int.from_bytes(mv[pos : pos + 4], "little")
                if size in (0x184C2102, 0x184D2204) or size == 0:
                    break
                hist = bytearray()
                _lz4_block(bytes(mv[pos + 4 : pos + 4 + size]), hist)
                pos += 4 + size
                yield bytes(hist)
            continue
        if magic != 0x184D2204:
            return
        flg = mv[pos + 4]
        pos += 6
        if flg >> 6 != 1:
            raise ProbeError("unsupported lz4 frame version")
        independent, block_sum, has_size, content_sum, has_dict = (
            (flg >> 5) & 1, (flg >> 4) & 1, (flg >> 3) & 1, (flg >> 2) & 1, flg & 1,
        )
        pos += (8 if has_size else 0) + (4 if has_dict else 0) + 1
        hist = bytearray()
        while True:
            word = int.from_bytes(mv[pos : pos + 4], "little")
            pos += 4
            if word == 0:
                break
            raw, size = word >> 31, word & 0x7FFFFFFF
            body = bytes(mv[pos : pos + size])
            pos += size + (4 if block_sum else 0)
            before = len(hist)
            if raw:
                hist += body
            else:
                _lz4_block(body, hist)
            yield bytes(hist[before:])
            if independent:
                del hist[:]
            elif len(hist) > (1 << 17):
                del hist[: len(hist) - (1 << 16)]
        if content_sum:
            pos += 4


# ---- stdlib codecs ----------------------------------------------------------------------------------
def _stdlib_chunks(factory, mv):
    d, i, step = factory(), 0, 1 << 18
    while i < len(mv):
        piece = bytes(mv[i : i + step])
        i += len(piece)
        while True:
            out = d.decompress(piece)
            if out:
                yield out
            if d.eof:
                rest = d.unused_data
                d = factory()
                if rest.strip(b"\0"):
                    piece = rest
                    continue
                return
            break


CODECS = (
    (b"\x28\xb5\x2f\xfd", "zstd", _zstd_chunks),
    (b"\x1f\x8b", "gzip", lambda mv: _stdlib_chunks(lambda: zlib.decompressobj(31), mv)),
    (b"\xfd7zXZ\x00", "xz", lambda mv: _stdlib_chunks(lzma.LZMADecompressor, mv)),
    (b"BZh", "bzip2", lambda mv: _stdlib_chunks(bz2.BZ2Decompressor, mv)),
    (b"\x04\x22\x4d\x18", "lz4", lambda mv: lz4_chunks(mv)),
    (b"\x02\x21\x4c\x18", "lz4", lambda mv: lz4_chunks(mv)),
)


# ---- cpio ---------------------------------------------------------------------------------------------
class _Reader:
    def __init__(self, chunks, deadline):
        self.it, self.buf, self.eof, self.total, self.deadline = iter(chunks), bytearray(), False, 0, deadline

    def fill(self, n):
        while len(self.buf) < n and not self.eof:
            try:
                chunk = next(self.it)
            except StopIteration:
                self.eof = True
                break
            self.buf += chunk
            self.total += len(chunk)
            if self.total > MAX_OUTPUT:
                raise ProbeError("decompressed output over the limit")
            if time.monotonic() > self.deadline:
                raise ProbeError("time limit reached")

    def peek(self, n):
        self.fill(n)
        return bytes(self.buf[:n])

    def read(self, n):
        self.fill(n)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def skip(self, n):
        while n > 0:
            if not self.buf:
                self.fill(1)
                if not self.buf:
                    return
            k = min(n, len(self.buf))
            del self.buf[:k]
            n -= k


def _entry(head):
    head = bytes(head)
    if head[:6] not in (b"070701", b"070702"):
        raise ProbeError("not a newc cpio archive")
    return int(head[94:102], 16), int(head[54:62], 16), int(head[14:22], 16)


def _scan_stream(reader, found):
    """Walk cpio archives in a decompressed stream; ``found['body']`` is set when located."""
    while True:
        while reader.peek(1) == b"\0":
            reader.skip(1)
        if not reader.peek(6):
            return
        while True:
            head = reader.read(110)
            if len(head) < 110:
                raise ProbeError("cpio truncated")
            name_size, size, mode = _entry(head)
            name = reader.read(name_size)[:-1]
            reader.skip((-(110 + name_size)) % 4)
            if name == b"TRAILER!!!":
                break
            if name.endswith(SCRIPT_SUFFIX) and (name == SCRIPT_SUFFIX or name[-len(SCRIPT_SUFFIX) - 1 : -len(SCRIPT_SUFFIX)] == b"/") and (mode & 0o170000) == 0o100000:
                if size > MAX_SCRIPT:
                    raise ProbeError("casper script unexpectedly large")
                found["path"], found["body"] = name.decode("utf-8", "replace"), reader.read(size)
                return
            reader.skip(size + (-size) % 4)


def _scan_raw(data, pos, found):
    """Walk an uncompressed cpio archive in ``data``; return the offset after its trailer."""
    while True:
        head = data[pos : pos + 110]
        if len(head) < 110:
            raise ProbeError("cpio truncated")
        name_size, size, mode = _entry(head)
        name = bytes(data[pos + 110 : pos + 110 + name_size])[:-1]
        pos = (pos + 110 + name_size + 3) & ~3
        if name == b"TRAILER!!!":
            return pos
        if name.endswith(SCRIPT_SUFFIX) and (name == SCRIPT_SUFFIX or name[-len(SCRIPT_SUFFIX) - 1 : -len(SCRIPT_SUFFIX)] == b"/") and (mode & 0o170000) == 0o100000:
            found["path"], found["body"] = name.decode("utf-8", "replace"), bytes(data[pos : pos + size])
            return pos
        pos = (pos + size + 3) & ~3


def probe_file(path, seconds=DEFAULT_SECONDS):
    """Return the capability record for ``path`` (never raises for an unreadable initrd)."""
    started = time.monotonic()
    deadline = started + seconds
    record = {"iso_url": UNKNOWN, "method": "casper-script", "segments": [], "probe_version": PROBE_VERSION}
    try:
        size = os.path.getsize(path)
        if size > MAX_INPUT:
            raise ProbeError("initrd over the size limit")
        with open(path, "rb") as stream:
            data = stream.read()
        record["initrd_size"] = size
        mv, pos, found = memoryview(data), 0, {}
        while pos < len(mv) and "body" not in found:
            while pos < len(mv) and mv[pos] == 0:
                pos += 1
            if pos >= len(mv):
                break
            head = bytes(mv[pos : pos + 6])
            if head in (b"070701", b"070702"):
                record["segments"].append("cpio")
                pos = _scan_raw(mv, pos, found)
                continue
            codec = next((c for c in CODECS if head.startswith(c[0])), None)
            if codec is None:
                raise ProbeError("unrecognised initrd segment")
            record["segments"].append(codec[1])
            _scan_stream(_Reader(codec[2](mv[pos:]), deadline), found)
            break  # a compressed segment extends to the end of the file
        if "body" not in found:
            record.update(iso_url=UNKNOWN, reason="未在 initrd 中找到 scripts/casper（可能不是 casper 安装介质）")
        else:
            iso_globs, url_globs = inspect_script(found["body"])
            record.update(
                script_path=found["path"],
                script_sha256=hashlib.sha256(found["body"]).hexdigest(),
                iso_url_arm=bool(iso_globs),
                url_arm=bool(url_globs),
                iso_url_globs=iso_globs,
                url_globs=url_globs,
            )
            if iso_globs:
                record.update(iso_url=SUPPORTED, reason="casper 脚本含 iso-url=%s) 分支" % "|".join(iso_globs))
            elif url_globs:
                record.update(iso_url=UNSUPPORTED, reason="casper 脚本只有 url=%s) 分支，没有 iso-url= 分支" % "|".join(url_globs))
            else:
                record.update(iso_url=UNKNOWN, reason="casper 脚本中未识别到 url 相关分支")
    except (ProbeError, ValueError, IndexError, KeyError, OSError, EOFError, zlib.error, lzma.LZMAError, MemoryError) as error:
        record.update(iso_url=UNKNOWN, reason="initrd 无法解析：" + str(error)[:120])
    except Exception as error:  # a decoder bug must degrade to "unknown", never break the caller
        record.update(iso_url=UNKNOWN, reason="initrd 探测异常：" + type(error).__name__)
    record["seconds"] = round(time.monotonic() - started, 1)
    return record


def main():
    if len(sys.argv) != 2:
        print(json.dumps({"iso_url": UNKNOWN, "reason": "usage"}))
        return 2
    try:
        os.nice(10)
    except (OSError, AttributeError):
        pass
    print(json.dumps(probe_file(sys.argv[1])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
