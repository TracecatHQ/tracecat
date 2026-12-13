from builtins import filter as filter_
from builtins import map as map_
from typing import Annotated, Any, Literal

from typing_extensions import Doc
from tracecat_registry import ActionIsInterfaceError, registry


def _compute_digests(seen: dict[tuple[Any, ...], dict[str, Any]]) -> list[str]:
    """Compute SHA256 hex digests for deduplication keys.

    Args:
        seen: Mapping of composite key tuples to their items.

    Returns:
        List of hex digests in iteration order of ``seen``.
    """
    import hashlib  # Lazy import: only needed by deduplicate actions
    import json  # Lazy import: only needed by deduplicate actions

    digests: list[str] = []
    for key in seen:
        # NOTE: Must use stdlib json (not orjson) to preserve digest stability.
        # orjson produces different whitespace (no space after comma), which
        # would change SHA256 digests and invalidate existing Redis keys.
        key_str = json.dumps(key, sort_keys=True, default=str)
        digests.append(hashlib.sha256(key_str.encode()).hexdigest())
    return digests


@registry.register(
    default_title="Reshape",
    description="Define the exact scalar, object, or list output you want from workflow data.",
    display_group="Data Transform",
    namespace="core.transform",
)
def reshape(
    value: Annotated[
        Any | list[Any] | dict[str, Any],
        Doc("The value to reshape"),
    ],
) -> Any:
    """Define the exact scalar, object, or list output you want from workflow data."""
    return value


@registry.register(
    default_title="Filter",
    description="Filter a collection using a Python lambda function.",
    display_group="Data Transform",
    namespace="core.transform",
)
def filter(
    items: Annotated[
        list[Any],
        Doc("Items to filter."),
    ],
    python_lambda: Annotated[
        str,
        Doc(
            'Filter condition as a Python lambda expression (e.g. `"lambda x: x > 2"`).'
        ),
    ],
) -> Any:
    from tracecat_registry._internal.safe_lambda import (  # Lazy import: avoid sandbox startup cost for reshape
        build_safe_lambda,
    )

    fn = build_safe_lambda(python_lambda)
    return list(filter_(fn, items))


@registry.register(
    default_title="Is in",
    description="Filters items in a list based on whether they are in a collection.",
    display_group="Data Transform",
    namespace="core.transform",
)
def is_in(
    items: Annotated[
        list[Any],
        Doc("Items to filter."),
    ],
    collection: Annotated[
        list[Any],
        Doc("Collection of hashable items to check against."),
    ],
    python_lambda: Annotated[
        str | None,
        Doc(
            "Python lambda applied to each item before checking membership (e.g. `\"lambda x: x.get('name')\"`). Similar to `key` in the Python `sorted` function."
        ),
    ] = None,
) -> list[Any]:
    col_set = set(collection)
    if python_lambda:
        from tracecat_registry._internal.safe_lambda import (  # Lazy import: only needed when lambda is supplied
            build_safe_lambda,
        )

        fn = build_safe_lambda(python_lambda)
        result = [item for item in items if fn(item) in col_set]
    else:
        result = [item for item in items if item in col_set]
    return result


@registry.register(
    default_title="Not in",
    description="Filters items in a list based on whether they are not in a collection.",
    display_group="Data Transform",
    namespace="core.transform",
)
def not_in(
    items: Annotated[
        list[Any],
        Doc("Items to filter."),
    ],
    collection: Annotated[
        list[Any],
        Doc("Collection of hashable items to check against."),
    ],
    python_lambda: Annotated[
        str | None,
        Doc(
            "Python lambda applied to each item before checking membership (e.g. `\"lambda x: x.get('name')\"`). Similar to `key` in the Python `sorted` function."
        ),
    ] = None,
) -> list[Any]:
    col_set = set(collection)
    if python_lambda:
        from tracecat_registry._internal.safe_lambda import (  # Lazy import: only needed when lambda is supplied
            build_safe_lambda,
        )

        fn = build_safe_lambda(python_lambda)
        result = [item for item in items if fn(item) not in col_set]
    else:
        result = [item for item in items if item not in col_set]
    return result


