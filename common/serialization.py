"""Construct mappings without silently accepting duplicate configuration keys."""


def unique_mapping(pairs):
    """Construct a string-keyed mapping; reject nonstring and duplicate keys."""
    result = {}
    for key, value in pairs:
        if not isinstance(key, str):
            raise ValueError("mapping keys must be strings")
        if key in result:
            raise ValueError(f"duplicate key: {key}")
        result[key] = value
    return result
