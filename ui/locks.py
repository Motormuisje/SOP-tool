"""Shared inter-route locks.

``engine_rebuild_lock`` serializes every full engine build/install:
/api/calculate, dynamic-product CRUD, structural config rebuilds, the
session-switch restore path and the apply of a reviewed instance. Rebuilds
take seconds and swap ``sess['engine']`` plus the baseline/override stores;
two running concurrently would race on those and leave a half-installed
engine. RLock so a locked path may call helpers that also take the lock.

The planner's edits (plan cells, value aux, undo/redo, machine parameters)
take it too (``serialized_with_rebuilds``): an edit that landed while a
rebuild built its new engine changed the old engine only, was missing from
the new one until the next rebuild, and was undone altogether when the
rebuild failed and restored the session it had copied before the edit. An
edit now waits for the rebuild and applies to the engine that holds.
"""

import functools
import threading

engine_rebuild_lock = threading.RLock()


def serialized_with_rebuilds(view):
    """Route decorator: the view runs holding engine_rebuild_lock, so it reads the
    active session and its engine after any build in progress has installed."""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        with engine_rebuild_lock:
            return view(*args, **kwargs)
    return wrapper
