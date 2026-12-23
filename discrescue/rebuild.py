"""Rebuild CD sectors (Mode 1) from saved raw reads.

A record is one raw read: 2352 bytes of sector + 294 bytes of the drive's error flags (C2).

Stage A: take the most common value of every byte, then use the sector's own P/Q parity to correct it,
         changing bytes only to values that were actually seen in some read.
Stage B: treat the least trustworthy bytes (flagged by the drive, or with a split vote) as unknown and
         solve them from the parity equations (erasure decoding), on single reads and on the vote.

A sector is accepted only when it proves itself: every P/Q parity word checks, the 32-bit checksum (EDC)
passes and the address in its header is the sector's own. Nothing unproven is ever returned.
"""
import collections, itertools, struct

REC = 2646          # one saved read: 2352 sector bytes + 294 flag bytes
DATA = slice(16, 2064)   # the 2048 bytes of user data inside a Mode 1 sector

# ---- stage A: vote and parity ----
T = []
for i in range(256):
    c = i
    for _ in range(8): c = (c >> 1) ^ 0xD8018001 if c & 1 else c >> 1
    T.append(c)
def edc(b):
    c = 0
    for x in b: c = T[(c ^ x) & 255] ^ (c >> 8)
    return c
def edc_ok(s): return edc(bytes(s[:2064])) == struct.unpack('<I', bytes(s[2064:2068]))[0]
EXP = [0]*512; LOG = [0]*256; x = 1
for i in range(255):
    EXP[i] = EXP[i+255] = x; LOG[x] = i; x <<= 1
    if x & 256: x ^= 0x11D
def cw_p(m):
    base = (m >> 1)*2 + (m & 1); r = [(base + i*86) % 2236 for i in range(24)]
    return [12+a for a in r] + [0x81C + m, 0x81C + m + 86]
def cw_q(m):
    base = (m >> 1)*86 + (m & 1); r = [(base + i*88) % 2236 for i in range(43)]
    return [12+a for a in r] + [0x8C8 + m, 0x8C8 + m + 52]
CWS = [cw_p(m) for m in range(86)] + [cw_q(m) for m in range(52)]
def mul(a, k): return EXP[(LOG[a]+k) % 255] if a else 0
def syn(s, cw):
    n = len(cw); a = 0; b = 0
    for i, ix in enumerate(cw):
        v = s[ix]; a ^= v
        if v: b ^= EXP[(LOG[v] + (n-1-i)) % 255]
    return a, b
def solve2(a, b, n, i, j):
    pi = n-1-i; pj = n-1-j; d = EXP[pi] ^ EXP[pj]
    t = b ^ mul(a, pj)
    ei = EXP[(LOG[t] - LOG[d] + 255) % 255] if t else 0
    return ei, a ^ ei
def stats(recs):
    cand = []; s = bytearray(2352)
    for i in range(2352):
        c = collections.Counter(); by = i >> 3; bit = 7 - (i & 7)
        for r in recs:
            c[r[i]] += 1 if (r[2352 + by] >> bit & 1) else 8
        m = c.most_common(); s[i] = m[0][0]
        cand.append({v for v, _ in m})
    return s, cand
def decode(s, cand, rounds=40):
    locked = set(); apply = 0
    for _ in range(rounds):
        ch = 0
        for cw in CWS:
            a, b = syn(s, cw)
            if not a and not b:
                locked.update(cw); continue
        for cw in CWS:
            a, b = syn(s, cw); n = len(cw)
            if not a and not b: continue
            free = [i for i in range(n) if cw[i] not in locked and len(cand[cw[i]]) > 1]
            sols = []
            # one byte
            if a and b:
                k = (LOG[b] - LOG[a]) % 255
                if k < n and (s[cw[n-1-k]] ^ a) in cand[cw[n-1-k]] and cw[n-1-k] not in locked:
                    sols.append([(n-1-k, a)])
            if not sols:
                for i, j in itertools.combinations(free, 2):
                    ei, ej = solve2(a, b, n, i, j)
                    if ei and ej and (s[cw[i]] ^ ei) in cand[cw[i]] and (s[cw[j]] ^ ej) in cand[cw[j]]:
                        sols.append([(i, ei), (j, ej)])
            if not sols and len(free) <= 14:
                for i, j, k in itertools.combinations(free, 3):
                    for v in cand[cw[k]]:
                        ek = s[cw[k]] ^ v
                        if not ek: continue
                        a2 = a ^ ek; b2 = b ^ mul(ek, n-1-k)
                        ei, ej = solve2(a2, b2, n, i, j)
                        if ei and ej and (s[cw[i]] ^ ei) in cand[cw[i]] and (s[cw[j]] ^ ej) in cand[cw[j]]:
                            sols.append([(i, ei), (j, ej), (k, ek)])
            if len(sols) == 1:
                for i, e in sols[0]: s[cw[i]] ^= e
                ch += 1; apply += len(sols[0])
        if edc_ok(s): return True, apply
        if not ch: break
    return edc_ok(s), apply
