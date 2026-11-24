"""Deterministic long-query chunking for competition Search."""

from __future__ import annotations

import re
from dataclasses import dataclass

QUERY_CHUNK_TARGET_CHARS = 3072
QUERY_CHUNK_MAX_CHARS = 4096
QUERY_CHUNK_MAX_CHUNKS = 32
QUERY_CHUNK_HARD_SPLIT_OVERLAP_CHARS = 128

_PARAGRAPH_RE = re.compile(r"\n\s*\n+")
_SENTENCE_RE = re.compile(r"([。！？；.!?;\n]+)")
_CLAUSE_RE = re.compile(r"([,，、:：])")
_HORIZONTAL_WHITESPACE_RE = re.compile(r"[ \t\f\v]+")


@dataclass(frozen=True)
class ChunkPlan:
    """The chunks that will be sent downstream and their truncation metadata."""

    chunks: tuple[str, ...]
    original_chunk_count: int
    source_chars: int

    @property
    def truncated(self) -> bool:
        return self.original_chunk_count > len(self.chunks)

    @property
    def dropped_chunks(self) -> int:
        return max(0, self.original_chunk_count - len(self.chunks))


def chunk_query(text: str) -> ChunkPlan:
    """Split text by semantic boundaries and keep at most the first 32 chunks."""

    normalized = _normalize_text(text)
    chunks = _build_chunks(normalized)
    kept = tuple(chunks[:QUERY_CHUNK_MAX_CHUNKS])
    return ChunkPlan(
        chunks=kept,
        original_chunk_count=len(chunks),
        source_chars=len(normalized),
    )


def _normalize_text(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = _HORIZONTAL_WHITESPACE_RE.sub(" ", normalized)
    lines = [line.strip() for line in normalized.split("\n")]
    return "\n".join(line for line in lines).strip()


def _build_chunks(text: str) -> list[str]:
    if not text:
        return []

    segments: list[tuple[str, str]] = []
    paragraphs = [part.strip() for part in _PARAGRAPH_RE.split(text) if part.strip()]
    for paragraph in paragraphs or [text]:
        for sentence in _split_with_delimiters(paragraph, _SENTENCE_RE):
            if len(sentence) <= QUERY_CHUNK_MAX_CHARS:
                segments.append((sentence, "\n"))
                continue
            for clause in _split_with_delimiters(sentence, _CLAUSE_RE):
                segments.append((clause, " "))

    chunks: list[str] = []
    current = ""
    current_boundary = "\n"
    for segment, boundary in segments:
        if not segment:
            continue
        if len(segment) > QUERY_CHUNK_MAX_CHARS:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_hard_split(segment))
            continue

        joiner = current_boundary if current else ""
        candidate = f"{current}{joiner}{segment}" if current else segment
        if current and len(candidate) > QUERY_CHUNK_TARGET_CHARS:
            chunks.append(current)
            current = segment
        else:
            current = candidate
        current_boundary = boundary

    if current:
        chunks.append(current)
    return [chunk.strip() for chunk in chunks if chunk.strip()]


def _split_with_delimiters(text: str, pattern: re.Pattern[str]) -> list[str]:
    parts = pattern.split(text)
    merged: list[str] = []
    for index in range(0, len(parts), 2):
        body = parts[index].strip()
        delimiter = parts[index + 1].strip() if index + 1 < len(parts) else ""
        piece = f"{body}{delimiter}".strip()
        if piece:
            merged.append(piece)
    return merged


def _hard_split(text: str) -> list[str]:
    overlap = min(QUERY_CHUNK_HARD_SPLIT_OVERLAP_CHARS, QUERY_CHUNK_MAX_CHARS - 1)
    step = QUERY_CHUNK_MAX_CHARS - overlap
    return [
        text[start : start + QUERY_CHUNK_MAX_CHARS]
        for start in range(0, len(text), step)
        if text[start : start + QUERY_CHUNK_MAX_CHARS].strip()
    ]
