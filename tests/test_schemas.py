"""`schemas.fits` prüft aus Zeitgründen nicht jedes Mal das Schema selbst. Dass alle eigenen Schemas gültig sind, steht deshalb hier."""

import importlib
import pkgutil

import jsonschema
import pytest

import stan
from stan import schemas
from stan.agent.tools import TOOLS, TurnContext, tools_for

from conftest import ingest
from test_agent import owner_conv

CHECK = jsonschema.Draft202012Validator.check_schema


def constants():
    for m in pkgutil.walk_packages(stan.__path__, "stan."):
        if m.name.endswith("__main__"):
            continue
        mod = importlib.import_module(m.name)
        for name, value in vars(mod).items():
            if name.endswith("_SCHEMA") and isinstance(value, dict) and "type" in value:
                yield f"{m.name}.{name}", value


def test_every_fixed_schema_is_valid():
    found = dict(constants())
    assert len(found) >= 9
    for schema in found.values():
        CHECK(schema)
    for name in schemas.bundle()["$defs"]:
        CHECK(schemas.validator(name).schema)
    CHECK(schemas.bundle())


def test_every_tool_schema_is_valid(app):
    ingest(app, "a.txt", b"Der Vertrag endet am 3. Mai.")
    c = TurnContext(app, owner_conv(app), "owner", "runtime")
    for t in TOOLS.values():
        CHECK(t.schema(c))
    assert all(TOOLS[t.name] is t for t in tools_for(app, "owner"))


STEP = {"oneOf": [
    {"type": "object", "additionalProperties": False, "required": ["action", "text"], "properties": {"action": {"const": "answer"}, "text": {"type": "string"}}},
    {"type": "object", "additionalProperties": False, "required": ["action", "args"], "properties": {"action": {"const": "search"}, "args": {
        "type": "object", "additionalProperties": False, "required": ["query"], "properties": {"query": {"type": "string", "minLength": 2}}}}}]}


@pytest.mark.parametrize("value", [
    {"action": "answer", "text": "ok"}, {"action": "search", "args": {"query": "ab"}}, {"action": "search", "args": {"query": "a"}}, {"action": "search", "args": {}},
    {"action": "search", "args": {"query": "ab"}, "x": 1}, {"action": "nix"}, {"action": 3}, {}, [], "text", {"action": "answer", "args": {"query": "ab"}}])
def test_the_fast_check_decides_exactly_like_the_full_one(value):
    try:
        jsonschema.validate(value, STEP)
        ok = True
    except jsonschema.ValidationError:
        ok = False
    if ok:
        schemas.fits(value, STEP)
    else:
        with pytest.raises(jsonschema.ValidationError):
            schemas.fits(value, STEP)


def test_every_operation_has_a_valid_schema(app):
    """Früher bei jedem Programmstart geprüft (0,3 Sekunden), einmal hier reicht: Die Schemata stehen fest im Programm."""
    assert len(app.executor.ops) > 60
    for op in app.executor.ops.values():
        jsonschema.Draft202012Validator.check_schema(op.args_schema)


def test_every_kind_of_task_has_a_handler():
    from stan.ops.ledger import KINDS, ROUNDS, WITHOUT_MODEL
    from stan.services.tasks import HANDLERS
    from stan.services.worker import ORDERED
    assert set(HANDLERS) == set(KINDS) and (ROUNDS | set(WITHOUT_MODEL) | set(ORDERED)) <= set(KINDS)
