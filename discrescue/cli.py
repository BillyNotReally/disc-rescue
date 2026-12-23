"""disc-rescue: get as much as possible off a damaged data CD or DVD.

  sudo ./disc-rescue rescue FOLDER      put the disc in, run this; run it again to continue
  ./disc-rescue status DISCFOLDER       what the copy has, which files still have gaps
  ./disc-rescue rebuild DISCFOLDER      try again to rebuild sectors from the saved reads (no drive needed)
  ./disc-rescue export DISCFOLDER       write the files out again
"""
import argparse, json, multiprocessing, os, re, shutil, signal, stat, subprocess, sys, time

from . import __version__, rebuild as R
from .capture import DiscLeft, capture
from .drive import Drive, last_session_start, plain_read, slow_down, wait_for_disc
from .export import export, export_found_photos, file_gaps, find_photos
from .iso9660 import disc_identity, list_files
from .mapfile import SS, Map, apply_sectors


def count(n, one, many=None):
    """'1 sector', '2 sectors', '1,234 sectors'."""
    return f'{n:,} {one if n == 1 else (many or one + "s")}'


def show(text=''):
    """print() that survives a terminal that is gone, or one that cannot show a disc's file names."""
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, 'encoding', None) or 'ascii'
        try: print(text.encode(enc, 'replace').decode(enc), flush=True)
        except OSError: pass
    except OSError:
        pass            # closed window, dropped connection: the log still gets it


def _load_json(path):
    """A small settings file of this program; {} when it is missing or was cut off by a crash."""
    try:
        with open(path) as f: d = json.load(f)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


class Disc:
    """One folder per disc: the copy, its map, the saved raw reads, the exported files, a log."""

    def __init__(self, folder):
        self.dir = os.path.abspath(folder)
        self.image, self.map = os.path.join(self.dir, 'disc.iso'), os.path.join(self.dir, 'disc.map')
        self.raw, self.backups = os.path.join(self.dir, 'raw'), os.path.join(self.dir, 'map-backups')
        self._info = os.path.join(self.dir, 'disc.json')
        self.info = _load_json(self._info)

    def save_info(self):
        with open(self._info + '.new', 'w') as f: json.dump(self.info, f, indent=1)
        os.replace(self._info + '.new', self._info)

    def say(self, text=''):
        show(text)
        with open(os.path.join(self.dir, 'log.txt'), 'a', encoding='utf-8') as f:
            for line in text.splitlines() or ['']: f.write(f'{time.strftime("%F %T")} {line}\n')

    def has_copy(self):
        return os.path.exists(self.image) and os.path.exists(self.map)

    def open_map(self):
        """The map, cut to the part of the disc the copy is meant to hold (see Map)."""
        return Map(self.map, self.info.get('copy_sectors'))


def look(disc, all_sectors=False):
    """Read the copy: its map, its file list, and the missing sectors worth reading, best first.
    Returns (map, listing, photos or None, wanted sectors, {sector: what it belongs to})."""
    m = disc.open_map()
    with open(disc.image, 'rb') as img:
        start = disc.info.get('last_session_start', 0)
        listing = list_files(img, m.is_good, m.total_sectors, start)
        if start and listing.kind is None:
            listing = list_files(img, m.is_good, m.total_sectors, 0)
        wanted, why = [], {}
        def want(s, label):
            if s not in why: why[s] = label; wanted.append(s)
        for s in listing.unread_dir_sectors: want(s, 'the file list')
        gaps = [(f, file_gaps(f, m)[0]) for f in listing.files]
        for f, missing in sorted((g for g in gaps if g[1]), key=lambda g: len(g[1])):   # closest to complete first
            for s in missing: want(s, f.path)
        photos = None
        if not listing.complete:            # no trustworthy file list: look for photos by their JPEG start
            photos = find_photos(img, m)
            for s0, _, missing, _ in sorted(photos, key=lambda p: len(p[2])):
                for s in missing: want(s, f'photo at sector {s0}')
        if all_sectors:
            for s in m.missing_sectors(): want(s, 'outside the listed files')
    return m, listing, photos, wanted, why


