#!/usr/bin/env python3
"""Save one new AI-Brain Inbox source through Obsidian CLI, then optionally request Jev."""
import argparse
import contextlib
import datetime as dt
import brain_platform as host
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tempfile

import pending

VAULT = host.VAULT
STATE = host.STATE_ROOT / 'ai-brain-save'
ENGINE = host.ENGINE
PENDING = Path(__file__).with_name('pending.py')
MAX_BYTES = 24_000
DEFAULT_RELATED = ('00-Inbox/wiki-index.md', '00-Inbox/wiki-mantenimiento.md')
SECRET_PATTERN = re.compile(
    r'-----BEGIN .*PRIVATE KEY|\b(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{16,}|'
    r'(?i:api[_ -]?key|password|token)\s*[:=]\s*["\']?[A-Za-z0-9_+/=-]{16,}'
)


class SaveError(ValueError):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def digest(value):
    if isinstance(value, str):
        value = value.encode('utf-8')
    return hashlib.sha256(value).hexdigest()


def canonical_content(data):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        raise SaveError('contenido no UTF-8') from None
    text = text.replace('\r\n', '\n').replace('\r', '\n').strip() + '\n'
    encoded = text.encode('utf-8')
    if not text.strip() or len(encoded) > MAX_BYTES:
        raise SaveError('contenido vacío o superior a 24 KB')
    if SECRET_PATTERN.search(text):
        raise SaveError('posible secreto detectado; no se guardó')
    validate_source_invariants(text)
    return text


def validate_source_invariants(text):
    """Validate source frontmatter without rewriting or normalizing its YAML."""
    lines = text.splitlines()
    if not lines or lines[0] != '---':
        raise SaveError('fuente nueva requiere frontmatter Inbox existente')
    try:
        end = lines.index('---', 1)
    except ValueError:
        raise SaveError('frontmatter sin cierre') from None
    fields = {}
    for line in lines[1:end]:
        match = re.match(r'^([A-Za-z_][A-Za-z0-9_-]*):(?:[ \t]*(.*))?$', line)
        if not match:
            continue
        key, value = match.group(1), (match.group(2) or '').strip()
        if key in fields:
            raise SaveError('frontmatter con clave duplicada')
        fields[key] = value
    required = {'type', 'status', 'created', 'reviewed', 'tags'}
    if not required.issubset(fields):
        raise SaveError('frontmatter fuente requiere type/status/created/reviewed/tags')
    for key, expected in (('type', 'inbox'), ('status', 'draft')):
        actual = fields[key].split('#', 1)[0].strip().strip('"\'')
        if actual != expected:
            raise SaveError(f'frontmatter debe conservar {key}: {expected}')
    for key in ('created', 'reviewed'):
        value = fields[key].split('#', 1)[0].strip()
        if not value or value.casefold() in {'null', 'none', '~'}:
            raise SaveError(f'frontmatter {key} no puede estar vacío')
    if fields['tags'] in {'[]', 'null', 'none', '~'}:
        raise SaveError('frontmatter tags debe conservar etiquetas')


def read_content_file(value):
    source = Path(value)
    try:
        resolved = source.resolve(strict=True)
        if resolved.is_relative_to(VAULT.resolve(strict=True)):
            raise SaveError('content-file debe estar fuera del vault')
        fd = host.secure_open(source, os.O_RDONLY)
    except SaveError:
        raise
    except ValueError:
        raise SaveError('symlink/junction en archivo de contenido rechazado') from None
    except (OSError, RuntimeError):
        raise SaveError('content-file no accesible o symlink rechazado') from None
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise SaveError('content-file debe ser archivo regular')
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise SaveError('contenido superior a 24 KB')
    return canonical_content(raw)


def note_path(value):
    if not isinstance(value, str) or not value or '\\' in value or '//' in value:
        raise SaveError('ruta Inbox inválida')
    p = PurePosixPath(value)
    if (p.is_absolute() or '..' in p.parts or '.' in p.parts
            or len(p.parts) < 2 or p.parts[0] != '00-Inbox'
            or p.suffix != '.md' or any(part.startswith('.') for part in p.parts)
            or any(ord(char) < 32 for char in value)
            or not host.valid_note_parts(p.parts)):
        raise SaveError('solo se admiten rutas Markdown nuevas bajo 00-Inbox/')
    lower_parts = [part.casefold() for part in p.parts]
    filename = lower_parts[-1]
    if (any(part in {'backup', 'backups', 'fixture', 'fixtures', 'test-fixtures', '.trash'}
            for part in lower_parts)
            or any(token in filename for token in ('.bak', '.backup', '.fixture'))
            or filename.startswith(('wiki-index', 'wiki-indice', 'wiki-sintesis', 'wiki-mantenimiento'))):
        raise SaveError('ruta reservada para índice, síntesis, mantenimiento, backup o fixture')
    # Reject symlinks in the vault path and every existing path component.
    current = VAULT
    for part in (None, *p.parts):
        if part is not None:
            current = current / part
        try:
            if host.is_link(current):
                raise SaveError('symlink en ruta de nota rechazado')
        except OSError:
            raise SaveError('no se pudo verificar la ruta de nota') from None
    return p.as_posix()


