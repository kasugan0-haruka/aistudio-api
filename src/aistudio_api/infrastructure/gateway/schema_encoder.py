"""JSON Schema and function declaration encoding into AI Studio JSPB wire format."""

from __future__ import annotations

import hashlib

from .wire_spec import JspbArray, SchemaIndex

MAX_PLAYGROUND_FUNCTION_NAME_LEN = 63
MAX_SCHEMA_DEPTH = 24
MAX_SCHEMA_NODES = 4096

SCHEMA_TYPE_CODES: dict[str, int] = {
    "string": 1,
    "number": 2,
    "float": 2,
    "integer": 3,
    "int": 3,
    "boolean": 4,
    "bool": 4,
    "array": 5,
    "object": 6,
    "null": 7,
}


def encode_playground_function_name(
    name: str, reverse_map: dict[str, str] | None = None
) -> str:
    """Shorten function names > 63 chars deterministically and record reverse mapping."""
    if len(name) <= MAX_PLAYGROUND_FUNCTION_NAME_LEN:
        return name
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
    short = f"{name[:50]}_{digest}"
    if reverse_map is not None:
        reverse_map[short] = name
    return short


def _preprocess_schema(schema: dict[str, object]) -> dict[str, object]:
    """Bound both ordinary traversal and the expanded tree of local references."""
    defs: dict[str, dict[str, object]] = {}
    for key in ("$defs", "definitions"):
        raw = schema.get(key)
        if isinstance(raw, dict):
            if len(raw) > MAX_SCHEMA_NODES:
                raise ValueError(f"Schema exceeds {MAX_SCHEMA_NODES} nodes")
            defs.update({str(k): v for k, v in raw.items() if isinstance(v, dict)})

    nodes = 0

    def visit(
        node: object, depth: int, seen: frozenset[str], *, properties: bool = False
    ) -> object:
        nonlocal nodes
        nodes += 1
        if nodes > MAX_SCHEMA_NODES:
            raise ValueError(f"Schema exceeds {MAX_SCHEMA_NODES} nodes")
        if depth > MAX_SCHEMA_DEPTH:
            raise ValueError(f"Schema exceeds maximum depth {MAX_SCHEMA_DEPTH}")
        if isinstance(node, (list, tuple)):
            return [visit(item, depth + 1, seen) for item in node]
        if not isinstance(node, dict):
            return node
        if properties:
            # Every key here is a parameter name, even "$ref" or "definitions".
            return {k: visit(v, depth + 1, seen) for k, v in node.items()}
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(("#/$defs/", "#/definitions/")):
            name = ref.rsplit("/", 1)[-1]
            if name in defs and name not in seen:
                if len(defs[name]) > MAX_SCHEMA_NODES or len(node) > MAX_SCHEMA_NODES:
                    raise ValueError(f"Schema exceeds {MAX_SCHEMA_NODES} nodes")
                merged = {
                    **defs[name],
                    **{k: v for k, v in node.items() if k != "$ref"},
                }
                return visit(merged, depth + 1, seen | {name})
        return {
            k: visit(v, depth + 1, seen, properties=k == "properties")
            for k, v in node.items()
            if k not in ("$defs", "definitions", "$schema")
        }

    result = visit(schema, 0, frozenset())
    assert isinstance(result, dict)
    return result


