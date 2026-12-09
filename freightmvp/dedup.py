"""Duplicate detection and evidence merging: SimHash, field similarity, union-find, origin clusters."""
from __future__ import annotations

import datetime as dt
import hashlib
import re

from .normalize import fold


def simhash64(text: str, shingle: int = 3) -> int:
    toks = re.findall(r"\w+", fold(text))
    if not toks:
        return 0
    grams = [" ".join(toks[i:i + shingle]) for i in range(max(1, len(toks) - shingle + 1))]
    v = [0] * 64
    for g in grams:
        h = int.from_bytes(hashlib.md5(g.encode("utf-8")).digest()[:8], "big")
        for i in range(64):
            v[i] += 1 if (h >> i) & 1 else -1
    return sum(1 << i for i in range(64) if v[i] > 0)


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def text_hash(text: str) -> str:
    return hashlib.sha256(fold(text).encode("utf-8")).hexdigest()


def _val(fields: dict, key: str):
    v = fields.get(key)
    return v.get("value") if isinstance(v, dict) else None


def _phones(fields: dict) -> set:
    return {p["value"] for p in fields.get("phones", [])}


def field_similarity(f1: dict, f2: dict, d1: dt.date | None, d2: dt.date | None) -> float:
    """0.25*route + 0.25*commodity + 0.20*quantity + 0.15*date + 0.15*contact (missing parts score 0)."""
    o = _val(f1, "origin") is not None and _val(f1, "origin") == _val(f2, "origin")
    d = _val(f1, "destination") is not None and _val(f1, "destination") == _val(f2, "destination")
    route = 1.0 if (o and d) else 0.5 if (o or d) else 0.0
    com = 1.0 if _val(f1, "commodity") and _val(f1, "commodity") == _val(f2, "commodity") else 0.0
    q1, q2 = _val(f1, "quantity_t"), _val(f2, "quantity_t")
    qty = 1.0 if q1 and q2 and abs(q1 - q2) / max(q1, q2) <= 0.10 else 0.0
    date = 1.0 if d1 and d2 and abs((d1 - d2).days) <= 3 else 0.0
    contact = 1.0 if _phones(f1) & _phones(f2) else 0.0
    return round(0.25 * route + 0.25 * com + 0.20 * qty + 0.15 * date + 0.15 * contact, 3)


def same_item(e1: dict, e2: dict, cfg: dict) -> tuple[str, float]:
    """Return ('merge'|'candidate'|'distinct', score) for two evidence dicts."""
    if e1["text_hash"] == e2["text_hash"]:
        return "merge", 1.0
    if hamming(e1["simhash"], e2["simhash"]) <= cfg.get("simhash_max_hamming", 3):
        return "merge", 0.99
    s = field_similarity(e1["fields"], e2["fields"], e1.get("published"), e2.get("published"))
    if s >= cfg.get("merge_threshold", 0.85):
        return "merge", s
    if s >= cfg.get("candidate_threshold", 0.60):
        return "candidate", s
    return "distinct", s


class UnionFind:
    def __init__(self):
        self.parent: dict = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)

    def groups(self) -> dict:
        out: dict = {}
        for x in list(self.parent):
            out.setdefault(self.find(x), []).append(x)
        return out


def origin_key(ev: dict) -> str:
    """Independence key: re-posts of one origin count once.

    Official sources are independent per document; otherwise the first phone number,
    then the forwarded-from channel, then the publisher.
    """
    if ev.get("tier") == "A":
        return f"{ev['source_id']}:{ev.get('external_id')}"
    phones = sorted(_phones(ev.get("fields", {})))
    if phones:
        return "tel:" + phones[0]
    if ev.get("forwarded_from"):
        return "fwd:" + fold(ev["forwarded_from"])
    return "pub:" + (ev.get("publisher") or ev["source_id"])
