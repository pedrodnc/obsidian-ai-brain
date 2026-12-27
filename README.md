# Obsidian AI-Brain

A reusable skill and Python helpers for capturing technical decisions across AI coding sessions. Agents search for an existing note first, save new material through the Obsidian CLI and verify the resulting text. If the CLI is unavailable, a local outbox preserves pending work.

## Try the isolated tests

Use Python 3.12 or later. The helpers use the standard library. The test suite uses temporary directories and simulated CLI responses.

```sh
python -X utf8 -m unittest discover -v
python save.py --help
python pending.py --help
```

The Windows junction test needs permission to create a temporary directory junction. Platform-specific tests may be skipped on other hosts.

## Set up a vault

1. Install the Obsidian CLI and open a vault named `AI-Brain` with a `00-Inbox` folder. Use a disposable vault for first use.
2. Check the paths in `brain_platform.py`. The Windows default is `Documents/Obsidian/AI-Brain` under the user home. On WSL set `AI_BRAIN_WINDOWS_HOME` to the mounted Windows user directory. Linux defaults to `~/Documents/AI-Brain/AI-Brain`.
3. Place this directory in the skill location supported by your agent and load [SKILL.md](SKILL.md). Run commands from this directory. Keep source drafts outside the vault.
4. Use `--no-jev` for local saves. The optional Jev integration expects a separately installed `~/bin/jev-workflow.py` and a provider key. This repository includes the proposal interface and validation only. Remote classification sends note content to a provider and requires explicit permission.

## How it works

The saver checks Markdown metadata, path boundaries and readback. A receipt records each operation so retries can reconcile uncertain results. The pending queue tracks drafts separately from verified saves. Review a proposal before moving a note. Keep the vault, outbox, backups, logs and keys outside this repository.

## License

[MIT](LICENSE)
