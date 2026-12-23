"""Made-up discs for the tests: valid CD sectors, noisy raw reads, a small ISO 9660 writer, a simulated drive.

Nothing here touches a real drive, and no real discs are needed: every byte is generated.
"""
import os, random, struct, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from discrescue import rebuild as R   # noqa: E402

SS = 2048


# ---- CD sectors ----
def raw_sector(lba, data):
    """A valid 2352-byte Mode 1 sector holding 2048 bytes of data: sync, address, data, checksum, parity.
    The parity is made with the package's own solver (all 276 parity bytes unknown), and checked."""
    s = bytearray(2352)
    R.fixhdr(s, lba)
    s[16:2064] = data
    s[2064:2068] = struct.pack('<I', R.edc(bytes(s[:2064])))
    t, why = R.esolve(s, list(range(2076, 2352)))
    assert t is not None, why
    assert not any(R.syn(t, cw) != (0, 0) for cw in R.CWS) and R.edc_ok(t)
    return bytes(t)


def record(sector, flags=None):
    """One saved read: the 2352 sector bytes plus 294 bytes of error flags (one bit per byte)."""
    f = bytearray(294)
    for i in flags or ():
        f[i >> 3] |= 1 << (7 - (i & 7))
    return bytes(sector) + bytes(f)


def noisy_read(sector, rng, wrong=40, flagged=0.4, false_flags=10):
    """A read with `wrong` bytes changed at random places. The drive flags some of them, and some good ones."""
    s = bytearray(sector)
    spots = rng.sample(range(16, 2352), wrong)
    for i in spots:
        s[i] ^= rng.randrange(1, 256)
    flags = [i for i in spots if rng.random() < flagged] + rng.sample(range(16, 2352), false_flags)
    return record(s, flags)


# ---- a small ISO 9660 writer (plain names plus, optionally, Joliet) ----
def _b16(v): return struct.pack('<H', v) + struct.pack('>H', v)
def _b32(v): return struct.pack('<I', v) + struct.pack('>I', v)


def _dir_record(name, extent, size, is_dir, more=False):
    n = len(name)
    r = bytearray(33 + n + (1 - n % 2))
    r[0] = len(r); r[2:10] = _b32(extent); r[10:18] = _b32(size)
    r[18:25] = bytes((105, 7, 15, 12, 30, 0, 12))           # 15 July 2005 12:30, UTC+3
    r[25] = (2 if is_dir else 0) | (0x80 if more else 0); r[28:32] = _b16(1); r[32] = n; r[33:33 + n] = name
    return bytes(r)


