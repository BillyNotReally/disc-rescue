"""The file list of a disc copy, writing the files out, and finding photos without a file list."""
import io, os, random, shutil, subprocess, tempfile, unittest

from helpers import SS, fake_jpeg, make_iso, map_text, slurp
from discrescue.export import export, export_found_photos, file_gaps, find_photos, jpeg_end, plain_path, safe_path
from discrescue.iso9660 import disc_identity, list_files
from discrescue.mapfile import Map


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='discrescue-test-')
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.rng = random.Random(3)

    def blob(self, n): return bytes(self.rng.randrange(256) for _ in range(n))

    def map_for(self, image, bad=(), name='disc.map', extra=0):
        n = len(image) // SS
        status = ['-' if s in set(bad) else '+' for s in range(n)] + ['?'] * extra
        p = os.path.join(self.dir, name)
        with open(p, 'w') as f: f.write(map_text(status))
        return Map(p)


class ListingTests(Case):
    def files(self):
        return {'readme.txt': b'hello', 'empty.dat': b'',
                'Fotod 2005/Изображение 001.jpg': self.blob(5000),
                'Fotod 2005/Изображение 002.jpg': self.blob(SS * 3),
                'Fotod 2005/sügis/õhtu.jpg': self.blob(70000)}

    def test_joliet_names_sizes_and_places(self):
        files = self.files()
        image, at = make_iso(files)
        m = self.map_for(image)
        L = list_files(io.BytesIO(image), m.is_good, m.total_sectors)
        self.assertEqual((L.kind, L.complete, L.bad_entries, L.label), ('Joliet', True, 0, 'TESTDISC'))
        got = {f.path: f for f in L.files}
        self.assertEqual(set(got), set(files))
        for p, f in got.items():
            self.assertEqual(f.size, len(files[p]))
            if files[p]: self.assertEqual(f.extents, [at[p]])
        self.assertEqual(disc_identity(image[16 * SS:17 * SS]), ('TESTDISC', '2005-07-15', len(image) // SS))
        self.assertEqual(got['readme.txt'].mtime, 1121419800)        # 15 July 2005 12:30 at UTC+3

    def test_plain_names_when_there_is_no_joliet(self):
        image, at = make_iso({'a.txt': b'x' * 10, 'd/b.txt': b'y' * 3000}, joliet=False)
        m = self.map_for(image)
        L = list_files(io.BytesIO(image), m.is_good, m.total_sectors)
        self.assertEqual(L.kind, 'ISO 9660')
        self.assertEqual(sorted((f.path, f.size) for f in L.files), [('D00001/F00001.DAT', 3000), ('F00000.DAT', 10)])

    def test_a_long_folder_takes_several_sectors(self):
        files = {f'album/Suvepilt number {i:03d} rannas.jpg': self.blob(100 + i) for i in range(120)}
        image, at = make_iso(files)
        m = self.map_for(image)
        L = list_files(io.BytesIO(image), m.is_good, m.total_sectors)
        self.assertEqual({f.path: f.size for f in L.files}, {p: len(d) for p, d in files.items()})

    def test_file_in_two_pieces(self):
        data = self.blob(SS * 6 + 77)
        image, at = make_iso({'big.bin': data, 'z.txt': b'z'}, split={'big.bin': SS * 4})
        m = self.map_for(image)
        L = list_files(io.BytesIO(image), m.is_good, m.total_sectors)
        f = {x.path: x for x in L.files}['big.bin']
        self.assertEqual((f.size, len(f.extents)), (len(data), 2))
        self.assertEqual(len(f.sectors()), 7)
        complete, incomplete, failed = export(io.BytesIO(image), m, L.files, self.dir)
        self.assertEqual(slurp(os.path.join(self.dir, 'files', 'big.bin')), data)

    def test_one_file_list_unreadable_the_other_fills_in(self):
        files = self.files()
        image, at = make_iso(files)
        # the plain list's root folder is sector 19 (the first thing after the descriptors)
        m = self.map_for(image, bad=[19])
        L = list_files(io.BytesIO(image), m.is_good, m.total_sectors)
        self.assertTrue(L.complete)
        self.assertEqual({f.path for f in L.files}, set(files))
        # both lists damaged: says so, and names the sectors to read
        clean = self.map_for(image)
        ok = list_files(io.BytesIO(image), clean.is_good, clean.total_sectors)
        first_file = min(e for e, z in at.values())
        dirs = list(range(19, first_file))
        m = self.map_for(image, bad=dirs)
        L = list_files(io.BytesIO(image), m.is_good, m.total_sectors)
        self.assertFalse(L.complete)
        self.assertTrue(set(L.unread_dir_sectors) and set(L.unread_dir_sectors) <= set(dirs))
        self.assertLess(len(L.files), len(ok.files))

    def test_no_descriptor_at_all(self):
        image, at = make_iso(self.files())
        m = self.map_for(image, bad=range(16, 19))
        L = list_files(io.BytesIO(image), m.is_good, m.total_sectors)
        self.assertEqual((L.kind, L.files), (None, []))
        self.assertEqual(L.unread_dir_sectors, [16, 17, 18])
        self.assertIsNone(disc_identity(None)); self.assertIsNone(disc_identity(bytes(SS)))

    def test_entries_pointing_off_the_disc_are_left_out(self):
        image, at = make_iso({'a.bin': self.blob(SS * 10), 'b.bin': self.blob(SS)})
        short = image[:(at['a.bin'][0] + 4) * SS]            # the copy ends inside a.bin
        m = self.map_for(short)
        L = list_files(io.BytesIO(short), m.is_good, m.total_sectors)
        self.assertEqual(L.bad_entries, 2)
        self.assertEqual(L.files, [])

    @unittest.skipUnless(shutil.which('genisoimage') and shutil.which('isoinfo'), 'genisoimage is not installed')
    def test_against_a_disc_image_made_by_genisoimage(self):
        src = os.path.join(self.dir, 'src'); os.makedirs(os.path.join(src, 'Reis Itaaliasse', 'päev 1'))
        files = {'Reis Itaaliasse/päev 1/IMG_0001.JPG': self.blob(12345), 'Reis Itaaliasse/päev 1/IMG_0002.JPG': self.blob(SS * 2),
                 'Reis Itaaliasse/Фото 3.jpg': self.blob(999), 'loe mind.txt': b'tere'}
        for p, d in files.items():
            with open(os.path.join(src, p), 'wb') as f: f.write(d)
        for opts, kind in ((['-J', '-R'], 'Rock Ridge'), (['-J'], 'Joliet'), (['-R'], 'Rock Ridge')):
            iso = os.path.join(self.dir, 'g.iso')
            subprocess.run(['genisoimage', '-quiet', '-input-charset', 'utf-8', '-V', 'REIS', *opts, '-o', iso, src], check=True, capture_output=True)
            image = slurp(iso)
            m = self.map_for(image)
            L = list_files(io.BytesIO(image), m.is_good, m.total_sectors)
            self.assertEqual((L.kind, L.complete, L.label), (kind, True, 'REIS'))
            self.assertEqual({f.path: f.size for f in L.files}, {p: len(d) for p, d in files.items()}, opts)
            for f in L.files:
                self.assertEqual(image[f.extents[0][0] * SS:][:f.size], files[f.path])


class ExportTests(Case):
    def test_whole_files_and_files_with_gaps(self):
        files = {'a/one.jpg': self.blob(SS * 5 + 100), 'a/two.jpg': self.blob(SS * 4), 'three.txt': b'abc'}
        image, at = make_iso(files)
        s1 = at['a/one.jpg'][0]
        m = self.map_for(image, bad=[s1 + 1, s1 + 2, s1 + 5])
        L = list_files(io.BytesIO(image), m.is_good, m.total_sectors)
        complete, incomplete, failed = export(io.BytesIO(image), m, L.files, self.dir)
        self.assertEqual(sorted(rel for f, rel in complete), ['a/two.jpg', 'three.txt'])
        self.assertEqual([(rel, missing, ranges) for f, rel, missing, ranges in incomplete],
                         [('a/one.jpg', [s1 + 1, s1 + 2, s1 + 5], [[SS, 3 * SS], [5 * SS, 5 * SS + 100]])])
        self.assertEqual(failed, [])
        self.assertEqual(slurp(os.path.join(self.dir, 'files/a/two.jpg')), files['a/two.jpg'])
        got = slurp(os.path.join(self.dir, 'incomplete/a/one.jpg'))
        want = bytearray(files['a/one.jpg']); want[SS:3 * SS] = bytes(2 * SS); want[5 * SS:] = bytes(100)
        self.assertEqual(got, bytes(want))                  # the gaps are zeros, the rest is the file
        rows = slurp(os.path.join(self.dir, 'incomplete.tsv')).decode().splitlines()
        self.assertEqual(rows[1].split('\t'), ['a/one.jpg', str(SS * 5 + 100), '6', '3', '50.0',
                                               f'{SS}-{3 * SS - 1} {5 * SS}-{5 * SS + 99}', f'{s1 + 1} {s1 + 2} {s1 + 5}'])
        # the copy gets better: the file moves from incomplete/ to files/
        m = self.map_for(image)
        complete, incomplete, failed = export(io.BytesIO(image), m, L.files, self.dir)
        self.assertEqual(incomplete, [])
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'incomplete/a/one.jpg')))
        self.assertEqual(slurp(os.path.join(self.dir, 'files/a/one.jpg')), files['a/one.jpg'])

    def test_names_from_a_disc_cannot_leave_the_folder(self):
        self.assertEqual(safe_path('../../etc/passwd'), os.path.join('_', '_', 'etc', 'passwd'))
        self.assertEqual(safe_path('/abs/x'), os.path.join('abs', 'x'))
        self.assertEqual(safe_path('a\\..\\b'), os.path.join('a', '_', 'b'))
        self.assertEqual(safe_path('bad\x00na\x1fme.jpg'), 'badname.jpg')
        self.assertEqual(safe_path(''), '_')
        long = safe_path('ж' * 300 + '.jpeg')
        self.assertLessEqual(len(long.encode()), 240); self.assertTrue(long.endswith('.jpeg'))
        self.assertEqual(plain_path(os.path.join('a:b', 'what?.jpg ')), os.path.join('a_b', 'what_.jpg'))

    def test_same_name_twice_and_unusable_names(self):
        from discrescue.iso9660 import File
        image = self.blob(SS * 40)
        m = self.map_for(image)
        files = [File('Pilt.jpg', 10, [(20, 10)], None), File('pilt.JPG', 20, [(21, 20)], None),
                 File('x/' + 'n' * 300 + '.jpg', 30, [(22, 30)], None)]
        complete, incomplete, failed = export(io.BytesIO(image), m, files, self.dir)
        rels = sorted(rel for f, rel in complete)
        self.assertEqual(len(rels), 3); self.assertEqual(failed, [])
        self.assertEqual(len({r.lower() for r in rels}), 3)
        for f, rel in complete:
            self.assertEqual(os.path.getsize(os.path.join(self.dir, 'files', rel)), f.size)

    def test_gaps_of_a_file_in_pieces(self):
        from discrescue.iso9660 import File
        image = self.blob(SS * 40)
        m = self.map_for(image, bad=[11, 30])
        f = File('f', SS * 3 + SS * 2 + 5, [(10, SS * 3), (29, SS * 2 + 5)], None)
        self.assertEqual(file_gaps(f, m), ([11, 30], [[SS, 2 * SS], [4 * SS, 5 * SS]]))


