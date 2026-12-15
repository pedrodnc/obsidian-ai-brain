"""Isolated save/JeV integration tests: no real vault writes, keys, or network."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pending
import save
import brain_platform as host


class FakeCLI:
    def __init__(self):
        self.availability = 'available'
        self.notes = {}
        self.writes = 0
        self.write_attempts = 0
        self.write_error = False
        self.bad_readback = False

    def status(self):
        return self.availability

    def read(self, path):
        if path not in self.notes:
            return None
        if self.bad_readback:
            return 'readback-diferente\n'
        return self.notes[path]

    def write(self, path, before, after):
        self.write_attempts += 1
        if self.write_error:
            raise RuntimeError('write_failed')
        if self.notes.get(path) != before:
            raise RuntimeError('preimage_changed')
        self.notes[path] = after
        self.writes += 1


class SaveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / 'vault'
        (self.vault / '00-Inbox').mkdir(parents=True)
        self.content = ('---\ntype: inbox\nstatus: draft\ncreated: 2026-10-08\n'
                        'reviewed: 2026-10-08\ntags: [synthetic]\n---\n\n'
                        '# Fuente sintética\n\nHecho reutilizable y verificado.\n')
        self.content_file = self.root / 'content.md'
        self.content_file.write_text(self.content, encoding='utf-8')
        self.cli = FakeCLI()
        self.state = self.root / 'save-state'
        self.pending_state = self.root / 'pending-state'
        self.backups = self.root / 'backups'
        (self.root / 'jev-workflow.py').write_text('# synthetic engine, never executed\n', encoding='utf-8')
        self.patchers = [
            patch.object(save, 'VAULT', self.vault),
            patch.object(save, 'ENGINE', self.root / 'jev-workflow.py'),
            patch.object(save, 'PENDING', Path(pending.__file__)),
            patch.object(pending, 'VAULT', self.vault),
            patch.object(pending, 'STATE', self.pending_state),
            patch.object(pending, 'BACKUPS', self.backups),
        ]
        for item in self.patchers:
            item.start()
            self.addCleanup(item.stop)
        self.saver = save.Saver(self.cli, self.state)
        self.args = SimpleNamespace(path='00-Inbox/synthetic-source.md',
                                    content_file=self.content_file, related=None,
                                    no_jev=False, recover=False)

    def engine_success(self, calls):
        def run(command, **kwargs):
            calls.append(command)
            self.assertIn('classify', command)
            self.assertIn('--remote', command)
            self.assertIn('--proposal', command)
            self.assertNotIn('--apply', command)
            self.assertNotIn('--approve', command)
            proposal = Path(command[command.index('--proposal') + 1])
            proposal.write_text(json.dumps({
                'version': 1,
                'vault': str(self.vault),
                'source': self.args.path,
                'sha256': save.digest(self.cli.notes[self.args.path].encode('utf-8')),
                'threshold': 0.8,
                'response': {'fixture': 'only; response not applied'},
                'origin': 'remote-teamorouter-jev',
            }), encoding='utf-8')
            proposal.chmod(0o600)
            return SimpleNamespace(returncode=0, stdout='Propuesta\n', stderr='')
        return run

    def test_success_proposes_once_and_is_idempotent(self):
        calls = []
        with patch.dict(os.environ, {'TEAMOROUTER_API_KEY': 'test-only'}), \
                patch('save.subprocess.run', side_effect=self.engine_success(calls)):
            self.assertEqual(self.saver.run(self.args), 0)
            self.assertEqual(self.saver.run(self.args), 0)
        self.assertEqual(self.cli.writes, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.cli.notes[self.args.path], self.content)
        receipt = next(self.state.glob('*.json'))
        record = json.loads(receipt.read_text())
        proposal = Path(record['proposal_path'])
        self.assertEqual(record['saved_state'], 'verified')
        self.assertEqual(record['classification_state'], 'proposed')
        self.assertNotIn('saved_content', record)
        if not host.WINDOWS:
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertEqual(proposal.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
            self.assertEqual((self.state / '.lock').stat().st_mode & 0o777, 0o600)
        else:
            self.assertTrue(host.private_stat(receipt.stat()))

    def test_missing_key_and_no_jev_save_successfully_without_engine(self):
        for no_jev, expected in ((False, 'missing_key; alternativa manual Jev CLI'),
                                 (True, '--no-jev; usar Jev CLI manualmente si procede')):
            with self.subTest(no_jev=no_jev):
                self.cli.notes.clear()
                self.cli.writes = 0
                self.args.path = '00-Inbox/no-jev-' + str(no_jev) + '.md'
                self.args.no_jev = no_jev
                with patch.dict(os.environ, {}, clear=True), patch('save.subprocess.run') as run:
                    self.assertEqual(self.saver.run(self.args), 0)
                run.assert_not_called()
                record = json.loads(self.saver.receipt_path(
                    save.digest(self.args.path + '\0' + save.digest(self.content))).read_text())
                self.assertEqual(record['saved_state'], 'verified')
                self.assertEqual(record['classification_state'], 'skipped')
                self.assertIn(expected, record['classification_detail'])

    def test_engine_failure_is_separate_from_successful_save(self):
        self.args.no_jev = False
        with patch.dict(os.environ, {'TEAMOROUTER_API_KEY': 'test-only'}), \
                patch('save.subprocess.run', return_value=SimpleNamespace(returncode=1, stdout='', stderr='private')) as run:
            self.assertEqual(self.saver.run(self.args), 0)
        self.assertEqual(run.call_count, 1)
        record = json.loads(next(self.state.glob('*.json')).read_text())
        self.assertEqual(record['saved_state'], 'verified')
        self.assertEqual(record['classification_state'], 'failed')
        self.assertNotIn('private', record['classification_detail'])

    def test_timeout_is_uncertain_and_never_retried(self):
        calls = []
        def timeout(command, **kwargs):
            calls.append(command)
            raise subprocess.TimeoutExpired(command, 60)
        with patch.dict(os.environ, {'TEAMOROUTER_API_KEY': 'test-only'}), \
                patch('save.subprocess.run', side_effect=timeout):
            self.assertEqual(self.saver.run(self.args), 0)
            self.assertEqual(self.saver.run(self.args), 0)
        self.assertEqual(len(calls), 1)
        record = json.loads(next(self.state.glob('*.json')).read_text())
        self.assertEqual(record['saved_state'], 'verified')
        self.assertEqual(record['classification_state'], 'uncertain')
        self.assertIn('timeout', record['classification_detail'])

    def test_existing_path_is_collision_and_never_classified(self):
        self.cli.notes[self.args.path] = 'manual note already exists\n'
        with patch('save.subprocess.run') as run:
            with self.assertRaisesRegex(save.SaveError, 'colisión'):
                self.saver.run(self.args)
        run.assert_not_called()
        self.assertEqual(self.cli.notes[self.args.path], 'manual note already exists\n')
        self.assertEqual(self.cli.writes, 0)

    def test_changed_content_same_path_is_rejected(self):
        self.args.no_jev = True
        self.saver.run(self.args)
        self.content_file.write_text(self.content + 'Cambio\n', encoding='utf-8')
        with self.assertRaisesRegex(save.SaveError, 'otro contenido'):
            self.saver.run(self.args)
        self.assertEqual(self.cli.writes, 1)

    def test_cli_readback_mismatch_does_not_classify(self):
        self.cli.bad_readback = True
        with patch.dict(os.environ, {'TEAMOROUTER_API_KEY': 'test-only'}), \
                patch('save.subprocess.run') as run:
            self.assertEqual(self.saver.run(self.args), 1)
        run.assert_not_called()
        record = json.loads(next(self.state.glob('*.json')).read_text())
        self.assertEqual(record['saved_state'], 'readback_mismatch')
        self.assertEqual(record['classification_state'], 'skipped')
        with patch('save.subprocess.run') as retry:
            self.assertEqual(self.saver.run(self.args), 1)
        retry.assert_not_called()
        self.assertEqual(self.cli.writes, 1)
        self.assertEqual(self.cli.write_attempts, 1)

    def test_write_error_returns_failure_and_is_not_retried(self):
        self.cli.write_error = True
        with patch.dict(os.environ, {'TEAMOROUTER_API_KEY': 'test-only'}), \
                patch('save.subprocess.run') as run:
            self.assertEqual(self.saver.run(self.args), 1)
            record = json.loads(next(self.state.glob('*.json')).read_text())
            self.assertEqual(record['saved_state'], 'uncertain')
            self.assertEqual(record['classification_state'], 'skipped')
            self.assertEqual(self.saver.run(self.args), 1)
        run.assert_not_called()
        self.assertEqual(self.cli.write_attempts, 1)
        self.assertEqual(self.cli.notes, {})

    def test_ineligible_paths_and_symlinks_rejected(self):
        for path in ('10-Projects/source.md', '00-Inbox/wiki-index.md',
                     '00-Inbox/fixtures/sample.md', '00-Inbox/.hidden.md',
                     '../00-Inbox/escape.md'):
            with self.subTest(path=path), self.assertRaises(save.SaveError):
                save.note_path(path)
        try:
            (self.vault / '00-Inbox' / 'alias.md').symlink_to('synthetic-source.md')
        except OSError as error:
            if getattr(error, 'winerror', None) == 1314:
                self.skipTest('File symlinks require Windows developer mode; junctions covered separately')
            raise
        with self.assertRaisesRegex(save.SaveError, 'symlink'):
            save.note_path('00-Inbox/alias.md')

    def test_source_frontmatter_invariants_are_required_not_rewritten(self):
        for content in ('# sin frontmatter\n', self.content.replace('type: inbox', 'type: lesson'),
                        self.content.replace('status: draft', 'status: published'),
                        self.content.replace('reviewed: 2026-10-08\n', '')):
            with self.subTest(content=content[:30]), self.assertRaises(save.SaveError):
                save.canonical_content(content.encode())
        self.assertEqual(save.canonical_content(self.content.encode()), self.content)

    def test_cli_unavailable_uses_outbox_only_then_explicit_recovery(self):
        self.cli.availability = 'application_closed'
        calls = []

        def mock_tools(command, **kwargs):
            calls.append(command)
            if Path(command[2]) == Path(pending.__file__):
                path = command[command.index('--path') + 1]
                content_file = Path(command[command.index('--content-file') + 1])
                related = [command[i + 1] for i, item in enumerate(command[:-1]) if item == '--related']
                self.assertIn('--reviewed-no-secrets', command)
                queue = pending.Queue(self.pending_state, self.cli)
                record = queue.enqueue(path, content_file.read_text(encoding='utf-8'), related)
                return SimpleNamespace(returncode=0, stdout=json.dumps({
                    'id': record['id'], 'path': record['path'], 'status': record['status']}), stderr='')
            return self.engine_success([])(command, **kwargs)

        with patch.dict(os.environ, {'TEAMOROUTER_API_KEY': 'test-only'}), \
                patch('save.subprocess.run', side_effect=mock_tools):
            self.assertEqual(self.saver.run(self.args), 0)
            self.assertEqual(self.saver.run(self.args), 0)
        self.assertEqual(len(calls), 1)
        record_path = self.saver.receipt_path(save.digest(
            self.args.path + '\0' + save.digest(self.content)))
        record = json.loads(record_path.read_text())
        self.assertEqual(record['saved_state'], 'outbox')
        self.assertEqual(record['classification_state'], 'skipped')
        self.assertEqual(list(self.cli.notes), [])

        self.cli.availability = 'available'
        self.args.recover = True
        calls.clear()
        with patch.dict(os.environ, {'TEAMOROUTER_API_KEY': 'test-only'}), \
                patch('save.subprocess.run', side_effect=mock_tools):
            self.assertEqual(self.saver.run(self.args), 0)
        self.assertEqual(len(calls), 1)
        record = json.loads(record_path.read_text())
        self.assertEqual(record['saved_state'], 'recovered_verified')
        self.assertEqual(record['classification_state'], 'proposed')
        restored = self.cli.notes[self.args.path]
        self.assertIn('type: inbox', restored)
        self.assertIn('status: draft', restored)
        self.assertIn('<!-- ai-brain-pending:', restored)

    def test_no_jev_is_honored_during_explicit_outbox_recovery(self):
        self.cli.availability = 'application_closed'

        def enqueue(command, **kwargs):
            path = command[command.index('--path') + 1]
            content_file = Path(command[command.index('--content-file') + 1])
            related = [command[i + 1] for i, item in enumerate(command[:-1]) if item == '--related']
            queued = pending.Queue(self.pending_state, self.cli).enqueue(
                path, content_file.read_text(encoding='utf-8'), related)
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                'id': queued['id'], 'path': queued['path'], 'status': queued['status']}), stderr='')

        with patch('save.subprocess.run', side_effect=enqueue):
            self.assertEqual(self.saver.run(self.args), 0)

        self.cli.availability = 'available'
        self.args.recover = True
        self.args.no_jev = True
        with patch.dict(os.environ, {'TEAMOROUTER_API_KEY': 'test-only'}), \
                patch('save.subprocess.run') as subprocess_run:
            self.assertEqual(self.saver.run(self.args), 0)
        subprocess_run.assert_not_called()
        record = json.loads(self.saver.receipt_path(save.digest(
            self.args.path + '\0' + save.digest(self.content))).read_text())
        self.assertEqual(record['saved_state'], 'recovered_verified')
        self.assertEqual(record['classification_state'], 'skipped')
        self.assertIn('--no-jev', record['classification_detail'])
        self.assertEqual(self.cli.writes, 1)

    def test_proposal_json_is_not_treated_as_a_source_receipt(self):
        ident = save.digest(self.args.path + '\0' + save.digest(self.content))
        (self.state / (ident + '.proposal.json')).write_text('not a source receipt')
        self.args.no_jev = True
        self.assertEqual(self.saver.run(self.args), 0)
        self.assertEqual(self.cli.notes[self.args.path], self.content)

    def test_malformed_receipt_fails_closed(self):
        (self.state / 'malformed.json').write_text('[]')
        with self.assertRaisesRegex(save.SaveError, 'formato inválido'):
            self.saver.run(self.args)
        self.assertEqual(self.cli.writes, 0)

    def test_content_file_symlink_and_private_or_oversize_content_rejected(self):
        alias = self.root / 'alias.md'
        try:
            alias.symlink_to(self.content_file)
        except OSError as error:
            if getattr(error, 'winerror', None) != 1314:
                raise
        else:
            self.args.content_file = alias
            with self.assertRaisesRegex(save.SaveError, 'symlink'):
                self.saver.run(self.args)
        self.args.content_file = self.content_file
        self.content_file.write_bytes(b'x' * (save.MAX_BYTES + 1))
        with self.assertRaisesRegex(save.SaveError, '24 KB'):
            self.saver.run(self.args)

    def test_outbox_recovery_does_not_append_to_intervening_preexisting_note(self):
        self.cli.availability = 'application_closed'
        def enqueue(command, **kwargs):
            path = command[command.index('--path') + 1]
            content_file = Path(command[command.index('--content-file') + 1])
            related = [command[i + 1] for i, item in enumerate(command[:-1]) if item == '--related']
            queued = pending.Queue(self.pending_state, self.cli).enqueue(
                path, content_file.read_text(encoding='utf-8'), related)
            return SimpleNamespace(returncode=0, stdout=json.dumps({
                'id': queued['id'], 'path': queued['path'], 'status': queued['status']}), stderr='')
        with patch('save.subprocess.run', side_effect=enqueue):
            self.assertEqual(self.saver.run(self.args), 0)
        self.cli.notes[self.args.path] = 'manually-created note\n'
        self.cli.availability = 'available'
        self.args.recover = True
        with patch.dict(os.environ, {'TEAMOROUTER_API_KEY': 'test-only'}), \
                patch('save.subprocess.run') as remote:
            with self.assertRaisesRegex(save.SaveError, 'colisión'):
                self.saver.run(self.args)
        remote.assert_not_called()
        self.assertEqual(self.cli.notes[self.args.path], 'manually-created note\n')


if __name__ == '__main__':
    unittest.main()

