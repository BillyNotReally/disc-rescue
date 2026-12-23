"""Write the files out of the disc copy: whole files to one folder, files with gaps to another.

A gap is filled with zeros. That is also what a JPEG repair tool looks for.
"""
import os, re

from .mapfile import SS

CHUNK = 512    # sectors per step when copying a file out
MAXPHOTO = 16384    # sectors (32 MB): the most find_photos takes for one picture


def _short(name, limit=240):
    """Cut a name to what file systems take (255 bytes; a few are kept for '.part'), keeping its ending."""
    if len(name.encode('utf-8', 'replace')) <= limit: return name
    root, ext = os.path.splitext(name)
    ext = ext[:16]
    while root and len((root + ext).encode('utf-8', 'replace')) > limit: root = root[:-1]
    return root + ext


def safe_path(path):
    """A disc's file names are untrusted: no climbing out of the output folder."""
    parts = []
    for p in path.replace('\\', '/').split('/'):
        p = ''.join(c for c in p if c >= ' ' and c != '\x7f').strip()
        if p in ('', '.', '..'): p = '_' if p in ('.', '..') else ''
        if p: parts.append(_short(p))
    return os.path.join(*parts) if parts else '_'


def plain_path(rel, ascii_only=False):
    """The same path in names every file system takes (no : ? * " < > |, nothing ending in a dot or space,
    nothing long). Used when the disc's own name cannot be created where the files are written.
    ascii_only: also replace every letter outside plain ASCII (for systems set up without UTF-8)."""
    parts = []
    for p in rel.split(os.sep):
        if ascii_only: p = ''.join(c if c < '\x7f' else '_' for c in p)
        root, ext = os.path.splitext(re.sub(r'[<>:"|?*\\]', '_', p))
        parts.append((_short(root, 120).rstrip(' .') or '_') + ext[:16].rstrip(' .'))
    return os.path.join(*parts)


