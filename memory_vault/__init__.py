"""Memory Vault — Local-First MCP Agent Memory Engine (zero-dependency Python 3.9+ stdlib)."""
from __future__ import annotations

__version__ = "1.5.0"

from memory_vault.facets import assess_evidence, compute_text_similarity
from memory_vault.search import BigramDecayReranker, Reranker, Retriever, reciprocal_rank_fusion
from memory_vault.store import MemoryStore
from memory_vault.tokenizer import VALID_CATEGORIES, contains_secret, get_db_path, normalize_scope

__all__ = [
    "__version__",
    "BigramDecayReranker",
    "MemoryStore",
    "Reranker",
    "Retriever",
    "VALID_CATEGORIES",
    "assess_evidence",
    "compute_text_similarity",
    "contains_secret",
    "get_db_path",
    "normalize_scope",
    "reciprocal_rank_fusion",
]
