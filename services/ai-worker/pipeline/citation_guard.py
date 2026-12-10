"""Post-inference citation guard (FR-AI-06..10): strip any citation not present in the corpus."""

from __future__ import annotations

from dataclasses import dataclass

# Mock corpus keys. In production the guard checks primary keys in legal_corpus_chunk.
# These mirror what core-api's `seed_demo` loads.
KNOWN_CHUNK_IDS = frozenset({"CAP-16-S-53-4", "CAP-16-S-53-6", "LSK-SOPPEC-RULE-3", "CAP-80-S-106B"})


@dataclass
class GuardResult:
    sentences: list[dict]
    proposed: int
    validated: int
    stripped: list[str]


def apply_guard(sentences: list[dict], known: frozenset[str] = KNOWN_CHUNK_IDS) -> GuardResult:
    """Null out unverifiable citations. A sentence with no remaining anchor is kept but flagged by the caller."""
    proposed = validated = 0
    stripped: list[str] = []
    out = []
    for s in sentences:
        s = dict(s)
        cid = s.get("citation_chunk_id")
        if cid:
            proposed += 1
            if cid in known:
                validated += 1
            else:
                stripped.append(cid)
                s["citation_chunk_id"] = None
        out.append(s)
    return GuardResult(out, proposed, validated, stripped)