async def _deduplicate_persistent(
    seen: dict[tuple[Any, ...], dict[str, Any]], expire_seconds: int
) -> list[dict[str, Any]]:
    """Deduplicate items via the trusted internal API.

    Computes SHA256 digests for each key and delegates to the platform API
    (which owns the Redis connection) to create digest entries atomically.

    Args:
        seen: Mapping of composite key tuples to their merged items.
        expire_seconds: TTL for each dedup key.

    Returns:
        Items whose digests were newly created (not previously seen).
    """
    from tracecat_registry import (
        ctx,
    )  # Lazy import: only needed for persistent deduplication

    digests = _compute_digests(seen)
    created = await ctx.deduplicate.aio.create_digests(digests, expire_seconds)
    return [item for item, is_new in zip(seen.values(), created) if is_new]


@registry.register(
    default_title="Deduplicate",
    description="Deduplicate a JSON object or a list of JSON objects given a list of keys. Returns a list of deduplicated JSON objects.",
    display_group="Data Transform",
    namespace="core.transform",
)
async def deduplicate(
    items: Annotated[
        dict[str, Any] | list[dict[str, Any]],
        Doc("JSON object or list of JSON objects to deduplicate."),
    ],
    keys: Annotated[
        list[str],
        Doc(
            "List of JSONPath keys to deduplicate by. Supports dot notation for nested keys (e.g. `['user.id']`)."
        ),
    ],
    expire_seconds: Annotated[
        int,
        Doc("Time to live for the deduplicated items in seconds. Defaults to 1 hour."),
    ] = 3600,
    persist: Annotated[
        bool,
        Doc(
            "Whether to persist deduplicated items across calls. If True, deduplicates across calls. If False, deduplicates within the current call only."
        ),
    ] = True,
) -> list[dict[str, Any]]:
    if not items:
        return []

    import json  # Lazy import: only needed by deduplicate
    from tracecat_registry._internal.jsonpath import (  # Lazy import: avoid jsonpath_ng cost on reshape
        eval_jsonpath,
    )

    # Normalize input to list
    items_list = [items] if isinstance(items, dict) else items

    def get_nested_values(item: dict[str, Any], keys: list[str]) -> tuple[Any, ...]:
        values = []
        for key in keys:
            # Convert dot notation to jsonpath format
            jsonpath_expr = "$." + key
            value = eval_jsonpath(jsonpath_expr, item, strict=True)
            # Convert unhashable types to JSON strings for use as dict keys
            if isinstance(value, (list, dict)):
                value = json.dumps(value, sort_keys=True, default=str)
            values.append(value)
        return tuple(values)

    seen = {}
    results = []

    for item in items_list:
        key = get_nested_values(item, keys)

        # Always update or add to seen dict for within-call deduplication
        if key in seen:
            # Update existing item with same key
            seen[key].update(item)
        else:
            # First time seeing this key in this call
            seen[key] = item.copy()

    if persist:
        results = await _deduplicate_persistent(seen, expire_seconds)
    else:
        results = list(seen.values())

    return results


@registry.register(
    default_title="Is duplicate",
    description="Check if a JSON object was recently seen.",
    display_group="Data Transform",
    namespace="core.transform",
)
async def is_duplicate(
    item: Annotated[
        dict[str, Any],
        Doc("JSON object to check."),
    ],
    keys: Annotated[
        list[str],
        Doc("List of JSONPath keys to check."),
    ],
    expire_seconds: Annotated[
        int,
        Doc("Time to live for the deduplicated items in seconds. Defaults to 1 hour."),
    ] = 3600,
) -> bool:
    result = await deduplicate(item, keys, expire_seconds=expire_seconds, persist=True)
    return len(result) == 0


@registry.register(
    default_title="Apply",
    description="Apply a Python lambda function to a value.",
    display_group="Data Transform",
    namespace="core.transform",
)
def apply(
    value: Annotated[
        Any,
        Doc("Value to apply the lambda function to."),
    ],
    python_lambda: Annotated[
        str,
        Doc("Python lambda function as a string (e.g. `\"lambda x: x.get('name')\"`)."),
    ],
) -> Any:
    from tracecat_registry._internal.safe_lambda import (  # Lazy import: avoid sandbox startup cost for reshape
        build_safe_lambda,
    )

    fn = build_safe_lambda(python_lambda)
    return fn(value)


