"""A whole rescue, start to finish, on a simulated damaged disc in a simulated drive.

The drive, ddrescue and sdparm are stand-ins (see helpers.py); everything else is the real program.
"""
import contextlib, functools, hashlib, io, json, os, random, shutil, tempfile, unittest
from unittest import mock

from helpers import SS, SimDisc, SimDrive, fake_jpeg, make_iso, read_map_status, sim_ddrescue, slurp
from discrescue import capture as capture_module, cli


class RescueTests(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp(prefix='discrescue-test-')
        self.addCleanup(shutil.rmtree, self.out, True)
        rng = random.Random(11)
        self.files = {f'Suvi 2005/pilt {i:02d}.jpg': fake_jpeg(rng, 30000 + 1000 * i) for i in range(8)}
        self.files['loe mind.txt'] = b'tere'
        self.files['video.avi'] = bytes(rng.randrange(256) for _ in range(SS * 400))
        self.image, self.at = make_iso(self.files, tail=2)      # the drive reports 2 sectors more than the data
        self.volume = len(self.image) // SS - 2
        self.folder = os.path.join(self.out, 'TESTDISC_2005-07-15')

    def sector(self, name, k): return self.at[name][0] + k

    def run_cli(self, sim, *args):
        """Run the program against the simulated drive. Returns everything it printed."""
        patches = [mock.patch.object(cli, 'Drive', lambda dev: SimDrive(sim)),
                   mock.patch.object(cli, 'wait_for_disc', lambda dev: sim.sectors),
                   mock.patch.object(cli, 'slow_down', lambda dev: None),
                   mock.patch.object(cli, 'plain_read', lambda dev, lba, timeout=120: sim.plain(lba, True)),
                   mock.patch.object(cli, 'last_session_start', lambda dev: 0),
                   mock.patch.object(cli, 'ddrescue', sim_ddrescue(sim)),
                   mock.patch.object(cli, 'check_drive', lambda dev: None),
                   mock.patch.object(cli, 'capture', functools.partial(capture_module.capture, wait=0)),
                   mock.patch.object(cli.shutil, 'which', lambda name: '/usr/bin/' + name)]
        buf = io.StringIO()
        with contextlib.ExitStack() as st:
            for p in patches: st.enter_context(p)
            st.enter_context(contextlib.redirect_stdout(buf))
            try: cli.main(list(args))
            except SystemExit as e: buf.write(f'\nEXIT: {e}\n')
        return buf.getvalue()

    def rescue(self, sim, *args):
        return self.run_cli(sim, 'rescue', self.out, '--drive', '/dev/sim', *args)

    def check_copy_is_true(self, folder=None):
        """Nothing wrong may ever be in the copy: every sector the map calls good equals the real disc."""
        folder = folder or self.folder
        image, status = slurp(os.path.join(folder, 'disc.iso')), read_map_status(os.path.join(folder, 'disc.map'))
        for s, c in enumerate(status):
            if c == '+': self.assertEqual(image[s * SS:(s + 1) * SS], self.image[s * SS:(s + 1) * SS], f'sector {s}')
        return status

    def exported(self, kind, name, folder=None):
        return slurp(os.path.join(folder or self.folder, kind, name))

    def test_healthy_disc(self):
        sim = SimDisc(self.image)
        out = self.rescue(sim)
        self.assertIn('The whole disc is copied.', out)
        self.assertNotIn('Deep reads', out)
        for name, data in self.files.items(): self.assertEqual(self.exported('files', name), data)
        info = json.loads(slurp(os.path.join(self.folder, 'disc.json')))
        self.assertEqual((info['label'], info['created'], info['copy_sectors'], info['device_sectors']),
                         ('TESTDISC', '2005-07-15', self.volume, self.volume + 2))
        self.assertEqual(sim.settings['DCR'], 0)
        self.assertEqual(sim.raw_reads, {})
        self.assertIn('The whole disc is copied.', self.run_cli(sim, 'export', self.folder))
        self.assertIn('Missing sectors worth reading: 0 (whole disc: 0)', self.run_cli(sim, 'status', self.folder))

    def damaged(self):
        return {self.sector('Suvi 2005/pilt 03.jpg', 2): 'noisy',          # needs several raw reads put together
                self.sector('Suvi 2005/pilt 03.jpg', 5): ('lucky', 3),     # the third raw read is clean
                self.sector('Suvi 2005/pilt 05.jpg', 1): 'dead',           # never gives anything
                self.sector('Suvi 2005/pilt 06.jpg', 3): 'retry',          # the ordinary retries get it
                self.sector('video.avi', 200): 'noisy'}

    def test_damaged_disc_then_again_then_another_drive(self):
        bad = self.damaged()
        sim = SimDisc(self.image, bad)
        sim.settings['RRC'] = 5
        out = self.rescue(sim, '--reads', '8', '--rounds', '2')
        status = self.check_copy_is_true()
        dead = self.sector('Suvi 2005/pilt 05.jpg', 1)
        self.assertEqual([s for s in range(self.volume) if status[s] != '+'], [dead])
        # the raw reads come before the slow copy pass, so they also meet the sector the slow pass would have read
        self.assertIn('Deep reads, round 1 of 2: 5 missing sectors in 4 files', out)
        self.assertIn('2 sectors proven by a single read, 2 rebuilt from several, 1 still missing (1 gave no data at all)', out)
        self.assertLess(out.index('Deep reads'), out.index('Copying, slow pass'))      # one sector is still missing: it runs
        self.assertNotIn('round 2', out)                    # the only sector left gave no data: no point in another round
        self.assertIn('Still missing: 1 sector inside files', out)
        for name, data in self.files.items():
            if name != 'Suvi 2005/pilt 05.jpg': self.assertEqual(self.exported('files', name), data, name)
        want = bytearray(self.files['Suvi 2005/pilt 05.jpg']); want[SS:2 * SS] = bytes(SS)
        self.assertEqual(self.exported('incomplete', 'Suvi 2005/pilt 05.jpg'), bytes(want))
        self.assertFalse(os.path.exists(os.path.join(self.folder, 'files', 'Suvi 2005/pilt 05.jpg')))
        rows = slurp(os.path.join(self.folder, 'incomplete.tsv')).decode().splitlines()
        self.assertEqual(len(rows), 2); self.assertEqual(rows[1].split('\t')[6], str(dead))
        # the drive is left as it was found: "return data anyway" off, its retry count back
        self.assertEqual(sim.settings, {'DCR': 0, 'RRC': 5})
        self.assertIn({'DCR': 1, 'RRC': 1}, sim.log)
        raw = os.path.join(self.folder, 'raw', 'SIM_Drive-1')
        self.assertEqual(sorted(os.listdir(raw)), sorted(f'{s}.bin' for s, k in bad.items() if k != 'dead'))
        self.assertEqual(os.path.getsize(os.path.join(raw, f"{self.sector('Suvi 2005/pilt 03.jpg', 5)}.bin")), 3 * 2646)

        # the same disc in the same drive again: no second ordinary copy, nothing breaks, nothing changes
        before = hashlib.sha1(slurp(os.path.join(self.folder, 'disc.iso'))).hexdigest()
        out = self.rescue(sim, '--reads', '8', '--rounds', '2')
        self.assertIn('Continuing an earlier copy', out)
        self.assertIn('This drive already made its ordinary copy passes', out)
        self.assertIn('Still missing: 1 sector inside files', out)
        self.assertEqual(hashlib.sha1(slurp(os.path.join(self.folder, 'disc.iso'))).hexdigest(), before)

        # another drive reads the last sector, badly: its reads are saved apart and the sector is rebuilt
        sim2 = SimDisc(self.image, {dead: 'noisy'}, seed=5, name='SIM_Drive-2')
        out = self.rescue(sim2, '--reads', '8', '--rounds', '2')
        self.assertIn('The whole disc is copied.', out)
        self.check_copy_is_true()
        self.assertEqual(self.exported('files', 'Suvi 2005/pilt 05.jpg'), self.files['Suvi 2005/pilt 05.jpg'])
        self.assertFalse(os.path.exists(os.path.join(self.folder, 'incomplete', 'Suvi 2005/pilt 05.jpg')))
        self.assertEqual(sorted(os.listdir(os.path.join(self.folder, 'raw'))), ['SIM_Drive-1', 'SIM_Drive-2', 'tried.json'])
        info = json.loads(slurp(os.path.join(self.folder, 'disc.json')))
        self.assertEqual((info['drives'], info['copied_by']), (['SIM_Drive-1', 'SIM_Drive-2'], ['SIM_Drive-1', 'SIM_Drive-2']))
        self.assertEqual(os.listdir(self.out), ['TESTDISC_2005-07-15'])

    def test_another_disc_with_the_same_label_is_refused(self):
        self.rescue(SimDisc(self.image))
        before = {n: hashlib.sha1(slurp(os.path.join(self.folder, n))).hexdigest() for n in ('disc.iso', 'disc.map', 'disc.json')}
        rng = random.Random(99)
        other = dict(self.files); other['video.avi'] = bytes(rng.randrange(256) for _ in range(SS * 400))
        image2, _ = make_iso(other, tail=2)
        out = self.rescue(SimDisc(image2))
        self.assertIn('is not the disc copied in', out)
        after = {n: hashlib.sha1(slurp(os.path.join(self.folder, n))).hexdigest() for n in before}
        self.assertEqual(after, before)
        # with --name it gets its own folder
        out = self.rescue(SimDisc(image2), '--name', 'teine plaat')
        self.assertIn('The whole disc is copied.', out)
        self.assertEqual(slurp(os.path.join(self.out, 'teine_plaat', 'files', 'video.avi')), other['video.avi'])

    def test_disc_leaves_the_drive_during_the_deep_reads(self):
        first, second = self.sector('Suvi 2005/pilt 03.jpg', 5), self.sector('Suvi 2005/pilt 05.jpg', 1)
        sim = SimDisc(self.image, {first: ('lucky', 2), second: 'noisy', second + 1: 'noisy'})
        def gone(lba, n):
            if lba == second: sim.present = False
        sim.on_raw = gone
        out = self.rescue(sim, '--reads', '8', '--spoil', '0')
        self.assertIn('The disc left the drive', out)
        status = self.check_copy_is_true()
        self.assertEqual(status[first], '+')                # proven before the disc left: it is in the copy
        self.assertEqual(self.exported('files', 'Suvi 2005/pilt 03.jpg'), self.files['Suvi 2005/pilt 03.jpg'])
        self.assertIn('Still missing: 2 sectors inside files', out)
        # put back in: it carries on and finishes
        sim.present, sim.on_raw = True, None
        out = self.rescue(sim, '--reads', '8')
        self.assertIn('The whole disc is copied.', out)
        self.check_copy_is_true()

    def test_stopped_with_ctrl_c_during_the_deep_reads(self):
        first, second = self.sector('Suvi 2005/pilt 03.jpg', 5), self.sector('Suvi 2005/pilt 05.jpg', 1)
        sim = SimDisc(self.image, {first: ('lucky', 2), second: 'noisy', second + 1: 'noisy'})
        def stop(lba, n):
            if lba == second and n == 3: raise KeyboardInterrupt
        sim.on_raw = stop
        out = self.rescue(sim, '--reads', '8', '--spoil', '0')
        self.assertIn('Stopped. Everything read so far is saved', out)
        status = self.check_copy_is_true()
        self.assertEqual(status[first], '+')
        self.assertEqual(sim.settings['DCR'], 0)            # never left switched on
        self.assertTrue(os.path.exists(os.path.join(self.folder, 'summary.txt')))
        # the two reads of the interrupted sector were kept and count towards the next try
        self.assertEqual(os.path.getsize(os.path.join(self.folder, 'raw', 'SIM_Drive-1', f'{second}.bin')), 2 * 2646)

    def test_no_file_list_photos_are_found_by_their_start(self):
        first_file = min(e for e, z in self.at.values())
        bad = {s: 'dead' for s in range(16, first_file)}    # descriptors and both file lists: gone for good
        hole = self.sector('Suvi 2005/pilt 02.jpg', 4)
        bad[hole] = 'noisy'
        sim = SimDisc(self.image, bad)
        out = self.rescue(sim, '--reads', '8', '--rounds', '1')
        folder = os.path.join(self.out, f'unknown_{sim.sectors}')
        self.assertTrue(os.path.isdir(folder), out)
        self.assertIn('File list: none could be read from the copy', out)
        self.assertIn('Photos found by their JPEG start: 8 whole, 0 with gaps', out)
        self.assertLess(out.index('Copying, slow pass'), out.index('Deep reads'))      # no file list: the slow pass first
        self.check_copy_is_true(folder)
        for i in range(8):
            name = f'Suvi 2005/pilt {i:02d}.jpg'
            self.assertEqual(self.exported('found-photos', f'ok_{self.at[name][0]:06d}.jpg', folder), self.files[name])
        # the same disc in a drive that sees it 2 sectors shorter: the same folder, not a new copy
        sim2 = SimDisc(self.image, bad, device_sectors=sim.sectors - 2, name='SIM_Drive-2')
        out = self.rescue(sim2, '--reads', '2', '--rounds', '1')
        self.assertEqual(os.listdir(self.out), [f'unknown_{sim.sectors}'])
        self.assertIn('Continuing an earlier copy', out)

    def test_slow_pass_after_the_raw_reads_and_only_when_needed(self):
        # a sector only the ordinary retries can read: the slow pass after the raw reads gets it
        only_ordinary = self.sector('Suvi 2005/pilt 01.jpg', 2)
        sim = SimDisc(self.image, {only_ordinary: 'ordinary', self.sector('Suvi 2005/pilt 03.jpg', 5): ('lucky', 2)})
        out = self.rescue(sim, '--reads', '4', '--rounds', '1')
        self.assertLess(out.index('Deep reads'), out.index('Copying, slow pass'))
        self.assertIn('The whole disc is copied.', out)
        self.check_copy_is_true()
        info = json.loads(slurp(os.path.join(self.folder, 'disc.json')))
        self.assertEqual(info['copied_by'], ['SIM_Drive-1'])
        # every file whole after the raw reads: the slow pass over the rest is left out
        shutil.rmtree(self.folder)
        sim = SimDisc(self.image, {5: 'ordinary', self.sector('Suvi 2005/pilt 03.jpg', 5): ('lucky', 2)})
        out = self.rescue(sim, '--reads', '4', '--rounds', '1')
        self.assertIn('the slow pass over the remaining bad spots is left out', out)
        self.assertNotIn('Copying, slow pass', out)
        self.assertIn('Every listed file is whole. 1 sector outside the files could not be read', out)
        self.assertEqual(self.exported('files', 'Suvi 2005/pilt 03.jpg'), self.files['Suvi 2005/pilt 03.jpg'])
        # and --retry-copy still makes it
        out = self.rescue(sim, '--retry-copy', '--no-deep')
        self.assertIn('Copying, slow pass', out)
        self.assertIn('The whole disc is copied.', out)

    def test_slow_pass_reads_only_the_sectors_inside_files(self):
        in_file, outside = self.sector('Suvi 2005/pilt 01.jpg', 2), 5
        sim = SimDisc(self.image, {in_file: 'ordinary', outside: 'ordinary'})
        out = self.rescue(sim, '--reads', '2', '--rounds', '1')
        self.assertIn('Copying, slow pass: the 1 sector that files still miss', out)
        self.assertEqual([allowed for _, allowed in sim.ddrescue_runs], [None, {in_file}])
        status = self.check_copy_is_true()
        self.assertEqual((status[in_file], status[outside]), ('+', '-'))    # the one in no file was left alone
        self.assertIn('Every listed file is whole. 1 sector outside the files could not be read', out)
        # the drive counts as done with this disc; --all-sectors or --retry-copy still go for the rest
        out = self.rescue(sim, '--reads', '2', '--rounds', '1')
        self.assertIn('This drive already made its ordinary copy passes', out)
        out = self.rescue(sim, '--retry-copy', '--no-deep')
        self.assertEqual(sim.ddrescue_runs[-1][1], None)
        self.assertIn('The whole disc is copied.', out)

    def test_slow_pass_takes_everything_when_there_is_no_file_list(self):
        bad = {s: 'ordinary' for s in (5, 16, 17, self.sector('Suvi 2005/pilt 01.jpg', 2))}
        sim = SimDisc(self.image, bad)
        out = self.rescue(sim, '--reads', '2', '--rounds', '1')
        self.assertIn('Copying, slow pass: every bad spot', out)
        self.assertEqual([allowed for _, allowed in sim.ddrescue_runs], [None, None])
        self.assertIn('The whole disc is copied.', out)

    def test_switches(self):
        bad = {self.sector('Suvi 2005/pilt 03.jpg', 2): 'noisy'}
        sim = SimDisc(self.image, bad)
        out = self.rescue(sim, '--no-deep')
        self.assertIn('Deep reads are switched off', out)
        self.assertEqual(sim.raw_reads, {})
        out = self.rescue(SimDisc(self.image, bad, name='SIM_Drive-2'), '--skip-copy', '--no-deep')
        self.assertIn('Leaving the ordinary copy as it is', out)
        # "rebuild" works from the saved reads alone, and "status" reports them
        sim3 = SimDisc(self.image, bad, name='SIM_Drive-3')
        def stop(lba, n):
            if lba in bad and n == 8: raise KeyboardInterrupt      # 7 reads saved, then stopped before any rebuild
        sim3.on_raw = stop
        self.rescue(sim3, '--reads', '8', '--spoil', '0')
        self.assertIn('Saved raw reads from SIM_Drive-3: 7', self.run_cli(sim3, 'status', self.folder))
        out = self.run_cli(sim3, 'rebuild', self.folder)
        self.assertIn('1 sector written into the copy.', out)
        self.assertIn('The whole disc is copied.', out)
        self.check_copy_is_true()
        self.assertEqual(self.exported('files', 'Suvi 2005/pilt 03.jpg'), self.files['Suvi 2005/pilt 03.jpg'])


if __name__ == '__main__':
    unittest.main()
