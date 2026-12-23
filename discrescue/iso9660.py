"""List the files in a disc copy (ISO 9660, with Joliet or Rock Ridge names) without mounting it.

Works on a copy with holes: sectors the map does not have are never parsed. A disc usually carries two
or three separate file lists that point at the same file data (plain, Joliet, Rock Ridge), so when one
list has unread sectors the other often fills in.
"""
import calendar, re, struct

SS = 2048
MAX_ENTRIES = 2_000_000


class File:
    __slots__ = ('path', 'size', 'extents', 'mtime')

    def __init__(self, path, size, extents, mtime):
        self.path, self.size, self.extents, self.mtime = path, size, extents, mtime

    def sectors(self):
        """Every sector holding this file's data, in file order."""
        out = []
        for lba, nbytes in self.extents:
            out.extend(range(lba, lba + (nbytes + SS - 1) // SS))
        return out


class Listing:
    def __init__(self):
        self.files = []          # File objects
        self.kind = None         # 'Rock Ridge', 'Joliet', 'ISO 9660' or None when no file list was found
        self.label = ''
        self.unread_dir_sectors = []   # sectors of the file list itself that the copy does not have
        self.complete = False    # True when at least one file list was read without gaps
        self.bad_entries = 0     # entries pointing outside the disc (damaged list)


def _mtime(d):
    try:
        t = calendar.timegm((1900 + d[0], d[1], d[2], d[3], d[4], d[5]))
        off = d[6] - 256 if d[6] > 127 else d[6]
        return t - off * 900 if 1 <= d[1] <= 12 and 1 <= d[2] <= 31 else None
    except (ValueError, OverflowError, IndexError):
        return None


def _rock_ridge_name(area, read):
    """The NM (alternate name) entries of a record's system use area, following one CE continuation chain."""
    name, found, hops = b'', False, 0
    while area is not None and hops < 8:
        nxt, pos = None, 0
        while pos + 4 <= len(area):
            sig, ln = area[pos:pos+2], area[pos+2]
            if ln < 4 or pos + ln > len(area): break
            if sig == b'NM' and ln >= 5:
                if not area[pos+4] & 6:      # not the "." or ".." marker
                    name += area[pos+5:pos+ln]; found = True
            elif sig == b'CE' and ln >= 28:
                blk, off, size = (struct.unpack_from('<I', area, pos + o)[0] for o in (4, 12, 20))
                sec = read(blk)
                nxt = sec[off:off+size] if sec is not None and off + size <= SS else None
            elif sig == b'ST':
                break
            pos += ln
        area, hops = nxt, hops + 1
    return name.decode('utf-8', 'replace') if found else None


def _walk(read, root, joliet, total, unread):
    """Walk one file list. Returns (files, used Rock Ridge names, bad entries)."""
    files, rr, bad, seen = [], False, 0, set()
    stack = [('', struct.unpack_from('<I', root, 2)[0] + root[1], struct.unpack_from('<I', root, 10)[0], 0)]
    while stack and len(files) < MAX_ENTRIES:
        prefix, ext, length, depth = stack.pop()
        if ext in seen or depth > 64 or ext >= total: continue
        seen.add(ext)
        cur = None
        for i in range(min((length + SS - 1) // SS, 65536)):
            sec = read(ext + i)
            if sec is None:
                unread.add(ext + i); cur = None
                continue
            pos = 0
            while pos < SS:
                ln = sec[pos]
                if ln == 0: break                          # the rest of this sector is padding
                if ln < 34 or pos + ln > SS: break         # damaged record
                rec = sec[pos:pos+ln]; pos += ln
                nlen = rec[32]; raw = rec[33:33+nlen]
                if raw in (b'\x00', b'\x01') or 33 + nlen > ln: continue
                start = struct.unpack_from('<I', rec, 2)[0] + rec[1]
                size = struct.unpack_from('<I', rec, 10)[0]
                flags = rec[25]
                if joliet:
                    name = raw.decode('utf-16-be', 'replace')
                else:
                    name = raw.decode('latin-1')
                    alt = _rock_ridge_name(rec[33 + nlen + (1 - nlen % 2):], read)
                    if alt: name, rr = alt, True
                    else: name = re.sub(r'\.$', '', re.sub(r';\d+$', '', name))
                if joliet: name = re.sub(r';\d+$', '', name)
                if size and (start >= total or start + (size + SS - 1) // SS > total):
                    bad += 1; cur = None
                    continue
                if flags & 2:
                    stack.append((prefix + name + '/', start, size, depth + 1))
                    continue
                if cur is not None and cur.path == prefix + name:      # next piece of a file in several pieces
                    cur.extents.append((start, size)); cur.size += size
                else:
                    cur = File(prefix + name, size, [(start, size)], _mtime(rec[18:25]))
                    files.append(cur)
                if not flags & 0x80: cur = None
    return files, rr, bad


def list_files(image, good, total, session_start=0):
    """image: open file of the copy. good(sector) -> bool. total: sectors in the copy.
    session_start: first sector of the disc's last session (0 for an ordinary disc)."""
    def read(n):
        if n < 0 or n >= total or not good(n): return None
        image.seek(n * SS)
        b = image.read(SS)
        return b if len(b) == SS else None

    out = Listing()
    unread_head, trees = set(), []
    for n in range(session_start + 16, session_start + 48):
        d = read(n)
        if d is None:
            unread_head.add(n)
            if len(unread_head) > 6: break
            continue
        if d[1:6] != b'CD001' or d[0] == 255: break
        if d[0] == 1:
            out.label = d[40:72].decode('latin-1').strip()
            trees.append((False, d[156:190]))
        elif d[0] == 2 and d[88:91] in (b'%/@', b'%/C', b'%/E'):
            trees.append((True, d[156:190]))
    if not trees:
        out.unread_dir_sectors = sorted(unread_head)
        return out

    results = []
    for joliet, root in trees:
        unread = set()
        files, rr, bad = _walk(read, root, joliet, total, unread)
        kind = 'Joliet' if joliet else ('Rock Ridge' if rr else 'ISO 9660')
        results.append((kind, files, unread, bad))
    # best names first: Rock Ridge, then Joliet, then plain
    results.sort(key=lambda r: ('Rock Ridge', 'Joliet', 'ISO 9660').index(r[0]))
    out.kind = results[0][0]
    out.complete = any(not r[2] for r in results)
    out.bad_entries = max(r[3] for r in results)
    if not out.complete:
        out.unread_dir_sectors = sorted(set().union(*(r[2] for r in results)))
    known = set()
    for n, (kind, files, unread, bad) in enumerate(results):
        for f in files:
            key = (f.extents[0][0], f.size)
            if n and (not f.size or key in known): continue     # the same data under another list's name
            if f.size: known.add(key)
            out.files.append(f)
    return out


def disc_identity(sector16):
    """(label, creation date YYYY-MM-DD, volume size in sectors) from a disc's first descriptor, or None."""
    if sector16 is None or len(sector16) < SS or sector16[0:6] != b'\x01CD001': return None
    label = sector16[40:72].decode('latin-1').strip()
    c = sector16[813:821].decode('ascii', 'replace')
    date = f'{c[0:4]}-{c[4:6]}-{c[6:8]}' if c.isdigit() and c != '00000000' else ''
    return label, date, struct.unpack_from('<I', sector16, 80)[0]
