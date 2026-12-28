"""Standalone, zero-dependency agent-native task tracker package."""

from __future__ import annotations

from .cli import main, register_subparser
from .core import (
    BINDING_KINDS,
    BLOCKER_KINDS,
    CANCEL_REASONS,
    CLOSE_REASONS,
    IMPACTS,
    KINDS,
    LINK_RELS,
    PRIORITIES,
    STATUSES,
    NoopWorkspaceObserver,
    TrackerEngine,
    TrackerError,
    WorkspaceObserver,
)
from .store import SQLiteStore

__all__ = [
    "BINDING_KINDS",
    "BLOCKER_KINDS",
    "CANCEL_REASONS",
    "CLOSE_REASONS",
    "IMPACTS",
    "KINDS",
    "LINK_RELS",
    "PRIORITIES",
    "STATUSES",
    "NoopWorkspaceObserver",
    "SQLiteStore",
    "TrackerEngine",
    "TrackerError",
    "WorkspaceObserver",
    "main",
    "register_subparser",
]
