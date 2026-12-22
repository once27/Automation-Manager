"""The base of every request body: refuse what PostgreSQL cannot store."""

import math
import re
from typing import Any, cast

from pydantic import BaseModel, field_validator

# JSON can write both as escapes, and Python's decoder accepts them.
_UNSTORABLE_TEXT = re.compile("[\x00\ud800-\udfff]")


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


class RequestBody(BaseModel):
    """Validate a client's JSON; a nested model must have this base too."""

    @field_validator("*")
    @classmethod
    def refuse_unstorable(cls, value: Any) -> Any:
        # The message must not carry the submitted value.
        if not is_storable(value):
            raise ValueError("contains a character or number that cannot be stored")
        return value
