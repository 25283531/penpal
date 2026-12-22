#!/usr/bin/env python3
"""Batch 4 hybrid-recall probes （定稿 §4/§10).

Dataset: recall_probes.jsonl — 30 memories (zh+en) and 25 hard
queries (zh synonyms, en synonyms, zh<->en cross-language) whose
wording deliberately avoids keyword overlap with the target
memory.

--validate-only: deterministic checks, no provider (dataset
shape; keyword-only Recall@5 baseline computed and printed).
--run: embed memories + queries with the CONFIGURED embedding
provider (app.embeddings, same resolution as production) and
compare keyword-only vs hybrid Recall@5 / Recall@12 through the
production select_memories. Acceptance （定稿 §10): hybrid Top-5
recall improves >=30% relative over keyword-only, or reaches
>=85% absolute. Exit non-zero when neither holds. Without a
configured provider this exits with an explicit error — it never
fabricates a result.

Run on the server (settings live in its DB):
  python eval/run_recall_probes.py --run
"""
import argparse
import json
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))
PROBES = Path(__file__).resolve().parent / "recall_probes.jsonl"


def load():
    rows = [json.loads(line) for line in
            PROBES.read_text(encoding="utf-8").splitlines()
            if line.strip()]
    memories = [r for r in rows if r["kind"] == "memory"]
    queries = [r for r in rows if r["kind"] != "memory"]
    return memories, queries


def pool(memories):
    return [{"id": i + 1, "probe_id": m["id"], "kind": "note",
             "text": m["text"], "importance": 0.5,
             "confidence": "medium", "status": "active",
             "anchor": 0, "recall_count": 3,
             "created_at": "2026-12-01T00:00:00+00:00",
             "current_revision_id": 5000 + i}
            for i, m in enumerate(memories)]


def recall_at(selected, expect, k):
    return expect in [m["probe_id"] for m in selected[:k]]


def validate(memories, queries):
    from app import context
    problems = []
    ids = {m["id"] for m in memories}
    if len(memories) < 30 or len(queries) < 25:
        problems.append("dataset too small")
    for q in queries:
        if q["expect"] not in ids:
            problems.append(f"{q['id']}: expect {q['expect']} missing")
    entries = pool(memories)
    hits5 = sum(recall_at(
        context.select_memories(entries, q["query"], limit=12),
        q["expect"], 5) for q in queries)
    print(f"keyword-only Recall@5 baseline: {hits5}/{len(queries)}"
          f" = {hits5 / len(queries):.0%}")
    return problems


def run(memories, queries):
    from app import context, embeddings
    try:
        target = embeddings.resolve_embedding_target()
    except embeddings.EmbeddingUnavailable as e:
        print(f"ERROR: no embedding target configured: {e}",
              file=sys.stderr)
        return 2
    print(f"provider={target['provider']} model={target['model']}")
    entries = pool(memories)
    started = time.perf_counter()
    mem_vectors = embeddings.embed_texts(
        [m["text"] for m in memories], target)
    vectors = {entries[i]["current_revision_id"]:
               embeddings.normalize(v)
               for i, v in enumerate(mem_vectors)}
    kw5 = hy5 = hy12 = 0
    for q in queries:
        query_vector, _ = embeddings.embed_query(q["query"], target)
        if query_vector is None:
            print(f"ERROR: query embedding failed for {q['id']}",
                  file=sys.stderr)
            return 2
        kw = context.select_memories(entries, q["query"], limit=12)
        hy = context.select_memories(
            entries, q["query"], limit=12,
            query_vector=query_vector, vectors=vectors)
        kw5 += recall_at(kw, q["expect"], 5)
        hy5 += recall_at(hy, q["expect"], 5)
        hy12 += recall_at(hy, q["expect"], 12)
        rank = [m["probe_id"] for m in hy].index(q["expect"]) + 1 \
            if q["expect"] in [m["probe_id"] for m in hy] else "-"
        print(f"{q['id']} {q['kind']}: expect={q['expect']} "
              f"hybrid_rank={rank}")
    n = len(queries)
    elapsed = time.perf_counter() - started
    print(f"keyword Recall@5 {kw5}/{n} = {kw5 / n:.0%}; "
          f"hybrid Recall@5 {hy5}/{n} = {hy5 / n:.0%}; "
          f"hybrid Recall@12 {hy12}/{n} = {hy12 / n:.0%}; "
          f"elapsed {elapsed:.1f}s")
    relative = (hy5 - kw5) / kw5 if kw5 else float("inf")
    ok = relative >= 0.30 or hy5 / n >= 0.85
    print("PASS" if ok else "FAIL",
          f"(relative improvement {relative:.0%}, need >=30% "
          "or absolute >=85%)")
    return 0 if ok else 1


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--validate-only", action="store_true")
    group.add_argument("--run", action="store_true")
    args = parser.parse_args()
    memories, queries = load()
    if args.validate_only:
        problems = validate(memories, queries)
        for problem in problems:
            print("PROBLEM:", problem)
        return 1 if problems else 0
    return run(memories, queries)


if __name__ == "__main__":
    raise SystemExit(main())