def _resolve_schema_type_code(schema: dict[str, object]) -> tuple[int, str, bool]:
    raw_type = schema.get("type")
    is_nullable = False
    if isinstance(raw_type, list):
        non_null_types = [t for t in raw_type if str(t).lower() != "null"]
        if any(str(t).lower() == "null" for t in raw_type):
            is_nullable = True
        raw_type = non_null_types[0] if non_null_types else "string"
    schema_type = str(raw_type or "").split(".")[-1].strip().lower()

    if not schema_type or schema_type not in SCHEMA_TYPE_CODES or schema_type == "null":
        if "properties" in schema:
            schema_type = "object"
        elif "items" in schema or "prefixItems" in schema or "prefix_items" in schema:
            schema_type = "array"
        elif "const" in schema:
            cv = schema["const"]
            if isinstance(cv, str):
                schema_type = "string"
            elif isinstance(cv, bool):
                schema_type = "boolean"
            elif isinstance(cv, int):
                schema_type = "integer"
            elif isinstance(cv, float):
                schema_type = "number"
            elif isinstance(cv, dict):
                schema_type = "object"
            elif isinstance(cv, list):
                schema_type = "array"
        elif (
            "enum" in schema
            and isinstance(schema["enum"], (list, tuple))
            and schema["enum"]
        ):
            all_types = {type(x) for x in schema["enum"]}
            if all_types == {str}:
                schema_type = "string"
            elif all_types == {bool}:
                schema_type = "boolean"
            elif all_types == {int}:
                schema_type = "integer"
            elif all_types <= {int, float}:
                schema_type = "number"
        elif any(
            k in schema
            for k in ("anyOf", "any_of", "oneOf", "one_of", "allOf", "all_of")
        ):
            combiner = (
                schema.get("anyOf")
                or schema.get("any_of")
                or schema.get("oneOf")
                or schema.get("one_of")
                or schema.get("allOf")
                or schema.get("all_of")
            )
            if isinstance(combiner, list) and combiner:
                branch_types = [
                    str(b.get("type") or "").split(".")[-1].strip().lower()
                    for b in combiner
                    if isinstance(b, dict) and b.get("type")
                ]
                if "object" in branch_types:
                    schema_type = "object"
                elif branch_types:
                    schema_type = branch_types[0]
                else:
                    schema_type = "object"
            else:
                schema_type = "object"
        else:
            schema_type = "object"

    type_code = SCHEMA_TYPE_CODES.get(schema_type, 6)
    if type_code not in (1, 2, 3, 4, 5, 6):
        type_code = 6
    return type_code, schema_type, is_nullable


def _encode_schema_combiners(
    schema: dict[str, object], wire: JspbArray, include_required: bool
) -> None:
    one_of = schema.get("oneOf") or schema.get("one_of")
    if isinstance(one_of, list) and one_of:
        wire[SchemaIndex.ONE_OF] = [
            _encode_schema_to_wire(
                sub if isinstance(sub, dict) else {},
                include_required=include_required,
            )
            for sub in one_of
            if isinstance(sub, dict) or sub is True
        ]

    any_of = schema.get("anyOf") or schema.get("any_of")
    if isinstance(any_of, list) and any_of:
        wire[SchemaIndex.ANY_OF] = [
            _encode_schema_to_wire(
                sub if isinstance(sub, dict) else {},
                include_required=include_required,
            )
            for sub in any_of
            if isinstance(sub, dict) or sub is True
        ]

    all_of = schema.get("allOf") or schema.get("all_of")
    if isinstance(all_of, list) and all_of:
        wire[SchemaIndex.ALL_OF] = [
            _encode_schema_to_wire(
                sub if isinstance(sub, dict) else {},
                include_required=include_required,
            )
            for sub in all_of
            if isinstance(sub, dict) or sub is True
        ]

    not_schema = schema.get("not") or schema.get("not_")
    if isinstance(not_schema, dict):
        if str(not_schema.get("type") or "").strip().lower() == "null":
            wire[SchemaIndex.NULLABLE] = False
        else:
            wire[SchemaIndex.NOT] = _encode_schema_to_wire(
                not_schema, include_required=include_required
            )


def encode_schema_to_wire(
    schema: dict[str, object], *, include_required: bool = True
) -> list[object]:
    return _encode_schema_to_wire(
        _preprocess_schema(schema), include_required=include_required
    )


