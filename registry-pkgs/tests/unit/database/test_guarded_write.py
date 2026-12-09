import importlib
import inspect
import pkgutil
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from beanie import Document, Insert, PydanticObjectId, Replace, Save, Update, before_event
from beanie.odm.actions import ActionDirections, ActionRegistry, EventTypes
from beanie.odm.settings.document import DocumentSettings
from beanie.odm.utils.dump import get_dict
from beanie.odm.utils.parsing import merge_models, parse_obj
from pydantic import BaseModel

import registry_pkgs.models
from registry_pkgs.database.guarded_write import (
    GuardedDocumentMixin,
    _build_update,
    _changed_top_level_keys,
    _with_hook_fields,
    guarded_set,
)
from registry_pkgs.models import A2AAgent, ExtendedMCPServer

# --------------------------------------------------------------------------------------
# Pins on the Beanie internals guarded_set relies on. A Beanie upgrade that moves or
# reshapes one of these fails here before it breaks guarded writes at runtime.
# --------------------------------------------------------------------------------------


def _params(func) -> list[str]:
    return list(inspect.signature(func).parameters)


def test_pin_action_registry_run_actions():
    assert inspect.iscoroutinefunction(ActionRegistry.run_actions)
    assert _params(ActionRegistry.run_actions) == ["instance", "event_type", "action_direction", "exclude"]


def test_pin_event_and_direction_enums():
    assert EventTypes.UPDATE is Update  # @before_event(Update) hooks register under EventTypes.UPDATE
    assert ActionDirections.BEFORE.value == "BEFORE"


def test_pin_get_dict():
    assert _params(get_dict)[:4] == ["document", "to_db", "exclude", "keep_nulls"]


def test_pin_document_state_methods():
    assert _params(Document.get_saved_state) == ["self"]
    assert _params(Document._save_state) == ["self"]


class _Config(BaseModel):
    title: str = "x"
    enabled: bool = False


class _StatefulModel(Document):
    config: _Config = _Config()


