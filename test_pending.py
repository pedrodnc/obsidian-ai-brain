"""Isolated regression tests: no app, vault writes, network or installed dependencies."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import pending


class FakeCLI:
    def __init__(self):
        self.availability = 'available'
        self.notes = {}
        self.fail_write = False
        self.bad_readback = False
        self.writes = 0

    def status(self):
        return self.availability

    def read(self, path):
        text = self.notes.get(path)
        if self.bad_readback and self.writes:
            return 'incorrect readback'
        return text

    def write(self, path, before, after):
        if self.fail_write:
            raise RuntimeError('synthetic_write_failure')
        if self.notes.get(path) != before:
            raise RuntimeError('preimage_changed')
        self.notes[path] = after
        self.writes += 1


class PendingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cli = FakeCLI()
        self.q = pending.Queue(self.root/'queue', self.cli)
        self.b = patch.object(pending, 'BACKUPS', self.root/'backups')
        self.b.start()
        self.v = patch.object(pending, 'VAULT', self.root/'vault')
        self.v.start()
        pending.VAULT.mkdir()
        self.r = self.q.enqueue('00-Inbox/synthetic.md', '# Sintético\nDato verificado.',
                                ['00-Inbox/synthetic-index.md'])

    def tearDown(self):
        self.v.stop()
        self.b.stop()
        self.tmp.cleanup()

    def test_available_recover_finish_repeat(self):
        ident = self.r['id']
        self.assertEqual(self.q.recover(ident)['status'], 'source_verified')
        self.assertEqual(self.q.recover(ident)['status'], 'source_verified')
        self.assertEqual(self.cli.writes, 1)
        self.cli.notes['00-Inbox/synthetic-index.md'] = 'Enlace sintético verificado al resultado.'
        checks = {'00-Inbox/synthetic-index.md': 'Enlace sintético verificado'}
        self.assertEqual(self.q.finish(ident, checks)['status'], 'incorporated')
        self.assertEqual(self.q.recover(ident)['status'], 'incorporated')
        self.assertEqual(self.cli.writes, 1)

    def test_unavailable_distinct_causes_persistent(self):
        for cause in ('application_closed', 'cli_connection_error', 'wrong_vault', 'cli_missing'):
            self.cli.availability = cause
            with self.assertRaisesRegex(RuntimeError, cause):
                self.q.recover(self.r['id'])
            restarted = pending.Queue(self.root/'queue', self.cli)
            self.assertEqual(restarted.load(self.r['id'])['content'], self.r['content'])
            self.assertEqual(self.cli.writes, 0)
        self.cli.availability = 'available'
        self.assertEqual(self.q.recover(self.r['id'])['status'], 'source_verified')

    def test_write_failure_retains_pending(self):
        self.cli.fail_write = True
        with self.assertRaises(RuntimeError):
            self.q.recover(self.r['id'])
        self.assertEqual(self.q.load(self.r['id'])['status'], 'pending')
        self.cli.fail_write = False
        self.q.recover(self.r['id'])
        self.assertEqual(self.cli.writes, 1)

    def test_readback_failure_retry_no_duplicate(self):
        self.cli.bad_readback = True
        with self.assertRaisesRegex(RuntimeError, 'readback_mismatch'):
            self.q.recover(self.r['id'])
        self.assertEqual(self.q.load(self.r['id'])['status'], 'pending')
        self.cli.bad_readback = False
        self.q.recover(self.r['id'])
        self.assertEqual(self.cli.writes, 1)

    def test_finish_missing_or_wrong_evidence(self):
        self.q.recover(self.r['id'])
        with self.assertRaises(ValueError):
            self.q.finish(self.r['id'], {})
        with self.assertRaises(RuntimeError):
            self.q.finish(self.r['id'], {'00-Inbox/synthetic-index.md': 'Contenido que no está presente'})
        self.assertEqual(self.q.load(self.r['id'])['status'], 'source_verified')

    def test_existing_note_backup_preserves_content(self):
        path = pending.VAULT/'00-Inbox/synthetic.md'
        path.parent.mkdir()
        path.write_text('Contenido anterior\n')
        self.cli.notes[self.r['path']] = path.read_text()
        self.q.recover(self.r['id'])
        self.assertTrue(self.cli.notes[self.r['path']].startswith('Contenido anterior\n'))
        manifest = json.loads(next((self.root/'backups').glob('*/manifest.json')).read_text())
        self.assertEqual(Path(manifest['files'][0]['backup']).read_text(), 'Contenido anterior\n')

    def test_dedup_and_permissions(self):
        again = self.q.enqueue(self.r['path'], self.r['content'], self.r['related'])
        self.assertEqual(again['id'], self.r['id'])
        self.assertEqual(len(list(self.q.state.glob('*.json'))), 1)
        if not pending.host.WINDOWS:
            self.assertEqual(self.q.state.stat().st_mode & 0o777, 0o700)
            self.assertEqual((self.q.state/(str(again['id'])+'.json')).stat().st_mode & 0o777, 0o600)
        else:
            self.assertTrue(pending.host.private_stat((self.q.state/(str(again['id'])+'.json')).stat()))

    def test_list_ignores_non_queue_json_artifacts(self):
        (self.q.state/f'checks-{self.r["id"]}.json').write_text('{}')
        (self.q.state/'other.json').write_text('{}')
        self.assertEqual(self.q.list(), [{k:self.r[k] for k in ('id', 'path', 'status', 'created')}])

    def test_list_still_rejects_corrupt_queue_records(self):
        corrupt = self.q.state/('a'*64+'.json')
        corrupt.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'integridad'):
            self.q.list()

    def test_secret_and_traversal_rejected(self):
        with self.assertRaises(ValueError):
            self.q.enqueue('../unsafe.md', 'Dato.', self.r['related'])
        with self.assertRaisesRegex(ValueError, 'secreto'):
            self.q.enqueue('00-Inbox/secret.md', 'api_key = '+ 'a'*32, self.r['related'])

    def test_tamper_rejected(self):
        path = self.q.state/(str(self.r['id'])+'.json')
        r = json.loads(path.read_text())
        r['content'] = 'alterado'
        path.write_text(json.dumps(r))
        with self.assertRaisesRegex(ValueError, 'integridad'):
            self.q.load(self.r['id'])

    def test_frontmatter_and_marker_collision(self):
        r = self.q.enqueue('00-Inbox/yaml.md', '---\ntype: inbox\n---\n# Cuerpo\n', self.r['related'])
        self.q.recover(r['id'])
        self.assertTrue(self.cli.notes[r['path']].startswith('---\ntype: inbox\n---\n'))
        self.cli.notes[r['path']] = self.cli.notes[r['path']].replace('# Cuerpo', '# Alterado')
        with self.assertRaisesRegex(RuntimeError, 'colisión'):
            self.q.recover(r['id'])

    def test_real_status_classifier_without_live_app(self):
        with patch('pending.host.WINDOWS_HOST', True), \
                patch('pending.host.cli_executable', return_value=__file__), \
                patch('pending.host.app_running', return_value=False):
            self.assertEqual(pending.CLI().status(), 'application_closed')
        with patch('pending.host.WINDOWS_HOST', True), \
                patch('pending.host.cli_executable', return_value=__file__), \
                patch('pending.host.app_running', return_value=True):
            cli = pending.CLI()
            with patch.object(cli, 'call', return_value={'path': '/other/vault'}):
                self.assertEqual(cli.status(), 'wrong_vault')
            with patch.object(cli, 'call', return_value={'path': str(pending.VAULT)}):
                self.assertEqual(cli.status(), 'available')
            with patch.object(cli, 'call', side_effect=RuntimeError('cli_connection_error')):
                self.assertEqual(cli.status(), 'cli_connection_error')
            with patch.object(cli, 'call', return_value=None):
                self.assertEqual(cli.status(), 'cli_invalid_response')

    def test_cli_uses_async_expression_and_sanitizes_errors(self):
        with patch('pending.host.app_running', return_value=True), \
                patch('pending.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='=> null\n')) as run:
            self.assertIsNone(pending.CLI().call('JSON.stringify(await Promise.resolve(null))'))
            self.assertTrue(run.call_args.args[0][-1].startswith('code=(async()=>{return '))
        with patch('pending.host.app_running', return_value=True), \
                patch('pending.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='Error: private details\n')):
            with self.assertRaisesRegex(RuntimeError, '^cli_connection_error$'):
                pending.CLI().call('synthetic')


if __name__ == '__main__':
    unittest.main()
