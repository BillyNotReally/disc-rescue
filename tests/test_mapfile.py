"""The map of what the copy has. Run all tests with:  python3 -m unittest discover -s tests"""
import os, random, shutil, subprocess, tempfile, unittest

from helpers import SS, map_text, read_map_status, slurp
from discrescue.mapfile import Map, apply_sectors


class MapTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='discrescue-test-')
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, status, name='disc.map'):
        p = os.path.join(self.dir, name)
        with open(p, 'w') as f: f.write(map_text(status))
        return p

    def test_random_maps_against_a_plain_list(self):
        rng = random.Random(7)
        for trial in range(60):
            n = rng.randrange(1, 400)
            status, i = [], 0
            while len(status) < n:
                status += [rng.choice('+-?*/')] * rng.randrange(1, 40)
            status = status[:n]
            m = Map(self.write(status))
            self.assertEqual(m.total_sectors, n)
            self.assertEqual(m.missing_sectors(), [k for k in range(n) if status[k] != '+'])
            self.assertEqual(m.good_count(), status.count('+'))
            for _ in range(20):
                a = rng.randrange(n); c = rng.randrange(1, n - a + 1)
                self.assertEqual(m.missing_in(a, c), [k for k in range(a, a + c) if status[k] != '+'])
                self.assertEqual(m.is_good(a), status[a] == '+')
            # mark some sectors good, save, read back
            picked = rng.sample(range(n), rng.randrange(0, min(n, 30) + 1))
            m.mark_good(picked); m.save()
            want = list(status)
            for k in picked: want[k] = '+'
            self.assertEqual(read_map_status(m.path), want)
            self.assertEqual(Map(m.path).missing_sectors(), [k for k in range(n) if want[k] != '+'])

    def test_copy_shorter_than_the_drive_says(self):
        # ddrescue maps the whole device; a copy limited to the volume leaves the tail as "not tried"
        m = Map(self.write(['+'] * 100 + ['?'] * 2), sectors=100)
        self.assertEqual(m.total_sectors, 100)
        self.assertEqual(m.missing_sectors(), [])
        self.assertEqual(m.good_count(), 100)
        whole = Map(m.path)
        self.assertEqual(whole.total_sectors, 102)
        self.assertEqual(whole.missing_sectors(), [100, 101])

    def test_a_block_that_covers_half_a_sector_is_not_a_good_sector(self):
        p = os.path.join(self.dir, 'odd.map')
        with open(p, 'w') as f:
            f.write('0x0 + 1\n0x00000000  0x00000C00  +\n0x00000C00  0x00001400  -\n')    # good up to byte 3072
        m = Map(p)
        self.assertTrue(m.is_good(0)); self.assertFalse(m.is_good(1))

    def test_apply_writes_only_missing_sectors_and_backs_up_the_map(self):
        status = ['+'] * 10 + ['-'] * 5 + ['+'] * 5
        mp = self.write(status)
        img = os.path.join(self.dir, 'disc.iso')
        with open(img, 'wb') as f: f.write(b'A' * SS * 20)
        done = apply_sectors(img, mp, {3: b'X' * SS, 11: b'B' * SS, 14: b'C' * SS, 12: b'short', 99: b'Z' * SS},
                             os.path.join(self.dir, 'backups'))
        self.assertEqual(done, [11, 14])            # 3 is already good, 12 is not a full sector, 99 is off the disc
        data = slurp(img)
        self.assertEqual(data[3 * SS:4 * SS], b'A' * SS)
        self.assertEqual(data[11 * SS:12 * SS], b'B' * SS)
        self.assertEqual(data[14 * SS:15 * SS], b'C' * SS)
        self.assertEqual(Map(mp).missing_sectors(), [10, 12, 13])
        self.assertEqual(len(os.listdir(os.path.join(self.dir, 'backups'))), 1)

    @unittest.skipUnless(shutil.which('ddrescue') and shutil.which('ddrescuelog'), 'ddrescue is not installed')
    def test_ddrescue_accepts_a_map_this_program_saved(self):
        src = os.path.join(self.dir, 'src.bin'); img = os.path.join(self.dir, 'disc.iso'); mp = os.path.join(self.dir, 'disc.map')
        blob = os.urandom(SS * 300)
        with open(src, 'wb') as f: f.write(blob)
        # a real ddrescue copy of two pieces, so the map has gaps
        for start, count in ((0, 100), (200, 50)):
            subprocess.run(['ddrescue', '-b', '2048', '-i', str(start * SS), '-s', str(count * SS), src, img, mp],
                           check=True, capture_output=True)
        m = Map(mp)
        self.assertEqual(m.missing_sectors(), list(range(100, 200)) + list(range(250, 300)))
        done = apply_sectors(img, mp, {k: blob[k * SS:(k + 1) * SS] for k in (120, 121, 199, 250)})
        self.assertEqual(done, [120, 121, 199, 250])
        out = subprocess.run(['ddrescuelog', '-l?*/-', '-b2048', mp], capture_output=True, text=True, check=True).stdout
        self.assertEqual(sorted(int(x) for x in out.split()), Map(mp).missing_sectors())
        # and ddrescue carries on from it and finishes the copy
        subprocess.run(['ddrescue', '-b', '2048', src, img, mp], check=True, capture_output=True)
        self.assertEqual(Map(mp).missing_sectors(), [])
        self.assertEqual(slurp(img), blob)

    @unittest.skipUnless(shutil.which('ddrescue'), 'ddrescue is not installed')
    def test_ddrescue_keeps_to_a_domain_this_program_wrote(self):
        from discrescue import cli
        tmp = tempfile.mkdtemp(prefix='discrescue-test-'); self.addCleanup(shutil.rmtree, tmp, True)
        src, img, mp, dom = (os.path.join(tmp, n) for n in ('src', 'img', 'map', 'domain'))
        data = os.urandom(200 * SS)
        with open(src, 'wb') as f: f.write(data)
        wanted = [3, 4, 5, 90, 199]
        with open(dom, 'w') as f: f.write(cli.domain_text(wanted + [500], 200))    # 500 is past the end: dropped
        subprocess.run(['ddrescue', '-b', '2048', '-r3', '-m', dom, '-s', str(200 * SS), src, img, mp],
                       check=True, capture_output=True)
        m = Map(mp, 200)
        self.assertEqual([s for s in range(200) if m.is_good(s)], wanted)
        with open(img, 'rb') as f: got = f.read()
        for s in wanted: self.assertEqual(got[s * SS:(s + 1) * SS], data[s * SS:(s + 1) * SS])


if __name__ == '__main__':
    unittest.main()