class PhotoTests(Case):
    def test_end_of_a_jpeg(self):
        j = fake_jpeg(self.rng, 50000)
        self.assertEqual(jpeg_end(j), len(j))
        self.assertEqual(jpeg_end(j + self.blob(5000)), len(j))             # whatever follows does not matter
        self.assertIsNone(jpeg_end(j[:-2]))                                 # no end marker
        self.assertIsNone(jpeg_end(b'not a jpeg'))
        holed = bytearray(j); holed[20000:24096] = bytes(4096)              # a gap inside the picture data
        self.assertEqual(jpeg_end(bytes(holed)), len(j))
        holed = bytearray(j); holed[0:2048] = bytes(2048)
        self.assertIsNone(jpeg_end(bytes(holed)))

    def disc(self, sizes, gap_after=None):
        """Photos one after the other, each starting on a sector, like files on a disc without its file list."""
        image, at = bytearray(SS * 20), {}
        for i, n in enumerate(sizes):
            at[i] = (len(image) // SS, n)
            j = fake_jpeg(self.rng, n)
            image += j + bytes(-len(j) % SS)
            if gap_after == i: image += self.blob(SS * 30)
        return bytes(image), at

    def test_photos_are_found_whole_whatever_their_size(self):
        sizes = [30000, 3_300_000, 800_000, 5000]           # one is bigger than the old 2.4 MB limit
        image, at = self.disc(sizes)
        m = self.map_for(image)
        photos = find_photos(io.BytesIO(image), m)
        self.assertEqual([(s, size, missing, whole) for s, size, missing, whole in photos],
                         [(at[i][0], sizes[i], [], True) for i in range(4)])
        d = export_found_photos(io.BytesIO(image), m, photos, self.dir)
        for i in range(4):
            got = slurp(os.path.join(d, f'ok_{at[i][0]:06d}.jpg'))
            self.assertEqual(got, image[at[i][0] * SS:at[i][0] * SS + sizes[i]])

    def test_other_data_after_a_photo_is_not_taken_along(self):
        image, at = self.disc([40000, 60000], gap_after=0)
        m = self.map_for(image)
        photos = find_photos(io.BytesIO(image), m)
        self.assertEqual([(p[1], p[3]) for p in photos], [(40000, True), (60000, True)])

    def test_gaps(self):
        sizes = [200_000, 300_000, 250_000]
        image, at = self.disc(sizes)
        s0, s1, s2 = (at[i][0] for i in range(3))
        last1 = s1 + (sizes[1] - 1) // SS
        # photo 0: a gap in the middle. photo 1: its last sector (with the end marker) is gone.
        m = self.map_for(image, bad=[s0 + 40, last1])
        photos = find_photos(io.BytesIO(image), m)
        self.assertEqual(photos[0], (s0, sizes[0], [s0 + 40], False))
        s, size, missing, whole = photos[1]
        self.assertEqual((s, missing, whole), (s1, [last1], False))
        self.assertEqual(size, (s2 - s1) * SS)              # kept up to the next photo, not cut after its small preview
        self.assertEqual(photos[2], (s2, sizes[2], [], True))
        d = export_found_photos(io.BytesIO(image), m, photos, self.dir)
        self.assertEqual(sorted(os.listdir(d)), sorted([f'partial_{s0:06d}.jpg', f'partial_{s1:06d}.jpg', f'ok_{s2:06d}.jpg']))
        got = slurp(os.path.join(d, f'partial_{s0:06d}.jpg'))
        self.assertEqual(got[40 * SS:41 * SS], bytes(SS))
        self.assertEqual(got[:40 * SS], image[s0 * SS:(s0 + 40) * SS])
        # a photo whose first sector is gone is not found at all (nothing marks its start)
        m = self.map_for(image, bad=[s1])
        self.assertEqual([p[0] for p in find_photos(io.BytesIO(image), m)], [s0, s2])


if __name__ == '__main__':
    unittest.main()
