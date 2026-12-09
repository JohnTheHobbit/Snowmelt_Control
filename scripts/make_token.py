#!/usr/bin/env python3
"""
Generate an agent API token.

Usage:
    python scripts/make_token.py <name> <role>

Roles: observer, diagnostician, operator, maintainer

Prints the plaintext token ONCE (give it to the agent, e.g. as the
SNOWMELT_TOKEN env var on the Paperclip host) and the YAML entry to add
under api.tokens in secrets.yaml. Only the SHA-256 hash is stored on the Pi.
"""

import hashlib
import re
import secrets
import sys

ROLES = ['observer', 'diagnostician', 'operator', 'maintainer']


def main():
    if len(sys.argv) != 3 or sys.argv[2] not in ROLES:
        print(__doc__)
        sys.exit(1)
    name, role = sys.argv[1], sys.argv[2]
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', name):
        print("Name may only contain letters, digits, '.', '_' and '-'")
        sys.exit(1)
    token = 'sm_' + secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode('utf-8')).hexdigest()
    print(f"Token for '{name}' ({role}) - store it now, it is not saved anywhere:\n")
    print(f"    {token}\n")
    print("Add to secrets.yaml on the Pi:\n")
    print("api:\n  tokens:")
    print(f"    - name: {name}\n      role: {role}\n      sha256: \"{digest}\"")


if __name__ == '__main__':
    main()
