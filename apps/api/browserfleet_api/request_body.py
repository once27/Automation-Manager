"""The base of every request body: refuse what could not be stored or read back."""

import math
import re
from typing import Any, cast

from pydantic import BaseModel, field_validator
from pydantic_core import PydanticCustomError

# JSON can write both as escapes, and Python's decoder accepts them.
_UNSTORABLE_TEXT = re.compile("[\x00\ud800-\udfff]")
# Pydantic writes at most 99 levels of untyped JSON, and fails after the row is
# stored. A dispatch holds the job input one level down, which leaves it 98. The
# rest is room for a wrapper added later.
MAX_NESTING = 90


def is_storable(value: Any) -> bool:
    """Whether text and JSON columns can hold the value, at any depth.

    They cannot hold U+0000, a lone surrogate, NaN or infinity. The walk keeps its
    own stack, so that deep nesting cannot exhaust Python's.
    """
    pending: list[Any] = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if _UNSTORABLE_TEXT.search(item):
                return False
        elif isinstance(item, float):
            if not math.isfinite(item):
                return False
        elif isinstance(item, dict):
            pending.extend(cast(dict[Any, Any], item))
            pending.extend(cast(dict[Any, Any], item).values())
        elif isinstance(item, list):
            pending.extend(cast(list[Any], item))
    return True


def nests_deeper_than(value: Any, levels: int) -> bool:
    """Whether objects and lists lie more than ``levels`` deep, the value included.

    Goes down one level at a time and stops at the limit, so depth costs nothing.
    """
    level: list[Any] = [value] if isinstance(value, dict | list) else []
    for _ in range(levels):
        below: list[Any] = []
        for item in level:
            children: Any = (
                cast(dict[Any, Any], item).values() if isinstance(item, dict) else item
            )
            for child in children:
                if isinstance(child, (dict, list)):
                    below.append(child)
        if not below:
            return False
        level = below
    return bool(level)


class RequestBody(BaseModel):
    """Validate a client's JSON; a nested model must have this base too."""

    @field_validator("*")
    @classmethod
    def refuse_unusable(cls, value: Any) -> Any:
        # The message must not carry the submitted value.
        if not is_storable(value):
            raise ValueError("contains a character or number that cannot be stored")
        if nests_deeper_than(value, MAX_NESTING):
            raise PydanticCustomError(
                "nesting_too_deep", "objects and lists are nested too deeply"
            )
        return value
