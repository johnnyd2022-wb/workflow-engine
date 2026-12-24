"""Which details of a finding a person may read: the same answers as the activity history.

A check runs once for the whole business and part of its result is cached for everyone, so it can't leave
anything out for one reader. Instead it marks an entry that holds details not everyone may read::

    {"id": ..., "title": "Sale INV-1 needs a batch match", ...,
     "restricted": {"needs": "sales", "show": {"id": ..., "title": "1 sale needs a batch match", ...}}}

``needs`` is one of ``Viewer.answers()``. Someone without it gets ``show`` in place of the whole entry, so a
field added to the entry later stays hidden until it is added to ``show``. Entries may share one ``show``:
it is listed once. The marker itself is never sent.

``own`` is optional: ``{"user_id": ..., "show": {...}}`` is what that one person gets instead of ``show``, for
work assigned to someone who can't read the rest.
"""

from __future__ import annotations

from typing import Any

from app.features.activity_log.services.event_visibility import Viewer

RESTRICTED = "restricted"


def for_viewer(value: Any, viewer: Viewer) -> Any:
    """A copy of ``value`` as ``viewer`` may read it. The original, which may be cached, is not touched."""
    if isinstance(value, dict):
        marker = value.get(RESTRICTED)
        if marker is not None and marker["needs"] not in viewer.answers():
            own = marker.get("own")
            if own and viewer.user_id is not None and own["user_id"] == str(viewer.user_id):
                return dict(own["show"])
            return dict(marker["show"])
        return {key: for_viewer(entry, viewer) for key, entry in value.items() if key != RESTRICTED}
    if isinstance(value, (list, tuple)):
        rows = []
        for entry in value:
            row = for_viewer(entry, viewer)
            replaced = isinstance(entry, dict) and RESTRICTED in entry
            if not (replaced and row in rows):
                rows.append(row)
        return rows
    return value