def make_iso(files, label='TESTDISC', joliet=True, tail=0, split=None):
    """files: {'folder/name.jpg': bytes}. Returns (image bytes, {path: (first sector, size in bytes)}).
    tail: extra empty sectors after the volume (a drive reports a CD-R a little longer than its data).
    split: {path: bytes in the first piece} writes that file's entry in two pieces, as files over 4 GB are."""
    split = split or {}
    dirs = {''}
    for p in files:
        parts = p.split('/')[:-1]
        for i in range(len(parts)): dirs.add('/'.join(parts[:i + 1]))
    dirs = sorted(dirs)
    parent = lambda p: p.rsplit('/', 1)[0] if '/' in p else ''
    kids = {d: [] for d in dirs}
    for d in dirs:
        if d: kids[parent(d)].append((d, True))
    for p in sorted(files): kids[parent(p)].append((p, False))
    plain = {d: f'D{i:05d}'.encode() for i, d in enumerate(dirs)}
    plain.update({p: f'F{i:05d}.DAT;1'.encode() for i, p in enumerate(sorted(files))})
    trees = [False, True] if joliet else [False]
    name = lambda j, p: p.rsplit('/', 1)[-1].encode('utf-16-be') if j else plain[p]
    file_at, where, nxt = {}, {}, 19

    def records(j, d):
        me, up = where.get((j, d), (0, 1)), where.get((j, parent(d)), (0, 1))
        out = [_dir_record(b'\x00', me[0], me[1] * SS, True), _dir_record(b'\x01', up[0], up[1] * SS, True)]
        for p, is_dir in kids[d]:
            if is_dir:
                e, n = where.get((j, p), (0, 1)); out.append(_dir_record(name(j, p), e, n * SS, True))
            else:
                e, z = file_at.get(p, (0, len(files[p])))
                if p in split:
                    first = split[p]
                    out.append(_dir_record(name(j, p), e, first, False, more=True))
                    out.append(_dir_record(name(j, p), e + first // SS, z - first, False))
                else:
                    out.append(_dir_record(name(j, p), e if z else 0, z, False))
        return out

    def pack(recs):
        secs, cur = [], bytearray()
        for r in recs:
            if len(cur) + len(r) > SS: secs.append(bytes(cur.ljust(SS, b'\0'))); cur = bytearray()
            cur += r
        secs.append(bytes(cur.ljust(SS, b'\0')))
        return secs

    for j in trees:
        for d in dirs:
            where[(j, d)] = (nxt, len(pack(records(j, d)))); nxt += where[(j, d)][1]
    for p in sorted(files):
        file_at[p] = (nxt, len(files[p])); nxt += (len(files[p]) + SS - 1) // SS
    volume = nxt
    img = bytearray((volume + tail) * SS)
    for j in trees:
        for d in dirs:
            e, n = where[(j, d)]
            img[e * SS:(e + n) * SS] = b''.join(pack(records(j, d)))
    for p, (e, z) in file_at.items(): img[e * SS:e * SS + z] = files[p]

    def descriptor(kind, j):
        d = bytearray(SS); d[0] = kind; d[1:6] = b'CD001'; d[6] = 1
        d[8:40] = b' ' * 32
        d[40:72] = (label.encode('utf-16-be') if j else label.encode('ascii'))[:32].ljust(32, b' ')
        d[80:88] = _b32(volume); d[120:124] = _b16(1); d[124:128] = _b16(1); d[128:132] = _b16(SS)
        if j: d[88:91] = b'%/E'
        e, n = where[(j, '')]
        d[156:190] = _dir_record(b'\x00', e, n * SS, True)
        d[813:830] = b'2005071512300000\x0c'; d[881] = 1
        return d
    img[16 * SS:17 * SS] = descriptor(1, False)
    end = 17
    if joliet: img[17 * SS:18 * SS] = descriptor(2, True); end = 18
    t = bytearray(SS); t[0] = 255; t[1:6] = b'CD001'; t[6] = 1
    img[end * SS:(end + 1) * SS] = t
    return bytes(img), file_at


def fake_jpeg(rng, nbytes, thumb=True):
    """Something built like a camera JPEG: EXIF header (with a small embedded picture), tables, picture data
    with the byte stuffing a real one has, end marker. Not a picture anyone could look at."""
    def seg(mark, body): return bytes((0xFF, mark)) + struct.pack('>H', len(body) + 2) + body
    inner = b'\xff\xd8' + seg(0xDB, bytes(65)) + seg(0xDA, bytes(10)) + bytes(rng.randrange(1, 255) for _ in range(300)) + b'\xff\xd9'
    head = b'\xff\xd8' + seg(0xE1, b'Exif\0\0' + bytes(60) + (inner if thumb else b'') + bytes(40))
    head += seg(0xDB, bytes(130)) + seg(0xC0, bytes(15)) + seg(0xC4, bytes(400)) + seg(0xDA, bytes(10))
    body = bytearray()
    while len(head) + len(body) + 2 < nbytes:
        b = rng.randrange(256)
        body.append(b)
        if b == 0xFF: body.append(0x00 if rng.random() < 0.9 else 0xD0 + rng.randrange(8))
    return head + bytes(body[:nbytes - len(head) - 2]) + b'\xff\xd9'


# ---- ddrescue map files ----
def map_text(status):
    """A ddrescue map from one status letter per sector."""
    lines = ['# Mapfile. Created by the disc-rescue tests', '# current_pos  current_status  current_pass',
             '0x00000000     +               1', '#      pos        size  status']
    i = 0
    while i < len(status):
        j = i
        while j < len(status) and status[j] == status[i]: j += 1
        lines.append(f'0x{i * SS:08X}  0x{(j - i) * SS:08X}  {status[i]}')
        i = j
    return '\n'.join(lines) + '\n'


def slurp(path):
    with open(path, 'rb') as f: return f.read()


def read_map_status(path):
    out = []
    first = True
    with open(path) as f: lines = f.read().splitlines()
    for line in lines:
        if line.startswith('#') or not line.strip(): continue
        if first: first = False; continue
        q = line.split()
        out.extend(q[2] * (int(q[1], 16) // SS))
    return out


# ---- a simulated disc in a simulated drive ----
class SimDisc:
    """image: the disc's true contents. bad: {sector: kind}; every other sector reads fine.
       'dead'        ordinary reads fail, raw reads return nothing
       'noisy'       ordinary reads fail, every raw read has other wrong bytes (several reads can be combined)
       ('lucky', n)  ordinary reads fail, the n-th raw read is clean, the ones before are noisy
       'retry'       the first ordinary pass fails, the retry pass reads it (and so does a raw read)
       'ordinary'    only the ordinary retry pass reads it; raw reads return nothing"""
    def __init__(self, image, bad=None, seed=1, device_sectors=None, name='SIM_Drive-1'):
        self.image, self.bad, self.rng, self.name = image, dict(bad or {}), random.Random(seed), name
        self.sectors = device_sectors or len(image) // SS
        self.present = True
        self.settings = {'DCR': 0, 'RRC': 0}
        self.raw_reads = {}         # sector -> how many raw reads were made
        self.on_raw = None          # called as on_raw(sector, which read of it) before a raw read is answered
        self.log = []
        self.ddrescue_runs = []     # (options, sectors the domain allowed or None) of every ddrescue run
        self._cache = {}

    def data(self, lba):
        return self.image[lba * SS:(lba + 1) * SS].ljust(SS, b'\0')

    def plain(self, lba, retry=False):
        kind = self.bad.get(lba)
        if not self.present or lba >= self.sectors: return None
        if kind is None or (kind in ('retry', 'ordinary') and retry): return self.data(lba)
        return None

    def raw(self, lba):
        if not self.present or lba >= self.sectors: return None
        n = self.raw_reads[lba] = self.raw_reads.get(lba, 0) + 1
        if self.on_raw: self.on_raw(lba, n)
        if not self.present: return None
        kind = self.bad.get(lba)
        if kind in ('dead', 'ordinary'): return None
        if lba not in self._cache: self._cache[lba] = raw_sector(lba, self.data(lba))
        good = self._cache[lba]
        if kind in (None, 'retry') or (isinstance(kind, tuple) and n >= kind[1]): return record(good)
        return noisy_read(good, self.rng)


class SimDrive:
    """Stands in for discrescue.drive.Drive."""
    def __init__(self, sim): self.sim = sim
    def close(self): pass
    def name(self): return self.sim.name
    def raw_read(self, lba): return self.sim.raw(lba)
    def last_sector(self): return self.sim.sectors - 1 if self.sim.present else None
    def get_setting(self, field): return self.sim.settings.get(field)
    def set_settings(self, **fields):
        self.sim.settings.update(fields); self.sim.log.append(dict(fields)); return True


def sim_ddrescue(sim):
    """A stand-in for cli.ddrescue: copies what the simulated disc reads into the image and writes the map."""
    def run(disc, dev, nbytes, extra):
        # an ordinary copy with "return data anyway" on could write unchecked data into the copy
        assert sim.settings.get('DCR', 0) == 0, 'ddrescue was run with DCR on'
        want = nbytes // SS
        old = read_map_status(disc.map) if os.path.exists(disc.map) else []
        status = (old + ['?'] * sim.sectors)[:max(sim.sectors, len(old))]
        retry = '-r3' in extra
        allowed = None
        if '-m' in extra:           # a domain map: only its '+' sectors may be read
            dom = read_map_status(extra[extra.index('-m') + 1])
            allowed = {s for s, c in enumerate(dom) if c == '+'}
        sim.ddrescue_runs.append((list(extra), allowed))
        with open(disc.image, 'r+b' if os.path.exists(disc.image) else 'w+b') as f:
            for s in range(want):
                if status[s] == '+' or (status[s] == '-' and not retry): continue
                if allowed is not None and s not in allowed: continue
                d = sim.plain(s, retry)
                if d is None: status[s] = '-'
                else:
                    f.seek(s * SS); f.write(d); status[s] = '+'
        with open(disc.map, 'w') as f: f.write(map_text(status))
        return 0
    return run
