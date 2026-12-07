"""Guarded (compare-and-set) writes for Beanie documents.

Beanie's ``Document.save()`` ``$set``s every top-level field with ``upsert=True``. A service that loads a
document, does slow work and then saves it reverts whatever another writer (another pod, Jarvis Chat, a raw
``update_one``) changed in the meantime, and re-inserts a document that was deleted in the meantime.

``guarded_set`` writes only what this document changed, and only if the stored document still matches the
``expected`` filter (typically ``{"updatedAt": <value as loaded>}``). ``GuardedDocumentMixin`` blocks the
unguarded instance writes on a model once every caller has been converted.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any, NoReturn

from beanie import Document
from beanie.odm.actions import ActionDirections, ActionRegistry, EventTypes
from beanie.odm.utils.dump import get_dict
from beanie.odm.utils.parsing import merge_models, parse_obj
from pymongo import ReturnDocument
from pymongo.asynchronous.client_session import AsyncClientSession

_REVISION_FIELD = "revision_id"
_ID_FIELD = "_id"
_MISSING: Any = object()


def _is_safe_key(key: Any) -> bool:
    """A dict key can be addressed as a dotted path segment only if it is a plain string with no ``.``/``$``."""
    return isinstance(key, str) and key != "" and "." not in key and not key.startswith("$")


def _diff(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    prefix: str,
    to_set: dict[str, Any],
    to_unset: dict[str, str],
) -> None:
    """Collect ``$set``/``$unset`` paths that turn ``old`` into ``new``.

    Nested dicts are recursed into (dotted paths); lists and scalars are replaced whole. Keys removed from a
    nested dict are unset by dotted path. Top-level removals are handled by the caller, which applies the same
    rule (only keys present in ``old``).
    """
    for key, new_value in new.items():
        path = f"{prefix}{key}"
        old_value = old.get(key, _MISSING)
        if old_value is _MISSING:
            to_set[path] = new_value
        elif isinstance(old_value, dict) and isinstance(new_value, dict) and _all_safe_keys(old_value, new_value):
            _diff(old_value, new_value, f"{path}.", to_set, to_unset)
        elif old_value != new_value:
            to_set[path] = new_value
    for key in old:
        if key not in new:
            to_unset[f"{prefix}{key}"] = ""


def _all_safe_keys(*dicts: Mapping[Any, Any]) -> bool:
    # A key containing "." or starting with "$" cannot be addressed by path, so the dict is replaced whole.
    return all(_is_safe_key(key) for d in dicts for key in d)


def _resolve_path(data: Mapping[str, Any], path: str) -> Any:
    current: Any = data
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return None
        current = current[part]
    return current


def _changed_top_level_keys(before: Mapping[str, Any], after: Mapping[str, Any]) -> set[str]:
    """Top-level keys (other than ``_id``) whose value differs between two ``get_dict`` snapshots."""
    keys = {key for key, value in after.items() if before.get(key, _MISSING) != value}
    keys |= {key for key in before if key not in after}
    keys.discard(_ID_FIELD)
    return keys


def _with_hook_fields(fields: Collection[str], hook_changed: Collection[str]) -> list[str]:
    """Add the top-level keys the before-update hooks changed to an explicit ``fields`` list.

    A listed path nested under a hook-changed key (``config.enabled`` when a hook rewrote ``config``) is
    dropped, because the whole key is written instead and Mongo rejects overlapping paths in one update.
    """
    changed = set(hook_changed)
    kept = [path for path in fields if path.split(".", 1)[0] not in changed]
    return kept + sorted(changed)


def _build_update(
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any],
    fields: Collection[str] | None,
    force_fields: Collection[str] = (),
) -> dict[str, dict[str, Any]]:
    to_set: dict[str, Any] = {}
    to_unset: dict[str, str] = {}
    if fields is not None:
        for path in fields:
            value = _resolve_path(new, path)
            if value is None:
                to_unset[path] = ""
            else:
                to_set[path] = value
    elif old is not None:
        if force_fields:
            # A missing baseline value makes the diff set the whole field, or unset it if absent in new.
            old = {**old, **dict.fromkeys(force_fields, _MISSING)}
        _diff(old, new, "", to_set, to_unset)

    for reserved in (_ID_FIELD, _REVISION_FIELD):
        to_set.pop(reserved, None)
        to_unset.pop(reserved, None)

    update: dict[str, dict[str, Any]] = {}
    if to_set:
        update["$set"] = to_set
    if to_unset:
        update["$unset"] = to_unset
    return update


async def guarded_set(
    doc: Document,
    *,
    expected: Mapping[str, Any],
    fields: Collection[str] | None = None,
    force_fields: Collection[str] = (),
    session: AsyncClientSession | None = None,
) -> bool:
    """Write ``doc``'s changes only if the stored document still matches ``expected``.

    The model's before-``Update`` hooks run first (as with ``save()``), so ``updatedAt`` and derived fields such
    as a content hash are refreshed. The update is then built:

    - ``fields is None`` (default): diff the saved state (as loaded) against the current state. Changed
      top-level keys are ``$set``; nested dicts are diffed into dotted paths; keys removed from a nested dict
      are ``$unset`` by dotted path; top-level keys removed since the load (e.g. set to ``None`` on a
      ``keep_nulls = False`` model) are ``$unset``. A field that was absent from the saved state is never
      unset, so fields written meanwhile by raw writers survive. To include a particular top-level
      storage field even when unchanged, pass its name in ``force_fields``. Its entire value is set
      from the serialized document, or unset if absent. The normal diff applies to all other fields.
    - ``fields`` given: ``$set`` those top-level or dotted paths from the current state; paths whose value is
      ``None`` are ``$unset``. Every top-level field a hook changed (``updatedAt``, a content hash) is added
      to the list, so the write still advances ``updatedAt`` and the next writer's guard sees the change. A
      listed path nested under such a field is replaced by the whole field. Hooks read the whole in-memory
      document, so undo any in-memory change you do not mean to persist before the call: a content hash
      recomputed from an unsaved field would otherwise be stored without the content it describes.

    The write is ``find_one_and_update({"_id": doc.id, **expected}, ...)`` without upsert. On success the
    stored document is merged back into ``doc`` (including fields other writers changed since the load) and
    its saved state is reset, so a follow-up ``guarded_set(doc, expected={"updatedAt": doc.updatedAt})``
    matches.

    ``expected`` values must be the values as loaded, or as merged back by the last successful
    ``guarded_set``. Never use an ``updatedAt`` the caller stamped by hand after the load: it was never
    stored, so the guard always misses.

    Only hooks registered for ``Update`` run (``@before_event(..., Update)``). A model whose ``updatedAt``
    hook is registered only for ``Insert``/``Replace``/``Save`` is not stamped here, so a guard on
    ``updatedAt`` never advances and concurrent writers all pass it. Register the hook for ``Update`` before
    guarding such a model on ``updatedAt``.

    Returns ``True`` when written (or when there was nothing to write). Returns ``False`` when no document
    matched: it either changed since the load or was deleted. ``doc`` is then left as mutated; the caller
    should discard it and decide whether to raise, retry or skip.

    Raises:
        ValueError: ``doc.id`` is ``None``, ``force_fields`` contains unsafe or reserved names, or
            both ``fields`` and nonempty ``force_fields`` are given.
        RuntimeError: ``fields`` is ``None`` and ``doc`` has no saved state (e.g. it was built with
            the constructor instead of being loaded, or the model has no state management), so no diff can be computed.
    """
    if doc.id is None:
        raise ValueError(f"guarded_set requires a persisted {type(doc).__name__} (id is None)")
    if fields is not None and force_fields:
        raise ValueError("force_fields can only be used with the default diff")
    if isinstance(force_fields, (str, bytes)):
        raise ValueError("force_fields must be a collection of top-level field names")
    for key in force_fields:
        if not _is_safe_key(key) or "\x00" in key or key in (_ID_FIELD, _REVISION_FIELD):
            raise ValueError(f"Invalid top-level field in force_fields: {key!r}")
    old = doc.get_saved_state()
    if fields is None and old is None:
        raise RuntimeError(
            f"guarded_set on {type(doc).__name__} needs a saved state to diff against; pass explicit fields="
        )

    if fields is None:
        await ActionRegistry.run_actions(doc, EventTypes.UPDATE, ActionDirections.BEFORE, exclude=[])
    else:
        # keep_nulls=True so a hook that sets a field to None is detected (and then unset).
        before_hooks = get_dict(doc, to_db=True, keep_nulls=True, exclude={_REVISION_FIELD})
        await ActionRegistry.run_actions(doc, EventTypes.UPDATE, ActionDirections.BEFORE, exclude=[])
        after_hooks = get_dict(doc, to_db=True, keep_nulls=True, exclude={_REVISION_FIELD})
        fields = _with_hook_fields(fields, _changed_top_level_keys(before_hooks, after_hooks))

    new = get_dict(doc, to_db=True, keep_nulls=doc.get_settings().keep_nulls, exclude={_REVISION_FIELD})
    update = _build_update(old, new, fields, force_fields)
    if not update:
        return True

    result = await doc.get_pymongo_collection().find_one_and_update(
        {_ID_FIELD: doc.id, **expected},
        update,
        return_document=ReturnDocument.AFTER,
        session=session,
    )
    if result is None:
        return False

    merge_models(doc, parse_obj(type(doc), result))
    doc._save_state()
    return True


class GuardedDocumentMixin:
    """Block unguarded instance writes on a model; writes must go through ``guarded_set``.

    ``save()``/``save_changes()``/``replace()`` overwrite fields other writers changed since the load (and
    ``save()`` re-inserts a deleted document). Instance ``set()``/``update()`` filter only on ``_id``, so they
    are unguarded too. ``insert()``, ``delete()`` and class-level query updates stay allowed.

    List it before ``Document`` in the bases: ``class Model(GuardedDocumentMixin, Document)``.
    """

    def save(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError(f"{type(self).__name__} writes must go through guarded_set")

    def save_changes(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError(f"{type(self).__name__} writes must go through guarded_set")

    def replace(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError(f"{type(self).__name__} writes must go through guarded_set")

    def set(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError(f"{type(self).__name__} writes must go through guarded_set")

    def update(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError(f"{type(self).__name__} writes must go through guarded_set")
