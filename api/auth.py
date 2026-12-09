"""
API authentication: bearer tokens mapped to cumulative roles.

Tokens are configured in secrets.yaml as SHA-256 hashes only:

  api:
    tokens:
      - name: paperclip-diagnostics
        role: diagnostician
        sha256: "<hex digest>"

Generate with: python scripts/make_token.py <name> <role>
"""

import hashlib
import hmac
import logging
from dataclasses import dataclass
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# Ordered least -> most privileged. Each role includes all roles before it.
ROLES: List[str] = ['observer', 'diagnostician', 'operator', 'maintainer']

ROLE_DESCRIPTIONS: Dict[str, str] = {
    'observer': 'Read-only: health, state, sensors, relays, setpoints, metrics.',
    'diagnostician': 'Observer + diagnostics, log tail, audit log. Read-only.',
    'operator': 'Diagnostician + enable/disable systems, setpoints (within limits), '
                'eco schedule, shutdown timer, 1-Wire bus reset.',
    'maintainer': 'Operator + timed manual relay overrides and service restart.',
}


def role_rank(role: str) -> int:
    return ROLES.index(role)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class Principal:
    name: str
    role: str

    def has(self, required_role: str) -> bool:
        return role_rank(self.role) >= role_rank(required_role)

    @property
    def granted_roles(self) -> List[str]:
        return ROLES[:role_rank(self.role) + 1]


class TokenStore:
    """Validates bearer tokens against configured SHA-256 hashes"""

    def __init__(self, token_config: Optional[List[Dict]]):
        self._entries: List[tuple] = []
        for entry in token_config or []:
            try:
                name, role, digest = entry['name'], entry['role'], entry['sha256'].lower()
            except (KeyError, TypeError, AttributeError):
                logger.error(f"Ignoring malformed API token entry: {entry!r:.40}")
                continue
            if role not in ROLES:
                logger.error(f"Ignoring API token '{name}': unknown role '{role}'")
                continue
            if len(digest) != 64:
                logger.error(f"Ignoring API token '{name}': sha256 must be 64 hex chars")
                continue
            self._entries.append((digest, Principal(name, role)))
        logger.info(f"API token store loaded {len(self._entries)} token(s)")

    def __len__(self):
        return len(self._entries)

    def authenticate(self, authorization_header: Optional[str]) -> Optional[Principal]:
        """Return the Principal for 'Bearer <token>', or None"""
        if not authorization_header:
            return None
        scheme, _, token = authorization_header.partition(' ')
        if scheme.lower() != 'bearer' or not token.strip():
            return None
        digest = hash_token(token.strip())
        match = None
        for stored, principal in self._entries:
            # Compare against every entry to keep timing uniform
            if hmac.compare_digest(stored, digest):
                match = principal
        return match
