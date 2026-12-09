"""
Snowmelt Control System - Agent/Automation REST API

Role-scoped HTTP API for AI agents and automation. Roles are cumulative:
observer < diagnostician < operator < maintainer.
"""

from .auth import ROLES, Principal, TokenStore
from .audit import AuditLog
from .server import ApiServer

__all__ = ['ROLES', 'Principal', 'TokenStore', 'AuditLog', 'ApiServer']
