"""Rebuilding sectors from raw reads. Uses made-up sectors."""
import random, unittest

from helpers import noisy_read, raw_sector, record
from discrescue import rebuild as R


class RebuildTests(unittest.TestCase):
    def setUp(self):
        self.rng = random.Random(42)
        self.lba = 123456
        self.data = bytes(self.rng.randrange(256) for _ in range(2048))
        self.sector = raw_sector(self.lba, self.data)

    def test_a_clean_read_proves_itself(self):
        self.assertTrue(R.proven(record(self.sector), self.lba))
        self.assertFalse(R.proven(record(self.sector), self.lba + 1))          # right data, wrong place
        bad = bytearray(self.sector); bad[500] ^= 1
        self.assertFalse(R.proven(record(bad), self.lba))
        self.assertFalse(R.proven(bytes(2646), self.lba))                       # a drive that returns nothing but zeros
        self.assertEqual(R.rebuild_sector([record(self.sector)], self.lba), (self.data, 'single'))

    def test_noisy_reads_are_combined(self):
        recs = [noisy_read(self.sector, self.rng, wrong=40) for _ in range(8)]
        self.assertFalse(any(R.proven(r, self.lba) for r in recs))
        data, how = R.rebuild_sector(recs, self.lba)
        self.assertEqual(data, self.data, how)

    def test_one_read_with_few_flagged_errors_is_solved_from_the_parity(self):
        s = bytearray(self.sector)
        spots = self.rng.sample(range(16, 2352), 12)
        for i in spots: s[i] ^= 0x5A
        data, how = R.rebuild_sector([record(s, spots)], self.lba)
        self.assertEqual(data, self.data, how)

    def test_hopeless_reads_give_nothing_rather_than_something_wrong(self):
        for trial in range(6):
            recs = [noisy_read(self.sector, self.rng, wrong=900, flagged=0.1) for _ in range(3)]
            data, how = R.rebuild_sector(recs, self.lba)
            self.assertTrue(data is None or data == self.data, how)
        # reads of a different sector are never accepted for this one
        other = raw_sector(self.lba + 5, self.data)
        data, how = R.rebuild_sector([record(other)] * 4, self.lba)
        self.assertIsNone(data, how)
        # a drive that hands back zeros
        self.assertIsNone(R.rebuild_sector([bytes(2646)] * 5, self.lba)[0])
        self.assertEqual(R.rebuild_sector([], self.lba), (None, 'noreads'))

    def test_a_smaller_mix_can_succeed_where_all_reads_fail(self):
        # one drive gives usable reads, the other only rubbish that outvotes them when everything is pooled
        good = [noisy_read(self.sector, self.rng, wrong=30) for _ in range(8)]
        junk_sector = bytes(self.rng.randrange(256) for _ in range(2352))
        junk = [record(junk_sector)] * 400
        data, how = R.rebuild_pooled([('good-drive', good), ('bad-drive', junk)], self.lba)
        self.assertEqual(data, self.data, how)
        labels = [label for label, _ in R.mixes([('a', good), ('b', junk)])]
        self.assertEqual(labels[0], 'all reads')
        self.assertIn('a alone', labels)
        self.assertEqual(len(labels), len(set(labels)))

    def test_split_records_ignores_a_cut_off_last_read(self):
        blob = record(self.sector) * 3 + b'x' * 100
        self.assertEqual(len(R.split_records(blob)), 3)


if __name__ == '__main__':
    unittest.main()
