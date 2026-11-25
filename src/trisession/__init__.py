"""三原会话协作试点实现包。"""

from .core import (ACCEPTANCE_STATE, ATTEMPT_STATE, BRANCH_STATUS, HAND_BACK_STATE, MESSAGE_KINDS,
                   REVIEW_STATE, ROLES, ROLE_TITLES, DomainError, Service)
from .adapters import Registry, SyntheticAdapter, build_registry
from .board import BoardApp

__all__ = [
    "ACCEPTANCE_STATE", "ATTEMPT_STATE", "BRANCH_STATUS", "HAND_BACK_STATE", "MESSAGE_KINDS",
    "REVIEW_STATE", "ROLES", "ROLE_TITLES", "DomainError", "Service", "Registry",
    "SyntheticAdapter", "build_registry", "BoardApp",
]
