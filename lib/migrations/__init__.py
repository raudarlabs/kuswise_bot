"""Numbered schema migrations for 2.0 (see WORKSTREAMS.md).

Why: before 2.0 every DDL change edited one ``init_db`` and bumped one
``SCHEMA_VERSION`` string in ``lib/database.py``. Parallel workstreams would
all collide on that line. Now each change is its own file here, and
``SCHEMA_VERSION`` is derived from the set of files.

How to add one:

1. Pick the next free id inside your stream's range in ``RANGES``.
2. Create ``lib/migrations/m<id>_<short_name>.py`` (id zero-padded to 3)
   with a module-level ``up(cur)`` that runs idempotent DDL only:
   ``CREATE TABLE IF NOT EXISTS``, ``ADD COLUMN IF NOT EXISTS``,
   ``CREATE INDEX IF NOT EXISTS``. No data rewrites, no DROP.
3. Prefer new tables over new ``user_profiles`` columns; a new profile
   column also has to go into ``PROFILE_COLUMNS`` and
   ``_ALLOWED_PROFILE_FIELDS`` in ``lib/database.py``, which every stream
   shares.

``init_db`` runs the legacy DDL first, then every migration in id order,
then stamps ``SCHEMA_VERSION``. Because all DDL is idempotent, rerunning the
whole list on a version change is safe.
"""
from __future__ import annotations

import hashlib
import importlib
import os
import re

# Id ranges per workstream (letters as in WORKSTREAMS.md). 1-99 is for
# the foundation and for the main session's integration fixes.
RANGES: dict[str, tuple[int, int]] = {
    "foundation": (1, 99),
    "A": (100, 119),
    "B": (120, 139),
    "C": (140, 159),
    "D": (160, 179),
    "G": (180, 199),
    "E": (200, 219),
    "F": (220, 239),
    "H": (240, 259),
    "J": (260, 279),
    "K": (280, 299),
    "I": (300, 319),
    "family": (320, 339),
}

_HERE = os.path.dirname(os.path.abspath(__file__))
_NAME_RE = re.compile(r"^m(\d{3})_[a-z0-9_]+\.py$")


def discover() -> list[tuple[int, str]]:
    """(id, module name) for every migration file, sorted by id."""
    found = []
    for name in os.listdir(_HERE):
        m = _NAME_RE.match(name)
        if m:
            found.append((int(m.group(1)), name[:-3]))
    return sorted(found)


def version_suffix() -> str:
    """Empty with no migrations (keeps the pre-2.0 SCHEMA_VERSION as is);
    otherwise a short hash of the migration names, so adding, renaming or
    removing a file changes the version."""
    items = discover()
    if not items:
        return ""
    digest = hashlib.sha1("|".join(n for _, n in items).encode()).hexdigest()[:8]
    return f"+m{items[-1][0]:03d}.{digest}"


def apply_all(cur) -> None:
    """Run every migration's ``up(cur)`` in id order."""
    for _, module_name in discover():
        module = importlib.import_module(f"lib.migrations.{module_name}")
        module.up(cur)
