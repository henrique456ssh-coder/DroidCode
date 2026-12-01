from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..permissions import Action, Permissions
from ..process import OUTPUT_LIMIT, clip


class ToolError(RuntimeError):
    pass


def string(nullable: bool = False, **extra) -> dict:
    return {"type": ["string", "null"] if nullable else "string", **extra}


def integer(nullable: bool = False, **extra) -> dict:
    return {"type": ["integer", "null"] if nullable else "integer", **extra}


def boolean(nullable: bool = False) -> dict:
    return {"type": ["boolean", "null"] if nullable else "boolean"}


def array(items: dict, **extra) -> dict:
    return {"type": "array", "items": items, **extra}


def obj(**properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def validate(value: Any, schema: dict, label: str = "argumentos") -> None:
    expected = schema["type"]
    if isinstance(expected, list):
        if value is None and "null" in expected:
            return
        expected = next(kind for kind in expected if kind != "null")
    types = {"string": str, "integer": int, "boolean": bool, "object": dict, "array": list}
    if type(value) is not types[expected]:
        raise ToolError(f"{label} precisa ser do tipo {expected}.")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolError(f"{label}: valor fora das opções aceitas.")
    if expected == "object":
        properties = schema["properties"]
        missing = sorted(set(schema["required"]) - value.keys())
        extra = sorted(value.keys() - properties.keys())
        if missing or extra:
            raise ToolError(f"{label}: campos ausentes={missing}; extras={extra}.")
        for key, item in value.items():
            validate(item, properties[key], f"{label}.{key}")
    elif expected == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", float("inf")):
            raise ToolError(f"{label}: quantidade de itens fora do intervalo aceito.")
        for index, item in enumerate(value):
            validate(item, schema["items"], f"{label}[{index}]")
    elif expected == "integer":
        if not schema.get("minimum", -float("inf")) <= value <= schema.get("maximum", float("inf")):
            raise ToolError(f"{label}: valor fora do intervalo aceito.")
    elif expected == "string":
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", float("inf")):
            raise ToolError(f"{label}: tamanho fora do intervalo aceito.")


def parse_arguments(raw: str, schema: dict) -> dict:
    def unique(pairs: list[tuple[str, Any]]) -> dict:
        values = {}
        for key, value in pairs:
            if key in values:
                raise ToolError(f"Campo duplicado em JSON: {key}")
            values[key] = value
        return values

    if len(raw) > 8_500_000:
        raise ToolError("Argumentos da ferramenta muito grandes.")
    try:
        arguments = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError) as error:
        raise ToolError("A ferramenta requer um objeto JSON válido.") from error
    validate(arguments, schema)
    return arguments


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def encode_result(data: dict) -> str:
    encoded = compact_json(data)
    if len(encoded) <= OUTPUT_LIMIT:
        return encoded
    # Keep status fields and valid JSON even when escaping expands the payload.
    kept = {key: value for key, value in data.items()
            if value is None or type(value) in (int, bool, float)}
    strings = {key: value for key, value in data.items() if isinstance(value, str)}
    budget = (OUTPUT_LIMIT - 400) // max(1, len(strings))
    while budget > 32:
        candidate = compact_json({**kept, "truncated": True, **{
            key: clip(value, budget, tail=key in ("stdout", "stderr", "diff"))
            for key, value in strings.items()
        }})
        if len(candidate) <= OUTPUT_LIMIT:
            return candidate
        budget //= 2
    return compact_json({**kept, "truncated": True,
                         "preview": clip(encoded, (OUTPUT_LIMIT - 400) // 8)})


@dataclass
class ToolState:
    permissions: Permissions
    todos: Callable | None = None
    task: Callable | None = None
    touched: Callable | None = None
    observe: Callable[[Action], None] = field(default=lambda action: None)
    busy: Callable | None = None

    @property
    def root(self):
        return self.permissions.root


@dataclass
class Prepared:
    action: Action
    run: Callable[[], dict]


class Tool(ABC):
    name: str
    description: str
    schema: dict
    read_only = False

    def definition(self, strict: bool) -> dict:
        schema = self.schema
        if strict:
            def compatible(value: dict) -> dict:
                # OpenAI's strict subset is narrower on some model families.
                accepted = {"type", "description", "enum", "required", "additionalProperties"}
                clean = {key: item for key, item in value.items() if key in accepted}
                if "properties" in value:
                    clean["properties"] = {key: compatible(item)
                                           for key, item in value["properties"].items()}
                if "items" in value:
                    clean["items"] = compatible(value["items"])
                return clean
            schema = compatible(schema)
        function = {"name": self.name, "description": self.description, "parameters": schema}
        if strict:
            function["strict"] = True
        return {"type": "function", "function": function}

    @abstractmethod
    def prepare(self, args: dict, state: ToolState) -> Prepared:
        """Resolve scope and construct a one-time operation for authorization."""