def private_dir(path):
    host.private_dir(path)


def atomic_json(path, value):
    if host.is_link(path):
        raise SaveError('symlink en recibo/propuesta rechazado')
    fd, tmp = tempfile.mkstemp(prefix='.receipt-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            host.chmod_fd(stream.fileno(), 0o600)
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        host.sync_directory(path.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Saver:
    def __init__(self, cli=None, state=None):
        self.cli = cli or pending.CLI()
        self.state = Path(state) if state is not None else STATE
        private_dir(self.state)

    @contextlib.contextmanager
    def locked(self):
        with host.locked(self.state / '.lock'):
            yield

    def receipt_path(self, ident):
        return self.state / (ident + '.json')

    def load_receipt(self, ident):
        path = self.receipt_path(ident)
        if host.is_link(path):
            raise SaveError('symlink en recibo rechazado')
        try:
            fd = host.secure_open(path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        except OSError:
            raise SaveError('recibo no accesible') from None
        with os.fdopen(fd, 'r', encoding='utf-8') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or not host.private_stat(info)):
                raise SaveError('permisos de recibo inválidos')
            record = json.load(stream)
        if (not isinstance(record, dict) or not isinstance(record.get('path'), str)
                or not isinstance(record.get('content_sha256'), str)
                or record.get('id') != ident
                or record.get('id') != digest(record['path'] + '\0' + record['content_sha256'])):
            raise SaveError('recibo inválido; requiere revisión manual')
        return record

    def reserve(self, path, content):
        ident = digest(path + '\0' + digest(content))
        # A path is single-use: changed content requires a different, reviewed filename.
        for receipt in self.state.glob('*.json'):
            if receipt.name.endswith('.proposal.json'):
                continue
            if host.is_link(receipt):
                raise SaveError('symlink en recibo rechazado')
            try:
                prior = json.loads(receipt.read_text(encoding='utf-8'))
            except (OSError, json.JSONDecodeError):
                raise SaveError('recibo no legible; no se procede') from None
            if not isinstance(prior, dict):
                raise SaveError('recibo con formato inválido; no se procede')
            if prior.get('path') == path and prior.get('content_sha256') != digest(content):
                raise SaveError('ruta ya reservada con otro contenido; no se sobrescribe')
        existing = self.load_receipt(ident)
        if existing:
            return existing, False
        record = dict(version=1, id=ident, path=path, content_sha256=digest(content),
                      created=now(), saved_state='reserved', classification_state='not_attempted')
        target = self.receipt_path(ident)
        fd = host.secure_open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        host.sync_directory(self.state)
        return record, True

    def save_receipt(self, record):
        atomic_json(self.receipt_path(record['id']), record)

    def output(self, record, detail=''):
        saved = record.get('saved_state', 'unknown')
        classification = record.get('classification_state', 'not_attempted')
        suffix = ('; propuesta=' + record['proposal_path'] if classification == 'proposed'
                  and record.get('proposal_path') else '')
        reason = ('; detalle=' + record['classification_detail']
                  if record.get('classification_detail') else '')
        print(f"guardado={saved}; clasificación={classification}{suffix}{reason}{detail}")

    def enqueue_outbox(self, path, content, related):
        fd, temporary = tempfile.mkstemp(prefix='.outbox-content-', dir=self.state)
        try:
            with os.fdopen(fd, 'wb') as stream:
                host.chmod_fd(stream.fileno(), 0o600)
                stream.write(content.encode('utf-8'))
                stream.flush()
                os.fsync(stream.fileno())
            args = [sys.executable, '-B', str(PENDING), 'enqueue', '--path', path,
                    '--content-file', temporary]
            for item in related:
                args.extend(['--related', item])
            args.append('--reviewed-no-secrets')
            try:
                result = subprocess.run(args, capture_output=True, text=True, encoding='utf-8', timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                raise SaveError('no se pudo conservar en outbox') from None
            if result.returncode:
                raise SaveError('pending.py rechazó la entrada; revisar manualmente')
            try:
                queued = json.loads(result.stdout)
            except json.JSONDecodeError:
                raise SaveError('respuesta de pending.py no verificable') from None
            expected = digest(path + '\0' + content)
            if queued.get('id') != expected or queued.get('path') != path or queued.get('status') != 'pending':
                raise SaveError('recibo de outbox no coincide')
            return queued
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def classify_once(self, record, content):
        if not os.environ.get('TEAMOROUTER_API_KEY'):
            record['classification_state'] = 'skipped'
            record['classification_detail'] = 'missing_key; alternativa manual Jev CLI'
            self.save_receipt(record)
            return
        if not ENGINE.is_file():
            record['classification_state'] = 'skipped'
            record['classification_detail'] = 'engine_unavailable; no remote request'
            self.save_receipt(record)
            return
        proposal = self.state / (record['id'] + '.proposal.json')
        if proposal.exists() or host.is_link(proposal):
            record['classification_state'] = 'uncertain'
            record['classification_detail'] = 'proposal_path_occupied; no retry'
            self.save_receipt(record)
            return

        # Durable intent before any network operation: a crash leaves this non-retryable state.
        record['classification_state'] = 'uncertain'
        record['classification_attempted'] = True
        record['classification_detail'] = 'request_started; outcome may be unknown; no retry'
        record['classification_started'] = now()
        record['proposal_path'] = str(proposal)
        self.save_receipt(record)
        command = [sys.executable, '-B', str(ENGINE), 'classify', '--vault', str(VAULT),
                   record['path'], '--remote', '--proposal', str(proposal)]
        try:
            result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=60)
        except subprocess.TimeoutExpired:
            record['classification_detail'] = 'timeout; outcome uncertain; no retry; alternativa manual Jev CLI'
            self.save_receipt(record)
            return
        except OSError:
            record['classification_state'] = 'failed'
            record['classification_detail'] = 'engine_unavailable; no retry; alternativa manual Jev CLI'
            self.save_receipt(record)
            return

        if result.returncode == 0 and self.valid_proposal(proposal, record, content):
            record['classification_state'] = 'proposed'
            record['classification_detail'] = 'revisión humana obligatoria; no se aplicó ni movió la nota'
        else:
            # The request may have reached Jev even if local contract/proposal validation failed.
            record['classification_state'] = 'failed'
            record['classification_detail'] = 'engine_or_contract_failure; no retry; alternativa manual Jev CLI'
        self.save_receipt(record)

    @staticmethod
    def valid_proposal(path, record, content):
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or not host.private_stat(info)):
                return False
            data = json.loads(path.read_text(encoding='utf-8'))
            return (data.get('version') == 1 and data.get('vault') == str(VAULT)
                    and data.get('source') == record['path']
                    and data.get('sha256') == digest(content.encode('utf-8'))
                    and data.get('origin') == 'remote-teamorouter-jev')
        except (OSError, json.JSONDecodeError, AttributeError):
            return False

    def recover(self, record, content, no_jev=False):
        if record.get('saved_state') != 'outbox' or not record.get('pending_id'):
            raise SaveError('--recover solo se permite para una entrada guardada en outbox')
        queue = pending.Queue(state=pending.STATE, cli=self.cli)
        try:
            queued_record = queue.load(record['pending_id'])
            if queued_record['path'] != record['path'] or queued_record['content'] != content:
                raise SaveError('entrada outbox distinta del recibo; revisión manual')
            before = self.cli.read(record['path'])
            header, _ = pending.Queue.split_content(queued_record['content'])
            expected_source = header + pending.Queue.block(queued_record) + '\n'
            if before is not None and before != expected_source:
                record['saved_state'] = 'collision'
                record['classification_state'] = 'skipped'
                record['classification_detail'] = 'el destino apareció antes de la recuperación; no se sobrescribe'
                self.save_receipt(record)
                raise SaveError('colisión durante recuperación; no se sobrescribe ni clasifica')
            queued = queue.recover(record['pending_id'])
        except SaveError:
            raise
        except (ValueError, RuntimeError, OSError, KeyError):
            record['recovery_state'] = 'pending; CLI no disponible o recuperación requiere revisión'
            self.save_receipt(record)
            record['classification_state'] = 'skipped'
            record['classification_detail'] = 'outbox conservada; recuperar cuando Obsidian esté disponible'
            return
        # Recovery is explicit and only source_verified confirms the official CLI readback.
        if queued.get('status') != 'source_verified':
            raise SaveError('pending.py no verificó la fuente')
        source_content = self.cli.read(record['path'])
        if not isinstance(source_content, str) or source_content != expected_source:
            raise SaveError('readback de recuperación no verificable')
        validate_source_invariants(source_content)
        record['saved_state'] = 'recovered_verified'
        record['recovered_at'] = now()
        record['recovery_state'] = 'source_verified'
        self.save_receipt(record)
        if no_jev:
            record['classification_state'] = 'skipped'
            record['classification_detail'] = '--no-jev; usar Jev CLI manualmente si procede'
            self.save_receipt(record)
        elif not record.get('classification_attempted'):
            self.classify_once(record, source_content)

    def run(self, args):
        path = note_path(args.path)
        content = read_content_file(args.content_file)
        related = list(args.related) if args.related else list(DEFAULT_RELATED)
        related = sorted(set(pending.note_path(x) for x in related))
        if not related or path in related:
            raise SaveError('--related debe incluir destinos distintos de la fuente')
        with self.locked():
            record, fresh = self.reserve(path, content)
            if not fresh:
                if args.recover and record.get('saved_state') == 'outbox':
                    # Recover uses the original private pending record; no implicit replay on repeats.
                    self.recover(record, content, args.no_jev)
                    self.output(record)
                    return 0
                if args.recover:
                    raise SaveError('--recover requiere una nota previamente conservada en outbox')
                if record.get('saved_state') == 'collision':
                    raise SaveError('operación previa detectó colisión; no se sobrescribió')
                if record.get('saved_state') not in {'verified', 'outbox', 'recovered_verified'}:
                    self.output(record, '; requiere revisión manual; no se repite escritura')
                    return 1
                self.output(record, '; repetición idempotente; sin nueva llamada')
                return 0
            if args.recover:
                raise SaveError('--recover requiere una nota previamente conservada en outbox')

            try:
                availability = self.cli.status()
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                availability = 'cli_connection_error'
            if availability != 'available':
                try:
                    queued = self.enqueue_outbox(path, content, related)
                except SaveError:
                    record['saved_state'] = 'outbox_failed'
                    record['classification_state'] = 'skipped'
                    record['classification_detail'] = 'Obsidian no disponible; outbox falló, conservar content-file'
                    self.save_receipt(record)
                    raise
                record['saved_state'] = 'outbox'
                record['pending_id'] = queued['id']
                record['classification_state'] = 'skipped'
                record['classification_detail'] = 'Obsidian no disponible; usar --recover explícito más tarde'
                self.save_receipt(record)
                self.output(record, '; fallback=outbox; revisar fuente y wikificación manualmente')
                return 0

            # CLI/API guard checks every path component; note bodies are never read from disk.
            if self.cli.read(path) is not None:
                record['saved_state'] = 'collision'
                record['classification_state'] = 'skipped'
                record['classification_detail'] = 'la nota ya existía antes del wrapper'
                self.save_receipt(record)
                raise SaveError('colisión: no se sobrescribe ni clasifica una nota preexistente')
            parent = VAULT / Path(*PurePosixPath(path).parts[:-1])
            if not parent.is_dir():
                record['saved_state'] = 'not_saved'
                record['classification_state'] = 'skipped'
                self.save_receipt(record)
                raise SaveError('el directorio de Inbox debe existir previamente')
            try:
                self.cli.write(path, None, content)
                readback = self.cli.read(path)
            except (RuntimeError, OSError):
                record['saved_state'] = 'uncertain'
                record['classification_state'] = 'skipped'
                record['classification_detail'] = 'escritura/readback incierto; no se clasifica ni repite'
                self.save_receipt(record)
                self.output(record, '; fallback=manual/outbox; revisar estado antes de reintentar')
                return 1
            if readback != content:
                record['saved_state'] = 'readback_mismatch'
                record['classification_state'] = 'skipped'
                record['classification_detail'] = 'lectura CLI distinta; no se clasifica'
                self.save_receipt(record)
                self.output(record, '; fallback=manual; requiere revisión')
                return 1

            record['saved_state'] = 'verified'
            record['saved_at'] = now()
            self.save_receipt(record)
            if args.no_jev:
                record['classification_state'] = 'skipped'
                record['classification_detail'] = '--no-jev; usar Jev CLI manualmente si procede'
                self.save_receipt(record)
            else:
                self.classify_once(record, content)
            self.output(record)
            return 0


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--path', required=True, help='ruta nueva relativa, bajo 00-Inbox/')
    parser.add_argument('--content-file', required=True, help='archivo UTF-8 de contenido, fuera del vault')
    parser.add_argument('--reviewed-no-secrets', action='store_true', required=True)
    parser.add_argument('--no-jev', action='store_true', help='guardar/verificar sin clasificación remota')
    parser.add_argument('--recover', action='store_true', help='recuperar explícitamente una entrada de outbox')
    parser.add_argument('--related', action='append', help='destino wiki relacionado; repetible en modo outbox')
    args = parser.parse_args(argv)
    try:
        return Saver().run(args)
    except (SaveError, ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
