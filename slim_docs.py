"""
Memory-lean RAG corpus for StatisticalPredictor / MetaClassifier.

The raw corpus (rag_documents_v2/all_pattern_documents.json, ~1.25 GB) costs
~2.7 GB RSS when json.load()-ed. This module builds a slim JSONL copy that
keeps only the docs the predictor would keep (same filter) and drops the
unused `text` field, then streams it into __slots__ objects. Docs expose the
read-only dict API the predictors use (.get / [] / in), so predictor code is
unchanged.

Build (once, and again whenever the raw corpus is regenerated):
    python slim_docs.py build
"""

import json
import os
import sys
from sys import intern

from trading_config import (
    EXCLUDED_INSTRUMENTS, PRIMARY_HORIZON,
    is_tradeable_instrument, is_tradeable_timeframe,
)

ROOT = os.path.dirname(os.path.abspath(__file__))
RAW_PATH = os.path.join(ROOT, "rag_documents_v2", "all_pattern_documents.json")
SLIM_PATH = os.path.join(ROOT, "rag_documents_v2", "slim_docs.jsonl")
DROP_FIELDS = {"text"}


def keep_doc(d):
    """Identical to the StatisticalPredictor/MetaClassifier eligibility filter."""
    if d.get("instrument") in EXCLUDED_INSTRUMENTS:
        return False
    if not is_tradeable_instrument(d.get("instrument", "")):
        return False
    if not is_tradeable_timeframe(d.get("timeframe", "")):
        return False
    if d.get(f"fwd_{PRIMARY_HORIZON}_return_pct") is None:
        return False
    if d.get(f"fwd_{PRIMARY_HORIZON}_direction") is None:
        return False
    return True


def build(raw_path=RAW_PATH, out_path=SLIM_PATH):
    with open(raw_path, "r") as f:
        raw = json.load(f)
    fields, kept = [], []
    seen = set()
    for d in raw:
        if not keep_doc(d):
            continue
        slim = {k: v for k, v in d.items() if k not in DROP_FIELDS}
        for k in slim:
            if k not in seen:
                seen.add(k)
                fields.append(k)
        kept.append(slim)
    tmp = out_path + ".tmp"
    with open(tmp, "w") as f:
        f.write(json.dumps({"__fields__": fields, "raw_total": len(raw)}) + "\n")
        for d in kept:
            f.write(json.dumps(d, separators=(",", ":")) + "\n")
    os.replace(tmp, out_path)
    return len(kept), len(raw)


class _SlimDocBase:
    __slots__ = ()

    def get(self, key, default=None):
        return getattr(self, key, default)

    def __getitem__(self, key):
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key) from None

    def __contains__(self, key):
        return hasattr(self, key)

    def keys(self):
        return [k for k in self.__slots__ if hasattr(self, k)]

    def items(self):
        return [(k, getattr(self, k)) for k in self.keys()]

    def to_dict(self):
        return dict(self.items())


def is_stale(raw_path=RAW_PATH, slim_path=SLIM_PATH):
    if not os.path.exists(slim_path):
        return True
    return os.path.exists(raw_path) and os.path.getmtime(raw_path) > os.path.getmtime(slim_path)


def load(slim_path=SLIM_PATH):
    """Stream the slim JSONL into __slots__ docs. Returns (docs, raw_total)."""
    with open(slim_path, "r") as f:
        header = json.loads(f.readline())
        fields = header["__fields__"]
        cls = type("SlimDoc", (_SlimDocBase,), {"__slots__": tuple(fields)})
        docs = []
        setter = object.__setattr__
        for line in f:
            obj = cls()
            for k, v in json.loads(line).items():
                setter(obj, k, intern(v) if isinstance(v, str) else v)
            docs.append(obj)
    return docs, header.get("raw_total", len(docs))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "build":
        n, total = build()
        print(f"Slim corpus: {n} of {total} docs -> {SLIM_PATH} "
              f"({os.path.getsize(SLIM_PATH) / 1e6:.0f} MB)")
    else:
        print(__doc__)
