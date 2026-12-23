"""Small parts of the command: which folder a disc gets, and stopping ddrescue without losing its map."""
import json, os, shutil, signal, stat, tempfile, threading, time, unittest
from unittest import mock

import helpers   # noqa: F401  (puts the package on the path)
from discrescue import cli


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp(prefix='discrescue-test-')
        self.addCleanup(shutil.rmtree, self.out, True)

    def folder(self, name, **info):
        os.makedirs(os.path.join(self.out, name))
        with open(os.path.join(self.out, name, 'disc.json'), 'w') as f: json.dump(info, f)
        return os.path.join(self.out, name)

    def test_named_after_label_and_date(self):
        self.assertEqual(cli.pick_folder(self.out, ('Suvi 2005', '2005-07-15', 1000), 1000, None),
                         os.path.join(self.out, 'Suvi_2005_2005-07-15'))
        self.assertEqual(cli.pick_folder(self.out, ('', '', 1000), 1000, None), os.path.join(self.out, 'disc_1000'))
        self.assertEqual(cli.pick_folder(self.out, None, 1000, 'minu plaat/..'), os.path.join(self.out, 'minu_plaat_..'))
        self.assertEqual(cli.pick_folder(self.out, None, 1000, None), os.path.join(self.out, 'unknown_1000'))

    def test_a_disc_started_without_its_label_is_found_again(self):
        old = self.folder('unknown_275707', label='', created='', device_sectors=275707)
        # another drive says the disc is 3 sectors longer, and this time the label could be read or not
        self.assertEqual(cli.pick_folder(self.out, None, 275710, None), old)
        self.assertEqual(cli.pick_folder(self.out, ('TOILA', '2007-06-30', 275700), 275710, None), old)
        # a disc of quite another size is another disc
        self.assertEqual(cli.pick_folder(self.out, None, 300000, None), os.path.join(self.out, 'unknown_300000'))
        # a labelled disc's own folder wins, and a labelled folder is never taken for an unlabelled start
        named = self.folder('TOILA_2007-06-30', label='TOILA', created='2007-06-30', device_sectors=275707)
        self.assertEqual(cli.pick_folder(self.out, ('TOILA', '2007-06-30', 275700), 275710, None), named)
        # two candidates of the same size: do not guess
        self.assertEqual(cli.pick_folder(self.out, None, 275708, None), os.path.join(self.out, 'unknown_275708'))

    def test_a_cut_off_settings_file_does_not_stop_the_program(self):
        os.makedirs(os.path.join(self.out, 'half'))
        with open(os.path.join(self.out, 'half', 'disc.json'), 'w') as f: f.write('{"label": "X", "devi')
        self.assertEqual(cli.pick_folder(self.out, None, 1000, None), os.path.join(self.out, 'unknown_1000'))
        self.assertEqual(cli.Disc(os.path.join(self.out, 'half')).info, {})

    def test_counts_read_properly(self):
        self.assertEqual([cli.count(n, 'sector') for n in (0, 1, 2, 12345)], ['0 sectors', '1 sector', '2 sectors', '12,345 sectors'])


class StopTests(unittest.TestCase):
    def test_ctrl_c_lets_ddrescue_save_its_map(self):
        """The stand-in "ddrescue" needs a second after the signal to save its map, as the real one does when
        it is in the middle of a slow read. It must be allowed to finish, not killed."""
        tmp = tempfile.mkdtemp(prefix='discrescue-test-')
        self.addCleanup(shutil.rmtree, tmp, True)
        mark = os.path.join(tmp, 'map-saved')
        fake = os.path.join(tmp, 'ddrescue')
        with open(fake, 'w') as f:
            f.write('#!/bin/sh\ntrap \'sleep 1; echo saved > "%s"; exit 0\' INT\n'
                    'i=0; while [ $i -lt 300 ]; do sleep 0.1; i=$((i+1)); done\n' % mark)
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
        disc = cli.Disc(os.path.join(tmp, 'disc')); os.makedirs(disc.dir)
        timer = threading.Timer(0.7, lambda: os.kill(os.getpid(), signal.SIGINT))   # only this process gets it
        t0 = time.time()
        with mock.patch.dict(os.environ, {'PATH': tmp + os.pathsep + os.environ['PATH']}), \
             mock.patch.object(cli, 'show', lambda text='': None):
            timer.start()
            with self.assertRaises(KeyboardInterrupt):
                cli.ddrescue(disc, '/dev/null', 2048, ['-n'])
        self.assertTrue(os.path.exists(mark), 'ddrescue was killed before it could save')
        self.assertLess(time.time() - t0, 20)


if __name__ == '__main__':
    unittest.main()
