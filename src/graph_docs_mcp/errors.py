"""Error type and the JSON error shape returned by tools."""

import json


class DocsError(Exception):
    """A tool-level error. `message` must not contain paths or values."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message


def error_json(kind: str, message: str) -> str:
    return json.dumps({"error": kind, "message": message}, ensure_ascii=False)
