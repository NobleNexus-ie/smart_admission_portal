"""Dependency-free keyword retriever over policy/FAQ documents.

Documents (``.md`` / ``.txt``) are split into paragraph-level chunks and
scored with a TF-IDF-style keyword overlap. No embeddings, no network, no LLM.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    "a an and are as at be by can do does for from how i if in is it my of on or "
    "our the to what when where which who will with you your".split()
)
DEFAULT_POLICY_DIR = Path(__file__).resolve().parent / "policy_docs"
_SUFFIXES = {".md", ".txt"}


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]


@dataclass(frozen=True)
class Snippet:
    source: str
    text: str
    score: float

    def as_dict(self) -> dict:
        return {"source": self.source, "text": self.text, "score": round(self.score, 4)}


@dataclass(frozen=True)
class _Chunk:
    source: str
    text: str
    tokens: tuple[str, ...]


class PolicyRetriever:
    def __init__(self, docs_dir: Path | str | None = None, *, max_chunk_chars: int = 700) -> None:
        self.docs_dir = Path(docs_dir) if docs_dir else DEFAULT_POLICY_DIR
        self._max = max_chunk_chars
        self._chunks: list[_Chunk] = self._load()
        n = len(self._chunks)
        df: dict[str, int] = {}
        for c in self._chunks:
            for t in set(c.tokens):
                df[t] = df.get(t, 0) + 1
        self._idf = {t: math.log(1 + n / d) for t, d in df.items()}

    @property
    def is_empty(self) -> bool:
        return not self._chunks

    def _load(self) -> list[_Chunk]:
        if not self.docs_dir.is_dir():
            return []
        chunks: list[_Chunk] = []
        for path in sorted(self.docs_dir.rglob("*")):
            if path.suffix.lower() not in _SUFFIXES or not path.is_file():
                continue
            try:
                raw = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            source = path.relative_to(self.docs_dir).as_posix()
            for para in re.split(r"\n\s*\n", raw):
                para = para.strip()
                if not para:
                    continue
                for start in range(0, len(para), self._max):
                    piece = para[start:start + self._max].strip()
                    toks = tuple(_tokens(piece))
                    if toks:
                        chunks.append(_Chunk(source, piece, toks))
        return chunks

    def search(self, query: str, k: int = 3) -> list[Snippet]:
        q = set(_tokens(query or ""))
        if not q or not self._chunks or k <= 0:
            return []
        scored: list[Snippet] = []
        for c in self._chunks:
            ctoks = set(c.tokens)
            hit = q & ctoks
            if not hit:
                continue
            score = sum(self._idf.get(t, 0.0) for t in hit) / math.sqrt(len(c.tokens))
            scored.append(Snippet(c.source, c.text, score))
        scored.sort(key=lambda s: (-s.score, s.source))
        return scored[:k]
