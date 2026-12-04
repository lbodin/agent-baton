"""agent-baton: zero-dependency multi-agent task locking, worktrees, and handoffs."""

from __future__ import annotations

__version__ = "0.2.0"


class BatonError(Exception):
    """Base error for all agent-baton operational failures."""


class GitError(BatonError):
    """Raised when a git repository check or command fails."""


class BoardError(BatonError):
    """Raised when .handoff/BOARD.md is missing, malformed, or invalid."""


class LockExistsError(BatonError):
    """Raised when a task lock already exists (active or partial)."""


class StateError(BatonError):
    """Raised when a requested task state transition is invalid."""


class OwnershipError(BatonError):
    """Raised when file ownership overlaps or branch diffs escape scope."""


class RosterError(BatonError):
    """Raised when ~/.config/agent-baton/roster.json is missing, invalid, or unusable."""
