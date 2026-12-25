"""Lokale Validierung gegen das eingebettete Vertragsbündel (Blueprint §27)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

import jsonschema
from referencing import Registry, Resource

BUNDLE_PATH = Path(__file__).with_name("contracts.json")


@lru_cache(maxsize=1)
def bundle() -> dict:
    return json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))


@lru_cache(maxsize=32)
def validator(def_name: str) -> jsonschema.Draft202012Validator:
    b = bundle()
    if def_name not in b["$defs"]:
        raise KeyError(def_name)
    registry = Registry().with_resource(b["$id"], Resource.from_contents(b))
    wrapper = {"$schema": b["$schema"], "$ref": f"{b['$id']}#/$defs/{def_name}"}
    return jsonschema.Draft202012Validator(wrapper, registry=registry,
                                           format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER)


def fits(instance, schema: dict) -> None:
    """Wie jsonschema.validate, ohne jedes Mal auch das Schema selbst zu prüfen (das dauerte beim Schritt-Schema länger als alles andere zusammen;
    die eigenen Schemas prüft tests/test_schemas.py). Steht in oneOf je Werkzeug eine Fassung, zählt nur die des genannten Werkzeugs."""
    if isinstance(instance, dict) and isinstance(instance.get("action"), str):
        mine = [v for v in schema.get("oneOf") or () if ((v.get("properties") or {}).get("action") or {}).get("const") == instance["action"]]
        if mine:
            schema = {"oneOf": mine}
    if error := jsonschema.exceptions.best_match(jsonschema.Draft202012Validator(schema).iter_errors(instance)):
        raise error


def validate(def_name: str, obj) -> None:
    validator(def_name).validate(obj)


def errors(def_name: str, obj) -> list[str]:
    return [e.message for e in validator(def_name).iter_errors(obj)]