@pytest.mark.asyncio
async def test_pin_saved_state_is_live_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_saved_state() returns the dict guarded_set diffs against, not a copy.

    Federation sync (FederationSyncService._copy_a2a_update_fields) pops a defaulted key from it so the
    diff writes the discovered value for a field absent from BSON. A copy would silently drop that write.
    """
    monkeypatch.setattr(
        _StatefulModel, "_document_settings", DocumentSettings(use_state_management=True, keep_nulls=False)
    )
    collection = Mock()
    collection.find_one_and_update = AsyncMock(return_value=None)
    monkeypatch.setattr(_StatefulModel, "get_pymongo_collection", classmethod(lambda _cls: collection))
    # As loaded from BSON without config.enabled: the baseline still holds the model default.
    doc = _StatefulModel.model_construct(id=PydanticObjectId(), config=_Config.model_construct(title="x"))
    doc._save_state()
    assert doc.get_saved_state()["config"] == {"title": "x", "enabled": False}

    assert await guarded_set(doc, expected={}) is True  # baseline equals current: nothing to write
    collection.find_one_and_update.assert_not_awaited()

    doc.get_saved_state()["config"].pop("enabled")
    assert await guarded_set(doc, expected={}) is False
    assert collection.find_one_and_update.await_args.args[1] == {"$set": {"config.enabled": False}}


def test_pin_parse_obj_and_merge_models():
    assert _params(parse_obj)[:2] == ["model", "data"]
    assert _params(merge_models) == ["left", "right"]


def test_merge_models_copies_right_into_left():
    class _Inner(BaseModel):
        a: int = 0
        b: int = 0

    class _Outer(BaseModel):
        inner: _Inner = _Inner()
        tags: list[str] = []
        note: str | None = None

    left = _Outer(inner=_Inner(a=1, b=1), tags=["x"], note="keep?")
    merge_models(left, _Outer(inner=_Inner(a=2, b=3), tags=["y"], note=None))
    assert left.inner.a == 2 and left.inner.b == 3
    assert left.tags == ["y"]
    assert left.note is None


# --------------------------------------------------------------------------------------
# Update construction
# --------------------------------------------------------------------------------------


def test_diff_sets_changed_top_level_and_nested_dotted_paths():
    old = {"_id": 1, "name": "a", "config": {"enabled": False, "url": "u"}, "tags": ["x"]}
    new = {"_id": 1, "name": "a", "config": {"enabled": True, "url": "u"}, "tags": ["x", "y"]}
    assert _build_update(old, new, None) == {"$set": {"config.enabled": True, "tags": ["x", "y"]}}


def test_diff_unsets_nested_key_removed_in_memory_by_dotted_path():
    old = {"config": {"headers": {"a": "1"}, "url": "u"}}
    new = {"config": {"url": "u"}}
    assert _build_update(old, new, None) == {"$unset": {"config.headers": ""}}


def test_diff_unsets_only_top_level_keys_present_in_saved_state():
    old = {"name": "a", "description": "d"}
    new = {"name": "a"}
    assert _build_update(old, new, None) == {"$unset": {"description": ""}}


def test_diff_sets_new_keys_and_replaces_type_changes_whole():
    old = {"config": {"a": 1}, "meta": "s"}
    new = {"config": "flat", "meta": {"k": 1}, "added": 5}
    assert _build_update(old, new, None) == {"$set": {"config": "flat", "meta": {"k": 1}, "added": 5}}


def test_diff_replaces_dict_whole_when_a_key_is_not_path_safe():
    old = {"env": {"a.b": "1"}}
    new = {"env": {"a.b": "2"}}
    assert _build_update(old, new, None) == {"$set": {"env": {"a.b": "2"}}}


def test_diff_never_touches_id_or_revision():
    old = {"_id": 1, "revision_id": "r1"}
    new = {"_id": 2}
    assert _build_update(old, new, None) == {}


def test_empty_diff_builds_empty_update():
    assert _build_update({"a": {"b": 1}}, {"a": {"b": 1}}, None) == {}


def test_forced_fields_are_written_whole_and_other_changes_remain_dotted() -> None:
    old = {"attempts": 0, "config": {"enabled": False, "unused": 1}, "status": {"failed": True, "code": 5}}
    new = {"attempts": 0, "config": {"enabled": True}, "status": {"failed": False}}
    assert _build_update(old, new, None, force_fields={"attempts", "config"}) == {
        "$set": {"attempts": 0, "config": {"enabled": True}, "status.failed": False},
        "$unset": {"status.code": ""},
    }
    assert old["config"] == {"enabled": False, "unused": 1}


def test_forced_fields_distinguish_serialized_null_from_absent() -> None:
    assert _build_update({"nullable": None}, {"nullable": None}, None, force_fields=["nullable", "absent"]) == {
        "$set": {"nullable": None},
        "$unset": {"absent": ""},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["config.enabled", "$set", "", "bad\x00key", "_id", "revision_id"])
async def test_guarded_set_rejects_invalid_forced_top_level_fields(field: str) -> None:
    doc = Mock(spec=Document, id=1)
    with pytest.raises(ValueError, match="Invalid top-level field"):
        await guarded_set(doc, expected={}, force_fields=[field])
    doc.get_pymongo_collection.assert_not_called()


@pytest.mark.asyncio
async def test_guarded_set_rejects_string_and_mixed_field_modes() -> None:
    doc = Mock(spec=Document, id=1)
    with pytest.raises(ValueError, match="collection of top-level field names"):
        await guarded_set(doc, expected={}, force_fields="attempts")
    with pytest.raises(ValueError, match="only be used with the default diff"):
        await guarded_set(doc, expected={}, fields=["name"], force_fields=["attempts"])
    doc.get_pymongo_collection.assert_not_called()


def test_explicit_fields_set_listed_paths_and_unset_none():
    new = {"name": "a", "config": {"enabled": True, "url": "u"}, "other": 1}
    assert _build_update(None, new, ["config.enabled", "description", "config.missing"]) == {
        "$set": {"config.enabled": True},
        "$unset": {"description": "", "config.missing": ""},
    }


def test_changed_top_level_keys_ignores_id_and_unchanged_keys():
    before = {"_id": 1, "name": "a", "updatedAt": 1, "hash": None, "gone": 1}
    after = {"_id": 2, "name": "a", "updatedAt": 2, "hash": "h"}
    assert _changed_top_level_keys(before, after) == {"updatedAt", "hash", "gone"}


def test_with_hook_fields_adds_hook_changed_keys():
    assert _with_hook_fields(["tags", "config.enabled"], {"updatedAt"}) == ["tags", "config.enabled", "updatedAt"]


def test_with_hook_fields_does_not_duplicate_a_listed_key():
    assert _with_hook_fields(["updatedAt", "tags"], {"updatedAt"}) == ["tags", "updatedAt"]


def test_with_hook_fields_replaces_nested_paths_under_a_hook_changed_key():
    assert _with_hook_fields(["config.enabled", "tags"], {"config"}) == ["tags", "config"]


# --------------------------------------------------------------------------------------
# GuardedDocumentMixin
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("model", [ExtendedMCPServer, A2AAgent])
@pytest.mark.parametrize("method", ["save", "save_changes", "replace", "set", "update"])
def test_mixin_blocks_unguarded_instance_writes(model: type[Document], method: str) -> None:
    instance = model.model_construct()
    with pytest.raises(TypeError, match=f"{model.__name__} writes must go through guarded_set"):
        getattr(instance, method)()


@pytest.mark.parametrize("model", [ExtendedMCPServer, A2AAgent])
def test_mixin_leaves_insert_and_delete_to_beanie(model: type[Document]) -> None:
    for method in ("insert", "delete"):
        assert method not in GuardedDocumentMixin.__dict__
        assert getattr(model, method) is getattr(Document, method)


# --------------------------------------------------------------------------------------
# guarded_set runs only Update hooks. A guarded model whose updatedAt hook is registered
# only for Insert/Replace/Save would never advance updatedAt, so its guard would never miss.
# --------------------------------------------------------------------------------------


def _has_update_timestamp_hook(model: type) -> bool:
    for attr in dir(model):
        if attr.startswith("_"):  # Beanie's init_actions skips underscore-prefixed hooks
            continue
        func = getattr(model, attr, None)
        if (
            inspect.isfunction(func)
            and getattr(func, "has_action", False)
            and func.action_direction == ActionDirections.BEFORE
            and EventTypes.UPDATE in func.event_types
            and "self.updatedAt" in inspect.getsource(func)
        ):
            return True
    return False


def _guarded_models_with_updated_at() -> list[type]:
    for module in pkgutil.walk_packages(registry_pkgs.models.__path__, f"{registry_pkgs.models.__name__}."):
        importlib.import_module(module.name)

    found: list[type] = []
    pending = list(GuardedDocumentMixin.__subclasses__())
    while pending:
        cls = pending.pop()
        pending.extend(cls.__subclasses__())
        if (
            cls.__module__.startswith(f"{registry_pkgs.models.__name__}.")
            and issubclass(cls, Document)
            and "updatedAt" in cls.model_fields
        ):
            found.append(cls)
    return found


def test_guarded_models_stamp_updated_at_on_update():
    # Not parametrized: until a model adopts the mixin the list is empty, which would be a permanent skip.
    missing = [m.__name__ for m in _guarded_models_with_updated_at() if not _has_update_timestamp_hook(m)]
    assert not missing, (
        f"{missing} use GuardedDocumentMixin but no before-Update hook stamps updatedAt; "
        "register the timestamp hook for Update so guarded_set advances updatedAt"
    )


def test_update_timestamp_hook_detection():
    class _StampedOnUpdate(Document):
        updatedAt: datetime | None = None

        @before_event(Insert, Replace, Save, Update)
        def update_timestamps(self) -> None:
            self.updatedAt = datetime.now(UTC)

    class _StampedOnSaveOnly(Document):
        updatedAt: datetime | None = None

        @before_event(Insert, Replace, Save)
        def update_timestamps(self) -> None:
            self.updatedAt = datetime.now(UTC)

    assert _has_update_timestamp_hook(_StampedOnUpdate) is True
    assert _has_update_timestamp_hook(_StampedOnSaveOnly) is False
