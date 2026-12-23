"""Raw reads of the sectors that are still missing. Every read is kept.

Each read is appended to RAWDIR/<sector>.bin as a 2646-byte record, so later runs and other drives add
to the same pile. Reading a sector stops as soon as one read proves itself.
"""
import os, time

from .rebuild import DATA, proven


class DiscLeft(Exception):
    """The disc in the drive changed or left during the reads."""


def _elsewhere(lba, spoil, missing, total):
    """A sector to read in between, far enough away that the drive must really move."""
    for x, step in ((lba - spoil, -16), (lba + spoil, 16)):
        while 0 <= x < total and x in missing: x += step
        if 0 <= x < total: return x
    return None


def _disc_still_there(drive, expected, wait):
    for _ in range(3):
        if drive.last_sector() == expected: return True
        time.sleep(wait)
    return False


def capture(drive, sectors, reads, rawdir, missing, total, spoil=2000, report=None, raw_mode=None, wait=10,
            found=None, dead=None):
    """Read each sector up to `reads` times.
    missing: set of all sectors the copy lacks (so the in-between read avoids them).
    raw_mode: called after a failed read; a drive reset silently turns the "return data anyway" mode off.
    found, dead: pass your own dict and set to keep what was collected when the reads are interrupted.
    Returns ({sector: 2048 proven bytes}, {sectors that never returned any data})."""
    os.makedirs(rawdir, exist_ok=True)
    expected = drive.last_sector()
    found = {} if found is None else found
    dead = set() if dead is None else dead
    for i, lba in enumerate(sectors):
        path = os.path.join(rawdir, f'{lba}.bin')
        have = os.path.getsize(path) // 2646 if os.path.exists(path) else 0
        got = fails = 0
        for _ in range(reads):
            if spoil:      # some drives hand back a remembered read unless they read somewhere else in between
                x = _elsewhere(lba, spoil, missing, total)
                if x is not None: drive.raw_read(x)
            rec = drive.raw_read(lba)
            if rec is not None:
                with open(path, 'ab') as f: f.write(rec)
                got += 1
                if proven(rec, lba):
                    found[lba] = bytes(rec[DATA]); break
            else:
                fails += 1
                if expected is not None and not _disc_still_there(drive, expected, wait):
                    raise DiscLeft()
                if raw_mode: raw_mode()
                if fails >= 3 and not got and not have: break      # this sector gives nothing at all
        if not got and not have: dead.add(lba)
        if report: report(i + 1, len(sectors), lba, got, fails, lba in found)
    return found, dead
