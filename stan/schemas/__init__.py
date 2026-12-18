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


def validate(def_name: str, obj) -> None:
    validator(def_name).validate(obj)


def errors(def_name: str, obj) -> list[str]:
    return [e.message for e in validator(def_name).iter_errors(obj)]