def all_sols(s, cand, cw, loose=False):
    a, b = syn(s, cw); n = len(cw); sols = []
    free = [i for i in range(n) if len(cand[cw[i]]) > 1]
    if a and b:
        k = (LOG[b] - LOG[a]) % 255
        if k < n: sols.append([(cw[n-1-k], a)])
    if loose:
        for i in free:
            for j in range(n):
                if j == i: continue
                ei, ej = solve2(a, b, n, i, j)
                if ei and ej and (s[cw[i]] ^ ei) in cand[cw[i]]: sols.append([(cw[i], ei), (cw[j], ej)])
    for i, j in itertools.combinations(free, 2):
        ei, ej = solve2(a, b, n, i, j)
        if ei and ej and (s[cw[i]] ^ ei) in cand[cw[i]] and (s[cw[j]] ^ ej) in cand[cw[j]]:
            sols.append([(cw[i], ei), (cw[j], ej)])
    if len(free) <= 24:
        for i, j, k in itertools.combinations(free, 3):
            for v in cand[cw[k]]:
                ek = s[cw[k]] ^ v
                if not ek: continue
                ei, ej = solve2(a ^ ek, b ^ mul(ek, n-1-k), n, i, j)
                if ei and ej and (s[cw[i]] ^ ei) in cand[cw[i]] and (s[cw[j]] ^ ej) in cand[cw[j]]:
                    sols.append([(cw[i], ei), (cw[j], ej), (cw[k], ek)])
    return sols
def delta(p, e):
    # CRC of a lone error byte at position p of the 2068 byte EDC span (CRC is linear)
    c = T[e]
    for _ in range(2067 - p): c = T[c & 255] ^ (c >> 8)
    return c
def search(s, cand, cap=4000000):
    bad = [cw for cw in CWS if syn(s, cw) != (0, 0)]
    groups = []
    for cw in bad:
        g = []
        for sol in all_sols(s, cand, cw, len(bad) <= 3):
            d = 0
            for p, e in sol:
                if p < 2068: d ^= delta(p, e)
            g.append((d, sol))
        if not g: return False
        groups.append(g)
    groups.sort(key=len); total = 1
    for g in groups: total *= len(g)
    if total > cap: return False
    tgt = edc(bytes(s[:2068]))
    for combo in itertools.product(*groups):
        d = 0
        for x, _ in combo: d ^= x
        if d != tgt: continue
        t = bytearray(s); seen = {}; clash = False
        for _, sol in combo:
            for p, e in sol:
                if p in seen and seen[p] != e: clash = True
                if p not in seen: t[p] ^= e; seen[p] = e
        if not clash and edc_ok(t) and not any(syn(t, cw) != (0, 0) for cw in CWS):
            s[:] = t; return True
    return False
def lba_hdr(s):
    b = lambda v: (v >> 4)*10 + (v & 15)
    return (b(s[12])*60 + b(s[13]))*75 + b(s[14]) - 150

# ---- stage B: erasure decoding ----
NCW = len(CWS)
def gmul(a, b): return EXP[LOG[a] + LOG[b]] if a and b else 0
MUL = [bytes(gmul(c, x) for x in range(256)) for c in range(256)]
INV = [0] + [EXP[(255 - LOG[x]) % 255] for x in range(1, 256)]
COEF = [[EXP[len(cw)-1-i] for i in range(len(cw))] for cw in CWS]
PI = collections.defaultdict(list)          # byte position -> [(codeword, index in codeword)]
for c, cw in enumerate(CWS):
    for i, p in enumerate(cw): PI[p].append((c, i))
KNOWN = set(range(0, 16)) | set(range(2068, 2076))

def gauss(rows, u):
    # rows: list of bytes, length u+1 (last = right-hand side). Returns solution list, or 'under' / 'incons'.
    rows = [bytes(r) for r in rows]; rank = 0; piv = []
    for col in range(u):
        r = next((k for k in range(rank, len(rows)) if rows[k][col]), None)
        if r is None: return 'under'
        rows[rank], rows[r] = rows[r], rows[rank]
        pr = rows[rank].translate(MUL[INV[rows[rank][col]]]); rows[rank] = pr; pint = None
        for k in range(len(rows)):
            if k != rank and rows[k][col]:
                x = int.from_bytes(rows[k], 'big') ^ int.from_bytes(pr.translate(MUL[rows[k][col]]), 'big')
                rows[k] = x.to_bytes(u+1, 'big')
        piv.append(rank); rank += 1
    for k in range(rank, len(rows)):
        if rows[k][u]: return 'incons'
    return [rows[k][u] for k in range(u)]