def file_gaps(f, m):
    """Missing sectors of a file, and the same as byte ranges inside the file."""
    missing, ranges, offset = [], [], 0
    for lba, nbytes in f.extents:
        for s in m.missing_in(lba, (nbytes + SS - 1) // SS):
            a, b = offset + (s - lba) * SS, min(offset + (s - lba + 1) * SS, offset + nbytes)
            missing.append(s)
            if ranges and ranges[-1][1] == a: ranges[-1][1] = b
            else: ranges.append([a, b])
        offset += nbytes
    return missing, ranges


def _read_span(image, m, first, count):
    """Sectors first..first+count-1 of the copy, with zeros where the copy has nothing."""
    image.seek(first * SS)
    buf = bytearray(image.read(count * SS))
    buf.extend(bytes(count * SS - len(buf)))
    for s in m.missing_in(first, count):
        buf[(s - first) * SS:(s - first + 1) * SS] = bytes(SS)
    return buf


def _write_file(image, m, f, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + '.part'
    with open(tmp, 'wb') as o:
        for lba, nbytes in f.extents:
            left, x = nbytes, lba
            while left > 0:
                n = min(CHUNK, (left + SS - 1) // SS)
                o.write(_read_span(image, m, x, n)[:min(left, n * SS)])
                left -= n * SS; x += n
    os.replace(tmp, dest)
    if f.mtime is not None:
        try: os.utime(dest, (f.mtime, f.mtime))
        except (OSError, OverflowError): pass


def export(image, m, files, outdir):
    """Returns (complete, incomplete, failed): lists of (file, relative path), (file, relative path, missing,
    ranges) and (disc path, error text) for files that could not be written where the output goes."""
    whole_dir, gaps_dir = os.path.join(outdir, 'files'), os.path.join(outdir, 'incomplete')
    complete, incomplete, failed, used = [], [], [], set()

    def unused(rel):
        base, n = rel, 2
        while rel.lower() in used:
            root, ext = os.path.splitext(base); rel = f'{root}_{n}{ext}'; n += 1
        return rel

    def put(f, rel, missing):
        whole, partial = os.path.join(whole_dir, rel), os.path.join(gaps_dir, rel)
        if missing:
            _write_file(image, m, f, partial)
        else:
            if not (os.path.isfile(whole) and os.path.getsize(whole) == f.size):
                _write_file(image, m, f, whole)
            if os.path.isfile(partial): os.remove(partial)      # it had gaps on an earlier run

    for f in sorted(files, key=lambda f: f.path):
        missing, ranges = file_gaps(f, m)
        rel = unused(safe_path(f.path))
        problem = None
        for attempt in (rel, plain_path(rel), plain_path(rel, ascii_only=True)):
            rel = unused(attempt)
            try:
                put(f, rel, missing); problem = None
                break
            except (OSError, UnicodeError) as e:    # a name that cannot be created here (or no room): try a plainer one
                problem = problem or getattr(e, 'strerror', None) or str(e)
        if problem:
            failed.append((f.path, problem))
            continue
        used.add(rel.lower())
        if missing: incomplete.append((f, rel, missing, ranges))
        else: complete.append((f, rel))
    listing = os.path.join(outdir, 'incomplete.tsv')
    with open(listing + '.part', 'w', encoding='utf-8') as o:
        o.write('file\tbytes\tsectors\tmissing sectors\tpercent present\tmissing byte ranges\tmissing sector numbers\n')
        for f, rel, missing, ranges in sorted(incomplete, key=lambda r: len(r[2])):
            ns = len(f.sectors())
            o.write('\t'.join([rel, str(f.size), str(ns), str(len(missing)), f'{100 * (ns - len(missing)) / ns:.1f}',
                               ' '.join(f'{a}-{b - 1}' for a, b in ranges), ' '.join(map(str, missing))]) + '\n')
    os.replace(listing + '.part', listing)
    return complete, incomplete, failed


def jpeg_end(data):
    """Where a JPEG ends (the offset just past its end marker), found by walking its structure.
    None when that cannot be done: a gap where a segment should start, or no end inside `data`.
    Gaps of zeros inside the picture data are no obstacle, because a zero is never a marker."""
    n, pos = len(data), 2
    if data[:2] != b'\xff\xd8': return None
    while pos + 2 <= n:
        if data[pos] != 0xFF: return None
        mark = data[pos + 1]
        if mark == 0xFF: pos += 1; continue                     # fill byte
        if mark == 0xD9: return pos + 2
        if mark == 0xD8: return None                            # another picture starts: this one's end is lost
        if mark == 0x01 or 0xD0 <= mark <= 0xD7: pos += 2; continue
        if pos + 4 > n: return None
        length = data[pos + 2] << 8 | data[pos + 3]
        if length < 2: return None
        pos += 2 + length
        if mark == 0xDA:                                        # picture data: runs to the next real marker
            while True:
                i = data.find(b'\xff', pos)
                if i < 0 or i + 1 >= n: return None
                nxt = data[i + 1]
                if nxt == 0 or 0xD0 <= nxt <= 0xD7: pos = i + 2     # a data byte, or a restart marker
                elif nxt == 0xFF: pos = i + 1
                else: pos = i; break
    return None


def find_photos(image, m):
    """For a copy with no readable file list: find photos by their JPEG start (camera files with EXIF).
    Returns a list of (first sector, length in bytes, missing sectors, looks whole); export_found_photos
    writes them out. A photo's end is found by walking the JPEG's structure. Where a gap makes that
    impossible, everything up to the next photo is kept."""
    total, starts = m.total_sectors, []
    for a, b in m.good_runs():
        x = a
        while x < b:
            n = min(1024, b - x)
            image.seek(x * SS); buf = image.read(n * SS)
            for k in range(len(buf) // SS):
                if buf[k * SS:k * SS + 3] == b'\xff\xd8\xff' and b'Exif' in buf[k * SS:k * SS + 64]: starts.append(x + k)
            x += n
    out = []
    for i, s in enumerate(starts):
        nxt = starts[i + 1] if i + 1 < len(starts) else None
        e = min(nxt if nxt is not None else total, s + MAXPHOTO, total)
        data = _read_span(image, m, s, e - s)
        end = jpeg_end(data)
        if end is not None:
            size, sure = end, True
        else:
            follows = nxt is not None and nxt - s <= 4096       # the next photo comes straight after this one
            data = data[:((nxt - s) if follows else min(e - s, 1200)) * SS]
            k = data.rfind(b'\xff\xd9')
            if follows and k >= len(data) - SS:                  # its end marker is in the last sector before the next photo
                size, sure = k + 2, True
            else:                                               # the end is unknown: keep all of it
                size, sure = len(data), False
        missing = m.missing_in(s, (size + SS - 1) // SS)
        out.append((s, size, missing, sure and not missing))
    return out


def export_found_photos(image, m, photos, outdir):
    d = os.path.join(outdir, 'found-photos')
    os.makedirs(d, exist_ok=True)
    for name in os.listdir(d):
        if name.startswith(('ok_', 'partial_')) and name.endswith('.jpg'): os.remove(os.path.join(d, name))
    for s, size, missing, whole in photos:
        with open(os.path.join(d, f"{'ok' if whole else 'partial'}_{s:06d}.jpg"), 'wb') as o:
            o.write(_read_span(image, m, s, (size + SS - 1) // SS)[:size])
    return d
