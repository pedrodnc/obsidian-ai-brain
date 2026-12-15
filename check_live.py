"""Manual live synthetic smoke test. Never closes/starts Obsidian; trashes own fixtures."""
import json
import os
from pathlib import Path
import uuid

import pending
import brain_platform as host
import save
from types import SimpleNamespace


def main():
    os.umask(0o077)
    cli = pending.CLI()
    if cli.status() != 'available':
        raise RuntimeError('Obsidian no disponible; prueba viva no ejecutada')
    ident = uuid.uuid4().hex
    root = pending.STATE/'tests'/ident
    q = pending.Queue(root, cli)
    source = f'00-Inbox/fixture-pending-{ident}.md'
    index = f'00-Inbox/fixture-index-{ident}.md'
    content = f'# Fixture sintético\nPrueba local de outbox {ident}; no es fuente wiki.\n'
    r = q.enqueue(source, content, [index])
    assert q.enqueue(source, content, [index])['id'] == r['id']
    assert q.recover(r['id'])['status'] == 'source_verified'
    first = cli.read(source)
    assert first.count(q.block(r)) == 1
    assert q.recover(r['id'])['status'] == 'source_verified'
    assert cli.read(source) == first
    try:
        q.finish(r['id'], {index: 'Contenido ausente, no se incorpora.'})
    except RuntimeError:
        pass
    else:
        raise AssertionError('finish aceptó evidencia ausente')
    assert q.load(r['id'])['status'] == 'source_verified'
    index_text = f'# Fixture índice\n[[{source[:-3]}|Resultado sintético]] — {ident}.\n'
    pending.backup([], [str(pending.VAULT/index)])
    cli.write(index, None, index_text)
    assert cli.read(index) == index_text
    assert q.finish(r['id'], {index: index_text.strip()})['status'] == 'incorporated'
    assert q.recover(r['id'])['status'] == 'incorporated'
    assert cli.read(source) == first
    links = cli.call('JSON.stringify(app.metadataCache.getFirstLinkpathDest('
                     f'{json.dumps(source[:-3])},{json.dumps(index)})?.path ?? null)')
    assert links == source
    failed = q.enqueue(f'no-such-folder-{ident}/fixture.md', content, [index])
    try:
        q.recover(failed['id'])
    except RuntimeError:
        pass
    else:
        raise AssertionError('escritura a carpeta ausente no falló')
    assert q.load(failed['id'])['status'] == 'pending'
    # Own synthetic notes only, strict preimage, official API trash, never unlink.
    for path, expected in [(source, first), (index, index_text)]:
        assert cli.read(path) == expected
        result = cli.call('JSON.stringify(await (async()=>{' +
                         host.vault_guard(pending.VAULT, 'vault') +
                         f'const f=app.vault.getAbstractFileByPath({json.dumps(path)});'
                         f'if(!f||await app.vault.read(f)!=={json.dumps(expected)})throw Error("changed");'
                         'await app.fileManager.trashFile(f);return true;})())')
        assert result is True and cli.read(path) is None
    # Exercise the new-source saver against the live CLI, without Jev/network.
    save_root = save.STATE / 'tests' / ident
    host.private_dir(save_root)
    content_file = save_root / 'source.md'
    save_path = f'00-Inbox/validacion-script-{ident}.md'
    saved_content = ('---\ntype: inbox\nstatus: draft\ncreated: 2026-10-12\n'
                     'reviewed: 2026-10-12\ntags: [synthetic]\n---\n\n'
                     f'# Validación sintética\nUTF-8: decisión — 日本語 🎯. {ident}\n')
    content_file.write_text(saved_content, encoding='utf-8')
    saver = save.Saver(cli, save_root)
    args = SimpleNamespace(path=save_path, content_file=content_file,
                           no_jev=True, reviewed_no_secrets=True, recover=False, related=None)
    assert saver.run(args) == 0
    assert cli.read(save_path) == saved_content
    receipt = saver.load_receipt(save.digest(save_path + '\0' + save.digest(saved_content)))
    assert receipt['saved_state'] == 'verified'
    assert receipt['classification_state'] == 'skipped'
    assert saver.run(args) == 0
    assert cli.read(save_path) == saved_content
    result = cli.call('JSON.stringify(await (async()=>{' + host.vault_guard(pending.VAULT) +
                      f'const f=app.vault.getAbstractFileByPath({json.dumps(save_path)});'
                      f'if(!f||await app.vault.read(f)!=={json.dumps(saved_content)})throw Error("changed");'
                      'await app.fileManager.trashFile(f);return true;})())')
    assert result is True and cli.read(save_path) is None
    report = dict(timestamp=pending.now(), state=str(root), source_id=r['id'],
                  source_path=source, live_available=True, dedup=True,
                  finish_failure_retained=True, write_failure_retained=True,
                  verified_finish=True, link_resolved=True, fixtures_trashed=True,
                  application_closed_test=False, saver_verified=True,
                  saver_idempotent=True, utf8_verified=True, jev_requests=0)
    pending.atomic(root/'report.json', report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
