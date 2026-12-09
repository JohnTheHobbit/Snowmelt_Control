#!/usr/bin/env python3
"""
Generate an agent API token.

Usage:
    python scripts/make_token.py <name> <role>          print the entry to paste
    python scripts/make_token.py <name> <role> --add    also add it to secrets.yaml
    python scripts/make_token.py --remove <name>        revoke: delete it from secrets.yaml

Roles: observer, diagnostician, operator, maintainer

Prints the plaintext token ONCE (give it to the agent, e.g. as the
SNOWMELT_TOKEN env var on the Paperclip host). Only the SHA-256 hash is
stored on the Pi. With --add or --remove, secrets.yaml (next to main.py) is
backed up first; restart the service to apply the change.
"""

import hashlib
import os
import re
import secrets
import shutil
import sys
import time
from pathlib import Path

ROLES = ['observer', 'diagnostician', 'operator', 'maintainer']
SECRETS_PATH = Path(__file__).resolve().parent.parent / 'secrets.yaml'


def add_to_secrets(path: Path, name: str, role: str, digest: str):
    import yaml
    text = path.read_text(encoding='utf-8') if path.exists() else ''
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise SystemExit(f'{path} is not a YAML mapping; add the entry by hand')
    api = data.get('api') or {}
    tokens = api.get('tokens') or []
    if any(isinstance(t, dict) and t.get('name') == name for t in tokens):
        raise SystemExit(f"A token named '{name}' already exists in {path}; "
                         f"pick another name or remove the old entry first")

    if path.exists():
        _backup(path)

    entry = {'name': name, 'role': role, 'sha256': digest}
    if 'api' not in data:
        # Append a new section, leaving the rest of the file (and comments) untouched
        block = ('\n# Agent API tokens (SHA-256 hashes only) - scripts/make_token.py\n'
                 'api:\n  tokens:\n'
                 f'    - name: {name}\n      role: {role}\n      sha256: "{digest}"\n')
        new_text = text.rstrip('\n') + '\n' + block if text else block.lstrip('\n')
    else:
        # Existing api section: rewrite the file (comments are not preserved;
        # the backup above keeps the original)
        api['tokens'] = tokens + [entry]
        data['api'] = api
        new_text = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)

    # Check the result parses and contains the entry before replacing the file
    check = yaml.safe_load(new_text)
    assert entry in check['api']['tokens']
    _write(path, new_text)
    print(f"Added token '{name}' ({role}) to {path}")
    print('Restart the service to load it:  sudo systemctl restart snowmelt.service')


def remove_from_secrets(path: Path, name: str):
    import yaml
    if not path.exists():
        raise SystemExit(f'{path} not found')
    data = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    tokens = ((data.get('api') or {}).get('tokens')) or []
    kept = [t for t in tokens if not (isinstance(t, dict) and t.get('name') == name)]
    if len(kept) == len(tokens):
        names = [t.get('name') for t in tokens if isinstance(t, dict)]
        raise SystemExit(f"No token named '{name}' in {path}. Tokens: {names}")
    _backup(path)
    data['api']['tokens'] = kept
    # Rewritten with PyYAML: comments are not preserved (the backup keeps them)
    _write(path, yaml.safe_dump(data, sort_keys=False, default_flow_style=False))
    print(f"Removed token '{name}' from {path} ({len(kept)} left)")
    print('Restart the service to apply:  sudo systemctl restart snowmelt.service')


def _backup(path: Path):
    stamp, n = time.strftime('%Y%m%d-%H%M%S'), 0
    backup = path.with_name(f'{path.name}.bak-{stamp}')
    while backup.exists():
        n += 1
        backup = path.with_name(f'{path.name}.bak-{stamp}-{n}')
    shutil.copy2(path, backup)
    print(f'Backed up {path.name} to {backup.name}')


def _write(path: Path, text: str):
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def main():
    if sys.argv[1:2] == ['--remove']:
        if len(sys.argv) != 3:
            print(__doc__)
            sys.exit(1)
        remove_from_secrets(SECRETS_PATH, sys.argv[2])
        return
    args = [a for a in sys.argv[1:] if a != '--add']
    add = '--add' in sys.argv[1:]
    if len(args) != 2 or args[1] not in ROLES:
        print(__doc__)
        sys.exit(1)
    name, role = args
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', name):
        print("Name may only contain letters, digits, '.', '_' and '-'")
        sys.exit(1)
    token = 'sm_' + secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode('utf-8')).hexdigest()

    if add:
        add_to_secrets(SECRETS_PATH, name, role, digest)
        print()
    print(f"Token for '{name}' ({role}) - store it now, it is not saved anywhere:\n")
    print(f"    {token}\n")
    if not add:
        print("Add to secrets.yaml on the Pi:\n")
        print("api:\n  tokens:")
        print(f"    - name: {name}\n      role: {role}\n      sha256: \"{digest}\"")


if __name__ == '__main__':
    main()