def esolve(s, S, maxfix=24):
    # s: voted/raw sector, S: positions treated as unknown. Returns (sector or None, status).
    t = bytearray(s); ers = [set() for _ in range(NCW)]
    for p in S:
        for c, i in PI[p]: ers[c].add(i)
    sy = [list(syn(t, cw)) for cw in CWS]; left = len(S); nfix = 0
    def put(p, e):
        if e:
            t[p] ^= e
            for c, i in PI[p]: sy[c][0] ^= e; sy[c][1] ^= gmul(e, COEF[c][i])
    def done(p):
        for c, i in PI[p]: ers[c].discard(i)
    while True:
        ch = False
        for c in range(NCW):
            a, b = sy[c]; k = len(ers[c]); cw = CWS[c]; n = len(cw)
            if k == 0:
                if not a and not b: continue
                if a and b:
                    kk = (LOG[b] - LOG[a]) % 255
                    if kk < n and cw[n-1-kk] not in KNOWN and nfix < maxfix:
                        put(cw[n-1-kk], a); nfix += 1; ch = True; continue
                return None, 'incons'
            if k == 1:
                i = next(iter(ers[c]))
                if gmul(a, COEF[c][i]) != b: return None, 'incons'
                put(cw[i], a); done(cw[i]); left -= 1; ch = True
            elif k == 2:
                i, j = sorted(ers[c]); ei, ej = solve2(a, b, n, i, j)
                put(cw[i], ei); put(cw[j], ej); done(cw[i]); done(cw[j]); left -= 2; ch = True
        if ch: continue
        if not left: break
        U = sorted({CWS[c][i] for c in range(NCW) for i in ers[c]}); col = {p: k for k, p in enumerate(U)}; u = len(U)
        if u > 2*sum(1 for c in range(NCW) if ers[c]): return None, 'under'
        rows = []
        for c in range(NCW):
            if not ers[c]: continue
            ra = bytearray(u+1); rb = bytearray(u+1)
            for i in ers[c]: ra[col[CWS[c][i]]] = 1; rb[col[CWS[c][i]]] = COEF[c][i]
            ra[u], rb[u] = sy[c]; rows += [ra, rb]
        sol = gauss(rows, u)
        if isinstance(sol, str): return None, sol
        for p, e in zip(U, sol): put(p, e); done(p)
        left = 0
    if any(a or b for a, b in sy) or any(syn(t, cw) != (0, 0) for cw in CWS): return None, 'incons'
    return (t, 'ok') if edc_ok(t) else (None, 'edc')

