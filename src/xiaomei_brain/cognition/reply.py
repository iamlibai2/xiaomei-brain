"""Hide private suffixes, including legacy cognition blocks. Never apply them."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator

from ..llm.client import ReasoningChunk


_MARKERS = ("<COGNITION>", "<MEMORY>")
_START = re.compile("|".join(map(re.escape, _MARKERS)))


def public_reply(text: str) -> str:
    """Private suffixes may arrive in either order, including incomplete ones."""
    match = _START.search(text)
    return text[:match.start()] if match else text


def visible_reply(chunks: Iterable[str]) -> Iterator[str]:
    """Keep streaming ordinary text while withholding even a split opening tag."""
    pending = ""
    hidden = False
    for chunk in chunks:
        if hidden:
            # The client only finalizes its raw response after the stream is drained.
            continue
        if isinstance(chunk, ReasoningChunk):
            # A tag mentioned in the display stream is not a tag in the answer.
            yield chunk
            continue
        text = pending + chunk
        visible = public_reply(text)
        hidden = len(visible) != len(text)
        pending = ""
        if not hidden:
            tail = visible.rfind("<")
            if tail >= 0 and any(tag.startswith(visible[tail:]) for tag in _MARKERS):
                pending, visible = visible[tail:], visible[:tail]
        if visible:
            yield visible
    if pending:
        yield pending
