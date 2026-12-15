"""Cross-platform contract tests, with no real vault/network writes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import brain_platform as host
import pending
import save


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_utf8_state_roundtrip(self):
        directory = self.root / 'estado'
        host.private_dir(directory)
        pending.atomic(directory / 'registro.json', {'texto': 'decisión — 日本語 🎯'})
        self.assertEqual(json.loads((directory / 'registro.json').read_text(encoding='utf-8'))['texto'], 'decisión — 日本語 🎯')

    def test_closed_application_never_launches_cli(self):
        with patch.object(host, 'WINDOWS_HOST', True), patch.object(host, 'app_running', return_value=False), \
                patch('pending.subprocess.run') as run:
            with self.assertRaisesRegex(RuntimeError, '^application_closed$'):
                pending.CLI().call('null')
            run.assert_not_called()

    def test_wsl_maps_native_gui_vault_path(self):
        with patch.object(host, 'WSL', True), patch.object(host, 'WINDOWS_HOST', True):
            path = Path('/mnt/c/Users/example/Documents/Obsidian/AI-Brain')
            self.assertTrue(host.same_vault('C:\\Users\\example\\Documents\\Obsidian\\AI-Brain', path))
            self.assertFalse(host.same_vault('C:\\Users\\example\\Documents\\OTHER', path))

    def test_lock_excludes_another_process(self):
        state = self.root / 'state'; host.private_dir(state)
        code = 'import sys; from pathlib import Path; import brain_platform as h;\nwith h.locked(Path(sys.argv[1])): print("acquired",flush=True)'
        with host.locked(state / '.lock'):
            process = subprocess.Popen([sys.executable, '-c', code, str(state / '.lock')],
                                       cwd=Path(host.__file__).parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    process.communicate(timeout=0.4)
            except BaseException:
                process.kill(); process.communicate(); raise
        try:
            out, err = process.communicate(timeout=12)
        except BaseException:
            process.kill(); process.communicate(); raise
        self.assertEqual(process.returncode, 0, err.decode(errors='replace'))
        self.assertIn(b'acquired', out)

    def test_ntfs_streams_and_device_paths_rejected(self):
        for path in ('00-Inbox/note:stream.md', '00-Inbox/CON.md', '00-Inbox/name./x.md'):
            with self.subTest(path=path), self.assertRaises((ValueError, save.SaveError)):
                pending.note_path(path)
            with self.subTest(path=path), self.assertRaises(save.SaveError):
                save.note_path(path)

    def test_missing_jev_skips_without_request(self):
        with patch.object(save, 'ENGINE', self.root / 'missing.py'), \
                patch.dict(os.environ, {'TEAMOROUTER_API_KEY': 'synthetic'}):
            saver = save.Saver(cli=object(), state=self.root / 'save-state')
            with patch.object(saver, 'save_receipt'), patch('save.subprocess.run') as run:
                record = {'id': 'synthetic'}
                saver.classify_once(record, 'synthetic')
                self.assertEqual(record['classification_state'], 'skipped')
                self.assertIn('engine_unavailable', record['classification_detail'])
                run.assert_not_called()

    @unittest.skipUnless(host.WINDOWS, 'Windows ACL test')
    def test_windows_state_has_protected_acl(self):
        directory = self.root / 'state'; host.private_dir(directory)
        acl_file = self.root / 'acl.txt'
        p = subprocess.run(['icacls', str(directory), '/save', str(acl_file)],capture_output=True)
        self.assertEqual(p.returncode, 0)
        sddl = acl_file.read_text(encoding='utf-16-le')
        self.assertIn('D:P', sddl)
        self.assertNotIn(';;;WD)', sddl)  # Everyone
        self.assertNotIn(';;;BU)', sddl)  # Users
        self.assertIn(';;;SY)', sddl)
        self.assertIn(';;;BA)', sddl)

    @unittest.skipUnless(host.WINDOWS, 'Windows junction test')
    def test_windows_junction_rejected_without_symlink_privilege(self):
        directory = self.root / 'target'; directory.mkdir()
        junction = self.root / 'alias'
        p = subprocess.run(['cmd.exe', '/c', 'mklink', '/J', str(junction), str(directory)],capture_output=True)
        self.assertEqual(p.returncode, 0)
        try:
            self.assertTrue(host.is_link(junction))
            with self.assertRaisesRegex(ValueError, 'junction'):
                host.private_dir(junction / 'state')
        finally:
            os.rmdir(junction)  # Removes only this verified synthetic junction.


if __name__ == '__main__':
    unittest.main()

