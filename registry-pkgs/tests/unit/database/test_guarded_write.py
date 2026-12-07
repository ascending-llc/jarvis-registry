import inspect

import pytest
from beanie import Document, Update
from beanie.odm.actions import ActionDirections, ActionRegistry, EventTypes
from beanie.odm.utils.dump import get_dict
from beanie.odm.utils.parsing import merge_models, parse_obj
from pydantic import BaseModel

from registry_pkgs.database.guarded_write import GuardedDocumentMixin, _build_update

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


def test_explicit_fields_set_listed_paths_and_unset_none():
    new = {"name": "a", "config": {"enabled": True, "url": "u"}, "other": 1}
    assert _build_update(None, new, ["config.enabled", "description", "config.missing"]) == {
        "$set": {"config.enabled": True},
        "$unset": {"description": "", "config.missing": ""},
    }


# --------------------------------------------------------------------------------------
# GuardedDocumentMixin
# --------------------------------------------------------------------------------------


class _GuardedModel(GuardedDocumentMixin, Document):
    name: str = "x"


@pytest.mark.parametrize("method", ["save", "save_changes", "replace", "set", "update"])
def test_mixin_blocks_unguarded_instance_writes(method):
    instance = _GuardedModel.model_construct(name="x")
    with pytest.raises(TypeError, match="_GuardedModel writes must go through guarded_set"):
        getattr(instance, method)()


def test_mixin_leaves_insert_and_delete_to_beanie():
    for method in ("insert", "delete"):
        assert method not in GuardedDocumentMixin.__dict__
        assert getattr(_GuardedModel, method) is getattr(Document, method)