@registry.register(
    default_title="Map",
    description="Map a Python lambda function to each item in a list.",
    display_group="Data Transform",
    namespace="core.transform",
)
def map(
    items: Annotated[
        list[Any],
        Doc("Items to map the lambda function to."),
    ],
    python_lambda: Annotated[
        str,
        Doc("Python lambda function as a string (e.g. `\"lambda x: x.get('name')\"`)."),
    ],
) -> list[Any]:
    from tracecat_registry._internal.safe_lambda import (  # Lazy import: avoid sandbox startup cost for reshape
        build_safe_lambda,
    )

    fn = build_safe_lambda(python_lambda)
    return list(map_(fn, items))


@registry.register(
    default_title="Drop nulls",
    description="Remove null values from a list.",
    display_group="Data Transform",
    namespace="core.transform",
)
def drop_nulls(
    items: Annotated[list[Any], Doc("List of items to filter.")],
) -> list[Any]:
    return [item for item in items if item is not None]


@registry.register(
    default_title="Scatter",
    description=(
        "Transform a collection of items into parallel execution streams, "
        "where each item is processed independently."
    ),
    display_group="Data Transform",
    namespace="core.transform",
)
def scatter(
    collection: Annotated[
        str | list[Any],
        Doc(
            "The collection to scatter. Each item in the collection will be"
            " processed independently in its own execution stream. This should"
            " be a JSONPath expression to a collection or a list of items."
        ),
    ],
    interval: Annotated[
        float | None,
        Doc("The interval in seconds between each scatter task."),
    ] = None,
) -> Any:
    raise ActionIsInterfaceError()


@registry.register(
    default_title="Gather",
    description="Collect the results of a list of execution streams into a single list.",
    display_group="Data Transform",
    namespace="core.transform",
)
def gather(
    items: Annotated[
        str,
        Doc(
            "The JSONPath expression referencing the item to gather in the current execution stream."
        ),
    ],
    drop_nulls: Annotated[
        bool,
        Doc(
            "Whether to drop null values from the final result. If True, any null values encountered during the gather operation will be omitted from the output list."
        ),
    ] = False,
    error_strategy: Annotated[
        Literal["partition", "include", "drop", "raise"],
        Doc(
            "Controls how errors are handled when gathering. "
            '"partition" puts successful results in `.result` and errors in `.error`. '
            '"include" puts errors in `.result` as JSON objects. '
            '"drop" removes errors from `.result`. '
            '"raise" fails the gather if any branch errors.'
        ),
    ] = "partition",
) -> list[Any]:
    raise ActionIsInterfaceError()


def flatten_dict(x: dict[str, Any] | list[Any], max_depth: int = 100) -> dict[str, Any]:
    """Return object with single level of keys (as jsonpath) and values."""
    from tracecat_registry._internal.flatten import (  # Lazy import: only needed by flatten actions
        flatten_dict as _flatten_dict,
    )

    return _flatten_dict(x, max_depth=max_depth)


@registry.register(
    default_title="Flatten JSON",
    description="Flatten a JSON object into a single level of fields.",
    display_group="Data Transform",
    namespace="core.transform",
)
def flatten_json(
    json: Annotated[str | dict[str, Any], Doc("JSON object to flatten.")],
) -> dict[str, Any]:
    if isinstance(json, str):
        import meteorjson as orjson  # Lazy import: only needed when parsing raw JSON strings

        json = orjson.loads(json)
    if not isinstance(json, dict):
        raise ValueError("json must be a JSON object or a string")
    return flatten_dict(json)


@registry.register(
    default_title="Eval JSONPaths",
    description="Eval multiple JSONPath expressions on an object.",
    display_group="Data Transform",
    namespace="core.transform",
)
def eval_jsonpaths(
    json: Annotated[
        str | dict[str, Any], Doc("JSON object to eval JSONPath expressions on.")
    ],
    jsonpaths: Annotated[list[str], Doc("JSONPath expressions to eval.")],
) -> dict[str, Any]:
    from tracecat_registry._internal.jsonpath import (  # Lazy import: avoid jsonpath_ng cost on reshape
        eval_jsonpath,
    )

    if isinstance(json, str):
        import meteorjson as orjson  # Lazy import: only needed when parsing raw JSON strings

        json = orjson.loads(json)
    if not isinstance(json, dict):
        raise ValueError("json must be a JSON object or a string")
    return {jsonpath: eval_jsonpath(jsonpath, json) for jsonpath in jsonpaths}
