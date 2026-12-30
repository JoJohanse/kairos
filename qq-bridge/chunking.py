"""Split outbound text into QQ-sized chunks without losing characters."""
from __future__ import annotations

import re
from typing import List

MAX_MESSAGE_LENGTH = 4000
_AT_RE = re.compile(r"^@\S+\s*")


def split_message(text: str, max_length: int = MAX_MESSAGE_LENGTH) -> List[str]:
    """Split *text* into chunks of at most *max_length* characters.

    Prefer breaking on a newline in the second half of the window so lines
    stay readable; hard-split when a single line exceeds the limit. Joining
    the returned chunks always reproduces the original text.
    """
    if max_length <= 0:
        raise ValueError("max_length must be positive")
    if not text:
        return []
    chunks: List[str] = []
    rest = text
    while len(rest) > max_length:
        window = rest[:max_length]
        nl = window.rfind("\n")
        cut = nl + 1 if nl >= max_length // 2 else max_length
        chunks.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        chunks.append(rest)
    return chunks


def strip_at_mention(content: str) -> str:
    """Remove the leading @bot mention that QQ includes in GROUP_AT_MESSAGE_CREATE."""
    return _AT_RE.sub("", content.strip()).strip()
