"""Batch 1 K: deterministic probe-set validation (CI-safe, no LLM).

The full Release Gate run (eval/run_probes.py --run) is manual and
never part of push CI, per architecture v7.3 §9.
"""
import importlib.util
import json
from pathlib import Path

from app.characters import CHARACTERS

EVAL = Path(__file__).resolve().parent.parent / "eval"


def _probes():
    return [json.loads(l) for l in
            (EVAL / "probes.jsonl").read_text(encoding="utf-8").splitlines()
            if l.strip()]


def test_probe_set_shape_and_coverage():
    probes = _probes()
    assert len(probes) >= 80
    ids = [p["id"] for p in probes]
    assert len(ids) == len(set(ids))
    chars = {p["character"] for p in probes if p["character"] != "*"}
    assert len(chars) == 21
    known = {c["id"] for c in CHARACTERS}
    assert chars <= known, chars - known
    cats = {p["category"] for p in probes}
    assert {"persona_daily", "persona_low", "persona_boundary",
            "memory", "private_vault", "filter"} <= cats
    for p in probes:
        assert p["user_letter"] and p["expected"] and p["hard_redlines"]


def test_runner_validate_only():
    spec = importlib.util.spec_from_file_location(
        "run_probes", EVAL / "run_probes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.validate(mod.load_probes()) == []