def sample_good_sectors(m, image_path, n=5):
    """A few sectors the copy has, away from damage and not empty: [(sector, bytes)]."""
    runs = [(a, b) for a, b in m.good_runs() if b - a >= 129]
    if not runs: return []
    picks = [runs[i * len(runs) // n] for i in range(n)] if len(runs) >= n else runs
    out = []
    with open(image_path, 'rb') as img:
        for a, b in dict.fromkeys(picks):
            for s in range((a + b) // 2, min((a + b) // 2 + 16, b - 64)):
                img.seek(s * SS); d = img.read(SS)
                if len(d) == SS and d.count(0) < SS - 64:
                    out.append((s, d)); break
    return out


SIZE_SLACK = 150    # sectors: drives disagree by a few sectors about where the same disc ends


def same_disc(disc, dev, m, dev_sectors=None):
    """Compare a few good sectors of the copy with the disc in the drive. 'same', 'different' or 'unknown'."""
    same = 0
    for s, d in sample_good_sectors(m, disc.image):
        got = plain_read(dev, s)
        if got is None: continue
        if got != d: return 'different'
        same += 1
    if same: return 'same'
    # nothing could be compared: at least the size must fit
    before = disc.info.get('device_sectors')
    if before and dev_sectors and abs(before - dev_sectors) > SIZE_SLACK: return 'different'
    return 'unknown'


def raw_reads_work(disc, drive, m):
    """Can this drive give proven raw reads of this disc? Returns (yes/no, why not)."""
    samples = sample_good_sectors(m, disc.image)
    if not samples: return True, ''
    data = good = same = 0
    for s, d in samples:
        rec = drive.raw_read(s)
        if rec is None: continue
        data += 1
        if R.proven(rec, s):
            good += 1; same += rec[R.DATA] == d
    if not data: return False, 'the drive gives no raw reads of this disc (normal for a DVD)'
    if not good: return False, 'the raw reads cannot be checked: this is not a plain data CD (Mode 1)'
    if same < good: return False, 'raw reads of good sectors differ from the copy: is this the same disc?'
    return True, ''


def _quiet_helper():
    signal.signal(signal.SIGINT, signal.SIG_IGN)    # Ctrl-C is for the main process; it stops the helpers itself
    for s in (signal.SIGTERM, signal.SIGHUP):       # and a helper must simply end when it is told to, without
        signal.signal(s, signal.SIG_DFL)            # the careful shutdown the main process set up for itself
    try: os.nice(10)
    except OSError: pass


def _rebuild_one(job):
    lba, paths = job
    pools = []
    for name, p in paths:
        with open(p, 'rb') as f: pools.append((name, R.split_records(f.read())))
    data, how = R.rebuild_pooled(pools, lba)
    return lba, data, how, sum(len(r) for _, r in pools)


def rebuild_missing(disc, sectors, say, force=False):
    """Try to rebuild sectors from every saved read of every drive. Returns {sector: data}."""
    drives = sorted(d for d in os.listdir(disc.raw) if os.path.isdir(os.path.join(disc.raw, d))) if os.path.isdir(disc.raw) else []
    memo_path = os.path.join(disc.raw, 'tried.json')
    memo = _load_json(memo_path)
    jobs, sig = [], {}
    for s in sectors:
        paths = [(d, os.path.join(disc.raw, d, f'{s}.bin')) for d in drives]
        paths = [(d, p) for d, p in paths if os.path.exists(p) and os.path.getsize(p) >= R.REC]
        if not paths: continue
        sig[s] = {d: os.path.getsize(p) // R.REC for d, p in paths}
        sig[s]['(method)'] = R.METHOD
        if not force and memo.get(str(s)) == sig[s]: continue       # same reads, same method as last time: same answer
        jobs.append((s, paths))
    found = {}
    if not jobs: return found
    most = max(sum(v for k, v in sig[s].items() if k != '(method)') for s, _ in jobs)
    say(f'Rebuilding {count(len(jobs), "sector")} from the saved reads (up to {most:,} reads each; '
        + ('seconds' if most < 300 else 'up to a minute' if most < 1500 else 'several minutes') + ' per sector)...')
    try:
        with multiprocessing.Pool(min(4, os.cpu_count() or 1), _quiet_helper) as pool:
            for lba, data, how, n in pool.imap_unordered(_rebuild_one, jobs):
                if data is not None:
                    found[lba] = data; memo.pop(str(lba), None)
                    say(f'  sector {lba}: {how}')
                else:
                    memo[str(lba)] = sig[lba]
    finally:        # also when stopped half way: remember what was tried
        with open(memo_path + '.new', 'w') as f: json.dump(memo, f)
        os.replace(memo_path + '.new', memo_path)
    say(f'  rebuilt {len(found)} of {len(jobs)}')
    return found


def copy_state(m):
    total, good = m.total_sectors, m.good_count()
    return f'{good:,} of {total:,} sectors ({100 * good / total:.2f}%)' if total else 'nothing yet'


def finish(disc, all_sectors=False):
    """Write the files out and print the summary."""
    m, listing, photos, wanted, why = look(disc, all_sectors)
    say = disc.say
    lines = ['', f'Disc: {os.path.basename(disc.dir)}', f'Copy: {copy_state(m)}  ->  {disc.image}']
    with open(disc.image, 'rb') as img:
        complete, incomplete, failed = export(img, m, listing.files, disc.dir)
    if listing.kind:
        lines.append(f'File list: {listing.kind}, {len(listing.files)} files' + ('' if listing.complete else
                     f' (the list itself has {len(listing.unread_dir_sectors)} unread sectors: files may be missing from it)'))
        lines.append(f'  whole files:      {len(complete):6}  ->  {os.path.join(disc.dir, "files")}')
        lines.append(f'  files with gaps:  {len(incomplete):6}' + (f'  ->  {os.path.join(disc.dir, "incomplete")}' if incomplete else ''))
        for f, rel, missing, _ in sorted(incomplete, key=lambda r: len(r[2]))[:12]:
            lines.append(f'      {rel}: {len(missing)} of {len(f.sectors())} sectors missing')
        if len(incomplete) > 12: lines.append(f'      ... and {len(incomplete) - 12} more')
        if incomplete: lines.append(f'  full list: {os.path.join(disc.dir, "incomplete.tsv")} (gaps are filled with zeros)')
        if any(rel.lower().endswith(('.jpg', '.jpeg')) for _, rel, _, _ in incomplete):
            lines.append('  photos with gaps come out grey or shifted; most can be repaired, for example on https://memories.repair/?from=disc-rescue')
        if listing.bad_entries: lines.append(f'  {listing.bad_entries} damaged entries in the file list were left out')
        if failed:
            lines.append(f'  {len(failed)} files could NOT be written out (they are still in the copy). First problem: '
                         f'{failed[0][0]}: {failed[0][1]}')
    else:
        lines.append('File list: none could be read from the copy')
    if photos is not None:
        with open(disc.image, 'rb') as img:
            d = export_found_photos(img, m, photos, disc.dir)
        whole = sum(1 for p in photos if p[3])
        lines.append(f'Photos found by their JPEG start: {whole} whole, {len(photos) - whole} with gaps  ->  {d}')
    left = len(m.missing_sectors())
    if wanted:
        lines.append(f'Still missing: {count(len(wanted), "sector")} inside files' + (f' ({left:,} on the whole disc)' if left != len(wanted) else ''))
        lines.append('To go on: put the same disc in (this drive or another one) and run the same command again.')
    elif left:
        lines.append(f'Every listed file is whole. {count(left, "sector")} outside the files could not be read (add --all-sectors to try them too).')
    else:
        lines.append('The whole disc is copied.')
    say('\n'.join(lines))
    with open(os.path.join(disc.dir, 'summary.txt'), 'w', encoding='utf-8') as f: f.write('\n'.join(lines[1:]) + '\n')
    return wanted


def give_to_user(folder, deep=True):
    """Under sudo the results would belong to root: hand them to the person who ran the command."""
    try: uid, gid = int(os.environ['SUDO_UID']), int(os.environ['SUDO_GID'])
    except (KeyError, ValueError): return
    for root, dirs, files in os.walk(folder):
        for n in [root] + [os.path.join(root, f) for f in files]:
            try: os.lchown(n, uid, gid)
            except OSError: pass
        if not deep: break


def ddrescue(disc, dev, nbytes, extra):
    cmd = ['ddrescue', '-b', '2048', '-d', *extra, '-s', str(nbytes), dev, disc.image, disc.map]
    disc.say('$ ' + ' '.join(cmd))
    p = subprocess.Popen(cmd)
    try:
        return p.wait()
    except KeyboardInterrupt:
        # ddrescue finishes the read it is in (on a bad spot that can take a minute), saves its map and
        # stops by itself. Killing it earlier would lose track of what it has read since its last save.
        show('\nStopping: waiting for ddrescue to finish its current read and save its map...')
        try: p.send_signal(signal.SIGINT)       # in case only this program got the signal, not ddrescue
        except OSError: pass
        try:
            p.wait(timeout=300)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            p.kill(); p.wait()
        raise


def domain_text(sectors, total):
    """A ddrescue domain map: of `total` sectors, only `sectors` may be read."""
    lines, pos = ['# Domain for the slow pass, written by disc-rescue', '0x00000000     +'], 0
    def block(a, b, c):
        if b > a: lines.append(f'0x{a * SS:08X}  0x{(b - a) * SS:08X}  {c}')
    runs = []
    for s in sorted(set(x for x in sectors if 0 <= x < total)):
        if runs and runs[-1][1] == s: runs[-1][1] = s + 1
        else: runs.append([s, s + 1])
    for a, b in runs:
        block(pos, a, '?'); block(a, b, '+'); pos = b
    block(pos, total, '?')
    return '\n'.join(lines) + '\n'


def check_drive(dev):
    if not os.path.exists(dev): sys.exit(f'{dev} does not exist. Which drive? Try: ls /dev/sr*')
    if not stat.S_ISBLK(os.stat(dev).st_mode): sys.exit(f'{dev} is not a disc drive. Drives are called /dev/sr0, /dev/sr1, ...')
    if not os.access(dev, os.R_OK | os.W_OK): sys.exit(f'No access to {dev}. Run with sudo.')


def _folders_of_size(out, dev_sectors, unlabelled_only=False):
    """Disc folders in `out` whose disc is about this size (drives disagree by a few sectors)."""
    found = []
    for d in sorted(os.listdir(out)) if os.path.isdir(out) else []:
        info = _load_json(os.path.join(out, d, 'disc.json'))
        if not info: continue
        if unlabelled_only and (info.get('label') or info.get('created')): continue
        if abs(info.get('device_sectors', -10**9) - dev_sectors) <= SIZE_SLACK: found.append(os.path.join(out, d))
    return found


def pick_folder(out, ident, dev_sectors, forced):
    if forced: return os.path.join(out, re.sub(r'[^A-Za-z0-9._-]', '_', forced))
    if ident:
        label, date, _ = ident
        name = re.sub(r'[^A-Za-z0-9._-]', '_', '_'.join(x for x in (label, date) if x)).strip('._') or f'disc_{dev_sectors}'
        named = os.path.join(out, name)
        # the label may have been unreadable on an earlier run of the same disc
        earlier = _folders_of_size(out, dev_sectors, unlabelled_only=True)
        return earlier[0] if not os.path.isdir(named) and len(earlier) == 1 else named
    # no label this time: a disc of this size that was started before (in any drive) is taken to be this one;
    # the comparison of the disc with the copy, later, catches a wrong guess
    earlier = _folders_of_size(out, dev_sectors)
    return earlier[0] if len(earlier) == 1 else os.path.join(out, f'unknown_{dev_sectors}')


def cmd_rescue(a):
    if not shutil.which('ddrescue'):
        sys.exit('ddrescue is not installed. Debian/Ubuntu: apt install gddrescue sdparm   Fedora/Arch: ddrescue sdparm')
    dev, out = a.drive, os.path.abspath(a.folder)
    check_drive(dev)
    have_sdparm = bool(shutil.which('sdparm'))
    # a closed terminal or a plain `kill` must end the run the same careful way as Ctrl-C: the drive's
    # "return data anyway" setting has to be switched off again, and ddrescue has to save its map
    def stop(signum, frame): raise KeyboardInterrupt
    before = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGHUP)}

    made_out = not os.path.isdir(out)
    dev_sectors = wait_for_disc(dev)
    slow_down(dev)
    ident = disc_identity(plain_read(dev, 16, 90))
    session = last_session_start(dev)
    disc = Disc(pick_folder(out, ident, dev_sectors, a.name))
    os.makedirs(disc.dir, exist_ok=True)
    say = disc.say
    say(f'--- disc-rescue {__version__}, drive {dev}, folder {disc.dir}')
    drive = Drive(dev)
    drive_name = drive.name()
    if not disc.info:
        vol = ident[2] if ident else 0
        disc.info = {'label': ident[0] if ident else '', 'created': ident[1] if ident else '',
                     'device_sectors': dev_sectors, 'last_session_start': session,
                     'copy_sectors': vol if 0 < vol <= dev_sectors and not session else dev_sectors, 'drives': []}
    say(f'Disc: "{disc.info["label"] or "no label"}" {disc.info["created"]}, {disc.info["copy_sectors"]:,} sectors '
        f'({disc.info["copy_sectors"] * SS / 1e6:.0f} MB). Drive: {drive_name}')

    rrc0 = drive.get_setting('RRC') if have_sdparm else None
    normal = {'DCR': 0, 'RRC': rrc0} if rrc0 is not None else {'DCR': 0}    # the drive as ordinary reads need it
    wrong_disc, stage = False, 'start'
    try:
        if have_sdparm: drive.set_settings(DCR=0)       # ordinary reads must never hand back unchecked data
        if disc.has_copy():
            m = disc.open_map()
            verdict = same_disc(disc, dev, m, dev_sectors)
            if verdict == 'different':
                wrong_disc = True
                sys.exit(f'The disc in the drive is not the disc copied in {disc.dir} (same label or size, other data).\n'
                         'The copy was not touched. Use --name NEWNAME to start a separate copy.')
            say(f'Continuing an earlier copy: {copy_state(m)}' + ('' if verdict == 'same' else ' (could not compare the disc with it)'))
        if drive_name not in disc.info.setdefault('drives', []): disc.info['drives'].append(drive_name)
        disc.info.setdefault('device_sectors', dev_sectors)
        disc.save_info()

        # 1. the ordinary copy: a fast pass that skips the bad spots. The slow part (going through the bad
        #    spots with three retries each) comes right after it, or after the raw reads: see below.
        nbytes = disc.info['copy_sectors'] * SS
        copied_by = disc.info.setdefault('copied_by', [])
        again = 'ddrescue stopped with an error. Run the same command again to continue.'
        retries_due = False
        if disc.has_copy() and not disc.open_map().missing_sectors():
            pass
        elif a.skip_copy and disc.has_copy():
            say('Leaving the ordinary copy as it is (--skip-copy).')
        elif drive_name in copied_by and disc.has_copy() and not a.retry_copy:
            say('This drive already made its ordinary copy passes of this disc (--retry-copy repeats them).')
        else:
            stage = 'copy 1'
            say('Copying the disc, fast pass (bad spots are skipped for now)...')
            if ddrescue(disc, dev, nbytes, ['-n']): sys.exit(again)
            retries_due = bool(disc.open_map().missing_sectors())
            if not retries_due: copied_by.append(drive_name); disc.save_info()

        def retry_pass(only=None):
            """The slow pass. only: the sectors to go through (those inside files), or None for every bad spot."""
            nonlocal stage
            if have_sdparm:
                drive.set_settings(**normal)
                if drive.get_setting('DCR') not in (0, None):       # never an ordinary read with unchecked data
                    say('The drive did not switch "return data anyway" off again: no ordinary reads now. '
                        'Run the same command again for them.')
                    return
            stage = 'copy 2'
            extra = ['-r3']
            if only is None:
                say('Copying, slow pass: every bad spot once more, sector by sector, then three more tries. On a badly '
                    'damaged disc this can take many hours; Ctrl-C is safe, and --skip-copy leaves this pass out.')
            else:
                # ddrescue's "domain": a map that marks the only parts it may read
                domain = os.path.join(disc.dir, 'slow-pass.domain')
                with open(domain, 'w') as f: f.write(domain_text(only, disc.info['copy_sectors']))
                extra += ['-m', domain]
                say(f'Copying, slow pass: the {count(len(only), "sector")} that files still miss, once more and then '
                    'three more tries. Bad spots in no file are left alone (--retry-copy goes through all of them). '
                    'This can take about a minute per sector; Ctrl-C is safe, and --skip-copy leaves this pass out.')
            if ddrescue(disc, dev, nbytes, extra): sys.exit(again)
            copied_by.append(drive_name); disc.save_info()

        # On a data CD with a readable file list the raw reads come first: they go for the sectors inside
        # files, closest-to-complete files first, need about a third of the time per bad sector, prove every
        # sector they deliver, and their reads are kept for the rebuild. The slow pass then follows only when
        # files still have gaps. Everything else (a DVD, no file list, raw reads switched off) gets the slow
        # pass straight away, because it is all there is.
        m, listing, photos, wanted, why = look(disc, a.all_sectors)
        can_deep = bool(wanted) and have_sdparm and not a.no_deep
        # With a complete file list the slow pass goes only through the sectors inside files: what is in no
        # file is not worth hours of retries. Without one nobody knows where the files are, so it takes all.
        left_out = ('Every file is whole now, so the slow pass over the remaining bad spots is left out '
                    '(--retry-copy makes it; --all-sectors also reads what is in no file).')
        def slow_pass():
            if a.retry_copy or not listing.complete: retry_pass()
            elif wanted: retry_pass(wanted)
            else:
                say(left_out); copied_by.append(drive_name); disc.save_info()
        if retries_due and not (can_deep and listing.complete and raw_reads_work(disc, drive, m)[0]):
            slow_pass(); retries_due = False
            m, listing, photos, wanted, why = look(disc, a.all_sectors)
        say(f'Ordinary copy: {copy_state(m)}')

        # 2. raw reads of what the files still miss, rebuilt from all saved reads, round after round
        stage = 'deep'
        if wanted and a.no_deep:
            say(f'{count(len(wanted), "sector")} inside files still missing. Deep reads are switched off (--no-deep).')
        elif wanted and not have_sdparm:
            say(f'{count(len(wanted), "sector")} inside files still missing. The deep reads need sdparm, which is not installed.')
        elif wanted:
            deep(disc, drive, drive_name, a, say)

        # 3. the slow pass, when it was put off
        if retries_due:
            m, listing, photos, wanted, why = look(disc, a.all_sectors)
            slow_pass()
    except DiscLeft:
        say('The disc left the drive (or the drive dropped out). Stopping here; everything read so far is saved.')
    except KeyboardInterrupt:
        say('Stopped. Everything read so far is saved; run the same command again to continue.'
            + (' Add --skip-copy to leave the slow copy pass out.' if stage == 'copy 2' else ''))
    finally:
        # the drive first, and nothing may interrupt that: its "return data anyway" setting must not stay on
        held = {s: signal.signal(s, signal.SIG_IGN) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        if have_sdparm:
            drive.set_settings(**normal)
        drive.close()
        for s, h in held.items(): signal.signal(s, h)
        try:
            if disc.has_copy() and not wrong_disc: finish(disc, a.all_sectors)
        except KeyboardInterrupt:
            say('Stopped while writing the files out. Nothing is lost: "disc-rescue export" writes them out again.')
        give_to_user(disc.dir)
        if made_out: give_to_user(out, deep=False)
        for s, h in before.items(): signal.signal(s, h)


def deep(disc, drive, drive_name, a, say):
    def raw_mode(): drive.set_settings(DCR=1, RRC=1)    # "return the data anyway", one retry
    raw_mode()
    if drive.get_setting('DCR') != 1:
        say('This drive does not accept the "return data anyway" setting; raw reads of bad spots may give nothing.')
    ok, why_not = raw_reads_work(disc, drive, disc.open_map())
    if not ok:
        say(f'Deep reads skipped: {why_not}.')
        return
    # reads saved earlier (an interrupted run, another drive) may already be enough
    m, listing, photos, wanted, why = look(disc, a.all_sectors)
    apply_sectors(disc.image, disc.map, rebuild_missing(disc, wanted, say), disc.backups)
    rawdir, dead = os.path.join(disc.raw, drive_name), set()
    for rnd in range(1, a.rounds + 1):
        m, listing, photos, wanted, why = look(disc, a.all_sectors)
        todo = [s for s in wanted if s not in dead]
        if not todo: break
        files = len({why[s] for s in todo})
        say(f'Deep reads, round {rnd} of {a.rounds}: {count(len(todo), "missing sector")} in {count(files, "file")}, up to '
            f'{a.reads} raw reads each. Files closest to complete come first; stopping with Ctrl-C is safe at any time.')
        raw_mode()      # a drive reset turns the setting off, so set it again before every round
        t0 = time.time()
        quiet = {'clean': 0, 'said': t0}        # sectors that read cleanly at once get one line now and then, not one each
        def report(i, n, lba, got, fails, proved):
            now = time.time()
            if proved and got == 1 and not fails:
                quiet['clean'] += 1
                if now - quiet['said'] < 15 and i < n: return
                say(f'  [{i}/{n}] {count(quiet["clean"], "more sector")} read cleanly at the first try   {int(now - t0)} s')
            else:
                what = f'proven at read {got}' if proved else (f'{count(got, "read")} saved' if got else 'no data')
                before = f' (after {count(quiet["clean"], "sector")} that read cleanly)' if quiet['clean'] else ''
                say(f'  [{i}/{n}] sector {lba} ({why[lba]}): {what}{before}   {int(now - t0)} s')
            quiet['clean'], quiet['said'] = 0, now
        found, gone = {}, set()
        try:
            capture(drive, todo, a.reads, rawdir, set(m.missing_sectors()), m.total_sectors,
                    spoil=a.spoil, report=report, raw_mode=raw_mode, found=found, dead=gone)
        finally:        # also when the round is stopped half way: what is proven goes into the copy
            written = apply_sectors(disc.image, disc.map, found, disc.backups)
        dead |= gone
        rebuilt = rebuild_missing(disc, [s for s in todo if s not in found], say)
        written += apply_sectors(disc.image, disc.map, rebuilt, disc.backups)
        say(f'Round {rnd}: {count(len(found), "sector")} proven by a single read, {len(rebuilt)} rebuilt from several, '
            f'{len(todo) - len(written)} still missing' + (f' ({len(gone)} gave no data at all)' if gone else '') + '.')


def open_disc(folder):
    disc = Disc(folder)
    if not disc.has_copy(): sys.exit(f'{folder} has no disc copy (disc.iso and disc.map).')
    return disc


def cmd_status(a):
    disc = open_disc(a.discfolder)
    m, listing, photos, wanted, why = look(disc, False)
    show(f'Copy: {copy_state(m)}')
    if listing.kind:
        gaps = sorted(((f, file_gaps(f, m)[0]) for f in listing.files), key=lambda g: len(g[1]))
        gaps = [g for g in gaps if g[1]]
        show(f'File list: {listing.kind}, {len(listing.files)} files, {len(listing.files) - len(gaps)} whole, {len(gaps)} with gaps'
              + ('' if listing.complete else f'; the list itself has {len(listing.unread_dir_sectors)} unread sectors'))
        for f, missing in gaps: show(f'  {f.path}\t{f.size} bytes\t{len(missing)} of {len(f.sectors())} sectors missing')
    else:
        show('File list: none could be read from the copy')
    if photos is not None:
        show(f'Photos found by their JPEG start: {sum(1 for p in photos if p[3])} whole, {sum(1 for p in photos if not p[3])} with gaps')
    reads = {}
    for d in sorted(os.listdir(disc.raw)) if os.path.isdir(disc.raw) else []:
        p = os.path.join(disc.raw, d)
        if os.path.isdir(p): reads[d] = sum(os.path.getsize(os.path.join(p, f)) // R.REC for f in os.listdir(p) if f.endswith('.bin'))
    for d, n in reads.items(): show(f'Saved raw reads from {d}: {n:,}')
    show(f'Missing sectors worth reading: {len(wanted):,} (whole disc: {len(m.missing_sectors()):,})')


def cmd_rebuild(a):
    disc = open_disc(a.discfolder)
    m, listing, photos, wanted, why = look(disc, True)
    rebuilt = rebuild_missing(disc, wanted, disc.say, force=a.again)
    written = apply_sectors(disc.image, disc.map, rebuilt, disc.backups)
    disc.say(f'{count(len(written), "sector")} written into the copy.')
    finish(disc)


def cmd_export(a):
    finish(open_disc(a.discfolder))


def main(argv=None):
    p = argparse.ArgumentParser(prog='disc-rescue', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--version', action='version', version=__version__)
    sub = p.add_subparsers(dest='command', required=True)
    r = sub.add_parser('rescue', help='copy the disc in the drive, re-read what files still miss, write the files out')
    r.add_argument('folder', help='where to keep the discs; each disc gets its own folder inside')
    r.add_argument('--drive', default='/dev/sr0', help='the drive (default /dev/sr0)')
    r.add_argument('--name', help='folder name for this disc (default: its label and date)')
    r.add_argument('--no-deep', action='store_true', help='only the ordinary copy, no raw reads')
    r.add_argument('--reads', type=int, default=8, help='raw reads per missing sector in one round (default 8)')
    r.add_argument('--rounds', type=int, default=3, help='rounds of raw reads (default 3)')
    r.add_argument('--retry-copy', action='store_true', help='repeat the ordinary copy passes in a drive that already made them')
    r.add_argument('--skip-copy', action='store_true', help='leave the ordinary copy as it is and go on to the raw reads '
                   '(for when the second copy pass was stopped because it took too long)')
    r.add_argument('--all-sectors', action='store_true', help='also read missing sectors that are in no listed file')
    r.add_argument('--spoil', type=int, default=2000, help='read this many sectors away between two reads of a sector, '
                   'so the drive cannot hand back a remembered read (default 2000; 0 = off)')
    r.set_defaults(run=cmd_rescue)
    for name, fn, text in (('status', cmd_status, 'what the copy has and which files still have gaps'),
                           ('rebuild', cmd_rebuild, 'rebuild sectors from the saved raw reads of all drives (no drive needed)'),
                           ('export', cmd_export, 'write the files out of the copy again')):
        s = sub.add_parser(name, help=text)
        s.add_argument('discfolder', help='the folder of one disc')
        if name == 'rebuild': s.add_argument('--again', action='store_true', help='also retry sectors whose reads have not changed')
        s.set_defaults(run=fn)
    a = p.parse_args(argv)
    try:
        a.run(a)
    except KeyboardInterrupt:
        sys.exit('\nStopped.')


if __name__ == '__main__':
    main()
