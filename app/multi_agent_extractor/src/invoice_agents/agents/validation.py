"""Input validation shared by the agents."""

from __future__ import annotations

import re

from ..errors import InvalidRequestError

# Box object ids are decimal strings; "0" is the root folder.
_BOX_ID = re.compile(r"^\d{1,24}$")


def require_box_id(value: object, field: str) -> str:
    text = str(value).strip() if isinstance(value, (str, int)) else ""
    if not _BOX_ID.match(text):
        raise InvalidRequestError(f"{field} must be a numeric Box id, got {value!r}")
    return text
