"""Deleting links whose ends no object answers for any more.

The receivers in :mod:`apps.links.cleanup` drop an object's links as it is
deleted, but an end can still outlive its object: raw SQL, an install upgraded
from before the receivers existed, or a Vigil object deleted on the Vigil side.

An end counts as gone only when its type is registered, its source can answer
right now, and it says no such object exists. Being hidden from someone, or in
another organization, is not being gone. An end whose type can't answer proves
nothing, so its link stays.
"""

from django.contrib.auth import get_user_model

from .models import DynamicLink
from .registry import get_resolver

_CHUNK = 500


def _reader():
    return get_user_model().objects.filter(role="admin", is_active=True).order_by("pk").first()


def _live_ids(type: str, ids: set[str], reader) -> set[str] | None:
    """The ids of `type` that still name an object, or None when the type can't say."""
    try:
        resolver = get_resolver(type)
    except KeyError:
        return None
    if not resolver.available(reader):
        return None
    ordered = sorted(ids)
    live: set[str] = set()
    for start in range(0, len(ordered), _CHUNK):
        live.update(resolver.existing(ordered[start : start + _CHUNK], reader))
    return live


def is_gone(type: str, id: str) -> bool:
    """Whether this end provably no longer names an object."""
    reader = _reader()
    if reader is None:
        return False
    live = _live_ids(type, {id}, reader)
    return live is not None and id not in live


def prune_links() -> dict[str, int]:
    """Delete every link with an end that is gone. Returns how many went, by that end."""
    reader = _reader()
    if reader is None:
        return {}
    rows = list(
        DynamicLink.objects.values_list(
            "pk", "source_type", "source_id", "target_type", "target_id"
        )
    )
    wanted: dict[str, set[str]] = {}
    for _, source_type, source_id, target_type, target_id in rows:
        wanted.setdefault(source_type, set()).add(source_id)
        wanted.setdefault(target_type, set()).add(target_id)
    live = {type: _live_ids(type, ids, reader) for type, ids in wanted.items()}

    def gone(type, id):
        return live[type] is not None and id not in live[type]

    removed: dict[str, int] = {}
    doomed = []
    for pk, source_type, source_id, target_type, target_id in rows:
        if gone(source_type, source_id):
            dead = source_type
        elif gone(target_type, target_id):
            dead = target_type
        else:
            continue
        doomed.append(pk)
        removed[dead] = removed.get(dead, 0) + 1
    for start in range(0, len(doomed), _CHUNK):
        DynamicLink.objects.filter(pk__in=doomed[start : start + _CHUNK]).delete()
    return removed


def removed_summary(removed: dict[str, int]) -> str:
    return ", ".join(f"{kind} {count}" for kind, count in sorted(removed.items()))