def fixhdr(s, lba):
    s[0:12] = b'\x00' + b'\xff'*10 + b'\x00'
    f75 = lba + 150; bcd = lambda v: (v//10) << 4 | v % 10
    s[12:16] = bytes([bcd(f75//4500), bcd(f75//75 % 60), bcd(f75 % 75), 1]); s[2068:2076] = bytes(8)

def flags(r): return [i for i in range(16, 2352) if r[2352 + (i >> 3)] >> (7 - (i & 7)) & 1 and i not in KNOWN]

def vote(recs):
    # per byte: weighted vote (C2-flagged read counts 1, clean read 8) and an unreliability score
    s = bytearray(2352); u = [0.0]*2352; n = len(recs)
    fl = [[r[2352 + (i >> 3)] >> (7 - (i & 7)) & 1 for i in range(2352)] for r in recs]
    for i in range(2352):
        c = collections.Counter(); f = collections.Counter()
        for r, g in zip(recs, fl):
            v = r[i]; c[v] += 1 if g[i] else 8; f[v] += g[i]
        (v, w), = c.most_common(1); tot = sum(c.values()); s[i] = v
        sup = sum(1 for r in recs if r[i] == v)
        u[i] = (1 - w/tot) + 0.25*f[v]/sup + (0.05 if len(c) > 1 else 0)
    return s, u

KS = (4, 8, 12, 16, 24, 32, 48, 64, 80, 96, 128, 160, 200, 240, 276, 320, 380)
def stage_b(recs, lba):
    # B1: every read on its own, unknown = its C2-flagged bytes (fewest flags first)
    order = sorted(range(len(recs)), key=lambda k: sum(bin(x).count('1') for x in recs[k][2352:]))
    for k in order[:40]:
        r = recs[k]; S = flags(r)
        if len(S) > 420: break
        s = bytearray(r[:2352]); fixhdr(s, lba)
        t, why = esolve(s, S)
        if t is not None and lba_hdr(t) == lba: return t, f'erasure-read({len(S)})'
        # the read with the drive's flags widened by 1 byte each side (pointers are often a byte short)
        S2 = sorted({q for p in S for q in (p-1, p, p+1) if 16 <= q < 2352 and q not in KNOWN})
        if S and len(S2) <= 420:
            t, why = esolve(s, S2)
            if t is not None and lba_hdr(t) == lba: return t, f'erasure-read-wide({len(S2)})'
    if len(recs) < 2: return None, 'fail'
    # B2: the vote, with the k least reliable bytes unknown
    s, u = vote(recs); fixhdr(s, lba)
    rank = sorted((i for i in range(16, 2352) if i not in KNOWN), key=lambda i: -u[i])
    nun = sum(1 for i in rank if u[i] > 0)
    for k in KS:
        if k > nun + 8 and k > KS[0]: break
        t, why = esolve(s, rank[:k])
        if t is not None and lba_hdr(t) == lba: return t, f'erasure-vote({k})'
        if why == 'under': break
    return None, 'fail'


# ---- new wrapping ----
def proven(rec, lba):
    """True when one raw read proves itself: Mode 1, its own address, checksum right."""
    return len(rec) >= 2352 and lba_hdr(rec) == lba and rec[15] == 1 and edc_ok(rec)

def split_records(blob):
    return [blob[i:i+REC] for i in range(0, len(blob)-REC+1, REC)]

def _all_parity_ok(s):
    return not any(syn(s, cw) != (0, 0) for cw in CWS)

def rebuild_sector(recs, lba, only_b=False):
    """One attempt on one set of reads. Returns (2048 data bytes or None, how)."""
    if not recs: return None, 'noreads'
    for r in recs:
        if proven(r, lba): return bytes(r[DATA]), 'single'
    if not only_b:
        s, cand = stats(recs); fixhdr(s, lba)
        for i in KNOWN: cand[i] = {s[i]}
        ok, _ = decode(s, cand)
        if not ok and sum(syn(s, cw) != (0, 0) for cw in CWS) <= 14: ok = search(s, cand)
        if ok and lba_hdr(s) == lba and s[15] == 1 and _all_parity_ok(s): return bytes(s[DATA]), 'rebuilt'
    t, how = stage_b(recs, lba)
    if t is not None and t[15] == 1 and edc_ok(t) and _all_parity_ok(t): return bytes(t[DATA]), how
    return None, 'fail'

CAPS = (24, 50, 100, 150, 200, 300)
METHOD = 2      # raise when mixes() changes, so that sectors tried with the old mixes are tried again

def mixes(pools):
    """Different selections of the saved reads to try, most promising first.
    pools: list of (drive name, [records]). Yields (label, [records]).
    In the rescue more reads were not always better: some sectors rebuilt from the first 150 reads of one
    drive plus 24 of another, and not from 100 or 250 plus the same 24. So: everything, then each drive
    alone, then everything with each drive cut to its first N reads, then one drive cut short with the
    others in full, then every pair of drives. (On the test disc the last two found a sector that the
    first three missed, and the cut mixes found four that "everything" missed.)"""
    pools = [(n, r) for n, r in pools if r]
    seen = set()
    def once(label, recs):
        key = tuple(id(r) for r in recs)
        if recs and key not in seen:
            seen.add(key); return [(label, recs)]
        return []
    yield from once('all reads', [r for _, rs in pools for r in rs])
    if len(pools) > 1:
        for n, rs in pools: yield from once(f'{n} alone', rs)
    longest = max((len(rs) for _, rs in pools), default=0)
    for cap in CAPS:
        if cap < longest: yield from once(f'first {cap} per drive', [r for _, rs in pools for r in rs[:cap]])
    if len(pools) > 1:
        for n, rs in pools:
            for cap in CAPS + (600,):
                if cap < len(rs):
                    yield from once(f'first {cap} of {n} + all of the others',
                                    [r for m, ms in pools for r in (ms[:cap] if m == n else ms)])
    if len(pools) > 2:
        for (a, ra), (b, rb) in itertools.combinations(pools, 2):
            yield from once(f'{a} + {b}', ra + rb)

def rebuild_pooled(pools, lba):
    """Try the mixes until one proves the sector. Returns (data or None, how)."""
    for _, rs in pools:
        for r in rs:
            if proven(r, lba): return bytes(r[DATA]), 'single'
    for label, recs in mixes(pools):
        data, how = rebuild_sector(recs, lba)
        if data is not None: return data, f'{how} from {label} ({len(recs)})'
    return None, 'fail'
