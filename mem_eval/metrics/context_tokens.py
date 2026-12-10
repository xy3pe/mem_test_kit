"""Exact token measurements for returned and rendered answer context."""

from __future__ import annotations

from collections.abc import Sequence

ENCODING_NAME = "cl100k_base"


def _encode(text: str) -> int:
    try:
        import tiktoken
    except ImportError as error:
        raise RuntimeError("tiktoken==0.12.0 is required for context token metrics") from error
    return len(tiktoken.get_encoding(ENCODING_NAME).encode(text, disallowed_special=()))


def count_context_tokens(
    returned_contents: Sequence[str],
    rendered_context_fragments: Sequence[str],
) -> dict[str, int]:
    """Return exact token counts for returned contents and rendered prompt fragments."""
    returned_text = "\n\n".join(returned_contents)
    return {
        "returned_text_tokens": _encode(returned_text),
        "answer_context_tokens": sum(_encode(fragment) for fragment in rendered_context_fragments),
        "item_count": len(returned_contents),
    }


__all__ = ["ENCODING_NAME", "count_context_tokens"]