def _encode_schema_to_wire(
    schema: dict[str, object], *, include_required: bool
) -> list[object]:
    type_code, schema_type, is_nullable = _resolve_schema_type_code(schema)
    wire = JspbArray([type_code])

    fmt = schema.get("format")
    if isinstance(fmt, str) and fmt:
        wire[SchemaIndex.FORMAT] = fmt

    desc = schema.get("description")
    if isinstance(desc, str) and desc:
        wire[SchemaIndex.DESCRIPTION] = desc

    nullable = schema.get("nullable")
    if isinstance(nullable, bool):
        wire[SchemaIndex.NULLABLE] = nullable
    elif is_nullable:
        wire[SchemaIndex.NULLABLE] = True
    enum_vals = schema.get("enum")
    if not enum_vals and "const" in schema:
        enum_vals = [schema["const"]]
    if isinstance(enum_vals, (list, tuple)) and enum_vals:
        wire[SchemaIndex.ENUM] = [str(x) for x in enum_vals]
    items = schema.get("items")
    if schema_type == "array" or items is not None:
        if isinstance(items, dict):
            wire[SchemaIndex.ITEMS] = _encode_schema_to_wire(
                items,
                include_required=include_required,
            )
        elif isinstance(items, list) and items and isinstance(items[0], dict):
            wire[SchemaIndex.ITEMS] = _encode_schema_to_wire(
                items[0],
                include_required=include_required,
            )
        elif items is True:
            wire[SchemaIndex.ITEMS] = [6]

    raw_properties = schema.get("properties")
    properties_dict: dict[str, object] = (
        {k: v for k, v in raw_properties.items() if isinstance(v, dict) or v is True}
        if isinstance(raw_properties, dict)
        else {}
    )
    required = schema.get("required")
    if include_required and isinstance(required, (list, tuple, set)):
        req_list = [k for k in required if isinstance(k, str) and k in properties_dict]
        if req_list:
            wire[SchemaIndex.REQUIRED] = req_list

    if properties_dict:
        wire[SchemaIndex.PROPERTIES] = [
            [
                name,
                _encode_schema_to_wire(
                    prop if isinstance(prop, dict) else {},
                    include_required=include_required,
                ),
            ]
            for name, prop in properties_dict.items()
        ]
    min_props = schema.get("minProperties", schema.get("min_properties"))
    if isinstance(min_props, int):
        wire[SchemaIndex.MIN_PROPERTIES] = min_props

    max_props = schema.get("maxProperties", schema.get("max_properties"))
    if isinstance(max_props, int):
        wire[SchemaIndex.MAX_PROPERTIES] = max_props

    minimum = schema.get("minimum")
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
        wire[SchemaIndex.MINIMUM] = minimum

    maximum = schema.get("maximum")
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
        wire[SchemaIndex.MAXIMUM] = maximum

    min_len = schema.get("minLength", schema.get("min_length"))
    if isinstance(min_len, int):
        wire[SchemaIndex.MIN_LENGTH] = min_len

    max_len = schema.get("maxLength", schema.get("max_length"))
    if isinstance(max_len, int):
        wire[SchemaIndex.MAX_LENGTH] = max_len

    pattern = schema.get("pattern")
    if isinstance(pattern, str) and pattern:
        wire[SchemaIndex.PATTERN] = pattern

    _encode_schema_combiners(schema, wire, include_required)

    max_items = schema.get("maxItems", schema.get("max_items"))
    if isinstance(max_items, int):
        wire[SchemaIndex.MAX_ITEMS] = max_items

    min_items = schema.get("minItems", schema.get("min_items"))
    if isinstance(min_items, int):
        wire[SchemaIndex.MIN_ITEMS] = min_items

    property_ordering = schema.get("propertyOrdering") or schema.get(
        "property_ordering"
    )
    if isinstance(property_ordering, list):
        wire[SchemaIndex.PROPERTY_ORDERING] = list(property_ordering)

    return wire.compact(max_index=SchemaIndex.PROPERTY_ORDERING)


def encode_function_declaration_to_wire(
    declaration: dict[str, object],
    *,
    reverse_name_map: dict[str, str] | None = None,
) -> list[object]:
    if isinstance(declaration.get("function"), dict):
        declaration = declaration["function"]  # type: ignore[assignment]
    if not declaration.get("name"):
        raise ValueError("functionDeclarations[].name is required")
    fn_name = encode_playground_function_name(
        str(declaration["name"]), reverse_map=reverse_name_map
    )
    wire = JspbArray([fn_name])
    if declaration.get("description") is not None:
        wire[1] = declaration["description"]

    parameters = (
        declaration.get("parameters")
        or declaration.get("parametersJsonSchema")
        or declaration.get("parameters_json_schema")
        or declaration.get("input_schema")
        or declaration.get("parameters_schema")
    )
    if isinstance(parameters, dict):
        wire[2] = encode_schema_to_wire(parameters, include_required=True)
    elif isinstance(parameters, list):
        wire[2] = parameters

    return wire.compact()
