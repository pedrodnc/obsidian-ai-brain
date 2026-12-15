#!/usr/bin/env python3
"""Private, manual AI-Brain outbox. Standard library only; never starts Obsidian."""
import argparse
import contextlib
import datetime as dt
import brain_platform as host
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile

VAULT = host.VAULT
STATE = host.STATE_ROOT / 'ai-brain-pending'
BACKUPS = host.BACKUPS


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def private_dir(path):
    host.private_dir(path)


def atomic(path, data):
    if host.is_link(path):
        raise ValueError('symlink rechazado')
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.write-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
            host.chmod_fd(f.fileno(), 0o600)
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        host.sync_directory(path.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def note_path(value):
    p = PurePosixPath(value)
    if (p.is_absolute() or '..' in p.parts or not value.endswith('.md')
            or any(x.startswith('.') for x in p.parts) or '\\' in value
            or not host.valid_note_parts(p.parts)):
        raise ValueError('ruta de nota inválida')
    for part in [VAULT, *[(VAULT / Path(*p.parts[:i])) for i in range(1, len(p.parts)+1)]]:
        if host.is_link(part):
            raise ValueError('symlink en ruta de nota')
    return value


def backup(paths, created=()):
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    root = BACKUPS / stamp
    private_dir(root)
    records = []
    for original, group, relative in paths:
        original = Path(original).resolve()
        dest = root / group / relative
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = original.read_bytes()
        dest.write_bytes(data)
        dest.chmod(0o600)
        if dest.read_bytes() != data:
            raise ValueError('backup no coincide')
        records.append(dict(original=str(original), backup=str(dest), timestamp=now(),
                            sha256=hashlib.sha256(data).hexdigest(),
                            permissions=oct(stat.S_IMODE(original.stat().st_mode))))
    atomic(root / 'manifest.json', dict(files=records, created_files=list(created)))
    return str(root)


class CLI:
    def call(self, code):
        env = dict(os.environ)
        if not host.WINDOWS_HOST:
            env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
        if host.WINDOWS_HOST and not host.app_running():
            raise RuntimeError('application_closed')
        executable = host.cli_executable()
        if not executable:
            raise RuntimeError('cli_missing')
        try:
            # eval runs expressions, not a top-level async module; await lives in IIFE.
            expression = '(async()=>{return '+code+';})()'
            p = subprocess.run([executable, 'vault=AI-Brain', 'eval', 'code='+expression],
                               env=env, capture_output=True, text=True, encoding='utf-8', timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError('cli_connection_error') from None
        # Never display CLI logs or arbitrary note contents on an error.
        lines = [x[3:] for x in p.stdout.splitlines() if x.startswith('=> ')]
        if p.returncode or len(lines) != 1:
            raise RuntimeError('cli_connection_error')
        try:
            return json.loads(lines[0])
        except json.JSONDecodeError:
            raise RuntimeError('cli_invalid_response') from None

    def status(self):
        if host.WINDOWS_HOST:
            if not Path(host.cli_executable()).is_file():
                return 'cli_missing'
            if not host.app_running():
                return 'application_closed'
            return self.vault_status()
        runtime = os.environ.get('XDG_RUNTIME_DIR', f'/run/user/{os.getuid()}')
        proc = subprocess.run(['pgrep', '-u', str(os.getuid()), '-x', 'obsidian'],
                              capture_output=True).returncode == 0
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(1)
        try:
            s.connect(str(Path(runtime) / '.obsidian-cli.sock'))
        except OSError:
            return 'cli_connection_error' if proc else 'application_closed'
        finally:
            s.close()
        if not shutil.which('obsidian'):
            return 'cli_missing'
        return self.vault_status()

    def vault_status(self):
        try:
            result = self.call('JSON.stringify({path:app.vault.adapter.basePath})')
        except RuntimeError as e:
            return str(e)
        if not isinstance(result, dict) or not isinstance(result.get('path'), str):
            return 'cli_invalid_response'
        return 'available' if host.same_vault(result.get('path'), VAULT) else 'wrong_vault'

    def read(self, path):
        return self.call('JSON.stringify(await (async()=>{' +
                         host.vault_guard(VAULT) +
                         f'const f=app.vault.getAbstractFileByPath({json.dumps(path)});'
                         'return f?await app.vault.read(f):null;})())')

    def write(self, path, before, after):
        result = self.call('JSON.stringify(await (async()=>{' +
                          host.vault_guard(VAULT) +
                          f'const p={json.dumps(path)}, before={json.dumps(before)}, after={json.dumps(after)};'
                          'const f=app.vault.getAbstractFileByPath(p);'
                          'const current=f?await app.vault.read(f):null;'
                          'if(current!==before)throw Error("preimage_changed");'
                          'if(f)await app.vault.modify(f,after);else await app.vault.create(p,after);'
                          'return true;})())')
        if result is not True:
            raise RuntimeError('write_not_confirmed')


class Queue:
    def __init__(self, state=STATE, cli=None):
        self.state = state
        self.cli = cli or CLI()
        private_dir(state)

    @contextlib.contextmanager
    def locked(self):
        with host.locked(self.state / '.lock'):
            yield

    def load(self, ident):
        if not re.fullmatch('[a-f0-9]{64}', ident):
            raise ValueError('ID inválido')
        path = self.state / (ident+'.json')
        if host.is_link(path):
            raise ValueError('symlink rechazado')
        record = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(record, dict)
                or any(not isinstance(record.get(k), str) for k in ('id', 'path', 'content'))
                or record['id'] != digest(record['path']+'\0'+record['content'])):
            raise ValueError('integridad de contenido inválida')
        return record

    def save(self, r):
        atomic(self.state / (r['id']+'.json'), r)

    def list(self):
        records = []
        for path in sorted(self.state.glob('*.json')):
            if not re.fullmatch(r'[a-f0-9]{64}\.json', path.name):
                continue
            r = self.load(path.stem)
            records.append({k:r[k] for k in ('id', 'path', 'status', 'created')})
        return records

    def enqueue(self, path, content, related):
        path = note_path(path)
        content = content.replace('\r\n', '\n').strip()+'\n'
        if not content.strip() or len(content.encode()) > 24000:
            raise ValueError('contenido vacío o >24 KB; destilar antes de guardar')
        if '<!-- ai-brain-pending:' in content:
            raise ValueError('marcador reservado')
        # Heuristic, not a substitute for human/agent review of distilled input.
        if re.search(r'-----BEGIN .*PRIVATE KEY|\b(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{16,}|'
                     r'(?i:api[_ -]?key|password|token)\s*[:=]\s*["\']?[A-Za-z0-9_+/=-]{16,}', content):
            raise ValueError('posible secreto rechazado; no se guardó')
        related = sorted(set(note_path(x) for x in related))
        if not related or path in related:
            raise ValueError('indicar síntesis/índices/log afectados, distintos de la fuente')
        ident = digest(path+'\0'+content)
        with self.locked():
            if (self.state / (ident+'.json')).exists():
                r = self.load(ident)
                if r['related'] != related:
                    raise ValueError('mismo contenido con plan diferente; revisar pendiente existente')
                return r
            r = dict(version=1, id=ident, path=path, content=content, related=related,
                     status='pending', created=now(), backups=[])
            self.save(r)
            return r

    @staticmethod
    def block(r):
        _, body = Queue.split_content(r['content'])
        return f'<!-- ai-brain-pending:{r["id"]} -->\n'+body+f'<!-- /ai-brain-pending:{r["id"]} -->'

    @staticmethod
    def split_content(content):
        if content.startswith('---\n'):
            end = content.find('\n---\n', 4)
            if end == -1:
                raise ValueError('frontmatter sin cierre')
            return content[:end+5], content[end+5:]
        return '', content

    def recover(self, ident):
        with self.locked():
            r = self.load(ident)
            status = self.cli.status()
            if status != 'available':
                r['last_error'] = status
                self.save(r)
                raise RuntimeError(status+'; contenido sigue pendiente fuera del vault')
            before = self.cli.read(r['path'])
            block = self.block(r)
            marker = '<!-- ai-brain-pending:'+ident+' -->'
            if before is not None and marker in before and (before.count(block) != 1 or before.count(marker) != 1):
                raise RuntimeError('colisión o bloque alterado; revisar sin sobrescribir')
            if before is None or block not in before:
                if r['status'] == 'incorporated':
                    raise RuntimeError('fuente incorporada modificada/eliminada; revisión manual')
                if before is not None:
                    actual = VAULT / r['path']
                    if actual.read_text(encoding='utf-8') != before:
                        raise RuntimeError('preimagen disco/CLI diferente')
                    r['backups'].append(backup([(actual, 'vault', r['path'])]))
                else:
                    r['backups'].append(backup([], [str(VAULT / r['path'])]))
                self.save(r)
                if before is None:
                    # Keep YAML at the start of new notes; marker wraps body, not frontmatter.
                    header, _ = self.split_content(r['content'])
                    after = header+block+'\n'
                else:
                    after = before.rstrip()+'\n\n'+block+'\n'
                self.cli.write(r['path'], before, after)
                if self.cli.read(r['path']) != after:
                    raise RuntimeError('readback_mismatch; conservar pendiente y revisar')
            if r['status'] != 'incorporated':
                r.update(status='source_verified', source_verified=now())
                r.pop('last_error', None)
                self.save(r)
            return r

    def finish(self, ident, checks):
        with self.locked():
            r = self.load(ident)
            if self.cli.status() != 'available':
                raise RuntimeError('CLI no disponible; no se marca incorporado')
            source = self.cli.read(r['path'])
            if (source is None or source.count(self.block(r)) != 1
                    or source.count('<!-- ai-brain-pending:'+ident+' -->') != 1):
                raise RuntimeError('fuente no verificada')
            if set(checks) != set(r['related']):
                raise ValueError('checks debe cubrir exactamente síntesis/índices/log previstos')
            evidence = {}
            for path, fragment in checks.items():
                note_path(path)
                text = self.cli.read(path)
                if not isinstance(fragment, str) or len(fragment.strip()) < 16 or text is None or fragment not in text:
                    raise RuntimeError('integración wiki no verificada: '+path)
                evidence[path] = dict(sha256=digest(text), fragment_sha256=digest(fragment))
            r.update(status='incorporated', incorporated=now(), evidence=evidence)
            self.save(r)
            return r


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    s = p.add_subparsers(dest='command', required=True)
    s.add_parser('status')
    s.add_parser('list')
    e = s.add_parser('enqueue')
    e.add_argument('--path', required=True)
    e.add_argument('--content-file', required=True)
    e.add_argument('--related', action='append', required=True)
    e.add_argument('--reviewed-no-secrets', action='store_true', required=True)
    for name in ('show', 'recover', 'finish'):
        a = s.add_parser(name)
        a.add_argument('id')
        if name == 'finish':
            a.add_argument('--checks-file', required=True)
    a = p.parse_args()
    q = Queue()
    try:
        if a.command == 'status':
            result = dict(availability=q.cli.status(), state=str(STATE), vault=str(VAULT))
        elif a.command == 'list':
            result = q.list()
        elif a.command == 'enqueue':
            r = q.enqueue(a.path, Path(a.content_file).read_text(encoding='utf-8'), a.related)
            result = {k:r[k] for k in ('id', 'path', 'status')}
        elif a.command == 'show':
            result = q.load(a.id)
        elif a.command == 'recover':
            r = q.recover(a.id)
            result = {k:r[k] for k in ('id', 'path', 'status', 'related')}
        else:
            r = q.finish(a.id, json.loads(Path(a.checks_file).read_text(encoding='utf-8')))
            result = {k:r[k] for k in ('id', 'path', 'status')}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, OSError, KeyError) as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
