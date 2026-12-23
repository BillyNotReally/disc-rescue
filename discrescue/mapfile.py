"""Read and change a ddrescue map file (which parts of the copy are good).

Status letters are ddrescue's: '+' read, '-' bad, '/' and '*' not yet retried, '?' not tried.
Everything that is not '+' counts as missing.
"""
import bisect, os, shutil, time

SS = 2048   # bytes per sector on a data disc


class Map:
    def __init__(self, path, sectors=None):
        """sectors: how many sectors the copy is meant to hold, when known. ddrescue's map always runs to
        the end of the drive's own idea of the disc, even when the copy stops earlier (a CD-R ends in a
        couple of run-out sectors that hold nothing and never read). Everything past `sectors` is ignored:
        it is neither missing nor part of the total."""
        self.path, self.limit = str(path), sectors or None
        self.before, self.after, self.status_line, self.blocks = [], [], None, []
        with open(self.path) as f: lines = f.read().splitlines()
        for line in lines:
            if line.startswith('#') or not line.strip():
                (self.before if self.status_line is None else self.after).append(line)
                continue
            if self.status_line is None:      # the line with ddrescue's current position
                self.status_line = line
                continue
            q = line.split()
            if len(q) >= 3:
                self.blocks.append([int(q[0], 16), int(q[1], 16), q[2]])
        if self.status_line is None:
            raise ValueError(f'{self.path} is not a ddrescue map file')
        self._index()

    def _index(self):
        end, self._good = self.total_sectors, []
        for s, z, c in self.blocks:
            if c != '+': continue
            a, b = (s + SS - 1) // SS, min((s + z) // SS, end)     # only sectors that are good from end to end
            if a < b: self._good.append((a, b))
        self._starts = [a for a, _ in self._good]

    @property
    def total_sectors(self):
        mapped = max((s + z for s, z, _ in self.blocks), default=0) // SS
        return min(mapped, self.limit) if self.limit else mapped

    def is_good(self, sector):
        i = bisect.bisect_right(self._starts, sector) - 1
        return i >= 0 and self._good[i][0] <= sector < self._good[i][1]

    def missing_in(self, first, count):
        """Sectors of first..first+count-1 that the copy does not have."""
        out, x, end = [], first, first + count
        while x < end:
            i = bisect.bisect_right(self._starts, x) - 1
            if i >= 0 and x < self._good[i][1]:
                x = self._good[i][1]            # inside a good run: jump to its end
                continue
            nxt = self._good[i + 1][0] if i + 1 < len(self._good) else end
            out.extend(range(x, min(nxt, end)))
            x = nxt
        return out

    def good_runs(self):
        """[(first sector, one past the last)] of every stretch the copy has."""
        return list(self._good)

    def good_count(self):
        return sum(b - a for a, b in self._good)

    def missing_sectors(self):
        return self.missing_in(0, self.total_sectors)

    def counts(self):
        c = {}
        for _, z, st in self.blocks:
            c[st] = c.get(st, 0) + z // SS
        return c

    def mark_good(self, sectors):
        """Mark sectors as read. Call save() afterwards."""
        runs = []
        for x in sorted(set(sectors)):
            if runs and runs[-1][1] == x * SS: runs[-1][1] = (x + 1) * SS
            else: runs.append([x * SS, (x + 1) * SS])
        out, k = [], 0
        for s, z, c in self.blocks:
            e, pos = s + z, s
            while k < len(runs) and runs[k][1] <= pos: k += 1
            j = k
            while j < len(runs) and runs[j][0] < e:
                a, b = max(runs[j][0], pos), min(runs[j][1], e)
                if a > pos: out.append([pos, a - pos, c])
                out.append([a, b - a, '+'])
                pos = b
                if runs[j][1] > e: break
                j += 1
            if pos < e: out.append([pos, e - pos, c])
        merged = []
        for b in out:
            if merged and merged[-1][2] == b[2] and merged[-1][0] + merged[-1][1] == b[0]: merged[-1][1] += b[1]
            else: merged.append(b)
        self.blocks = merged
        self._index()

    def save(self, backup_dir=None):
        """Write the map back, keeping a copy of the old one first."""
        if backup_dir:
            os.makedirs(backup_dir, exist_ok=True)
            shutil.copy2(self.path, os.path.join(backup_dir, os.path.basename(self.path) + time.strftime('.%Y%m%d-%H%M%S')))
        tmp = self.path + '.new'
        with open(tmp, 'w') as f:
            f.write('\n'.join(self.before + [self.status_line] + self.after) + '\n')
            for s, z, c in self.blocks:
                f.write(f'0x{s:08X}  0x{z:08X}  {c}\n')
            f.flush(); os.fsync(f.fileno())
        os.replace(tmp, self.path)


def apply_sectors(image_path, map_path, sectors, backup_dir=None):
    """Write proven sectors ({sector: 2048 bytes}) into the copy and mark them in its map.
    Skips sectors the map already has. Must not run while ddrescue is writing the same copy.
    Returns the sectors written."""
    m = Map(map_path)
    todo = {k: v for k, v in sectors.items() if len(v) == SS and k < m.total_sectors and not m.is_good(k)}
    if not todo: return []
    with open(image_path, 'r+b') as f:
        for k in sorted(todo):
            f.seek(k * SS); f.write(todo[k])
        f.flush(); os.fsync(f.fileno())
    m.mark_good(todo)           # the copy first, then the map: a crash in between loses nothing
    m.save(backup_dir)
    return sorted(todo)
