"""Release gate using synthetic fixtures only. No documents or PII in reports.

Run locally in the project environment, or via --port against the installed
portable on a clean Windows runner. --simulate-int8 is an isolated accuracy
experiment, never used by the server, and never saves weights to disk.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import tempfile
import time

CORPUS = Path(__file__).parent / "tests" / "fixtures" / "synthetic_gold.jsonl"


def simulate_int8():
    """Round-trip expert weights through symmetric int8 per output channel."""
    import torch
    from server import inference

    model = inference.get_model().get_runtime().model
    before = after = 0
    with torch.inference_mode():
        for name, weight in model.named_parameters():
            if not name.endswith(("mlp1_weight", "mlp2_weight")):
                continue
            for expert in weight:
                values = expert.float()
                scale = values.abs().amax(dim=0).clamp_min(1e-12) / 127
                integers = (values / scale).round().to(torch.int8)
                expert.copy_(integers.float() * scale)
                before += expert.numel() * expert.element_size()
                after += integers.numel() + scale.numel() * scale.element_size()
    if not before:
        raise RuntimeError("No compatible expert matrices")
    print(json.dumps({"expert_bytes": before, "estimated_int8_expert_bytes": after}))


def predict(text, mode, port):
    if port:
        import requests
        response = requests.post(f"http://127.0.0.1:{port}/api/redact",
                                 json={"text": text, "mode": mode}, timeout=600)
        response.raise_for_status()
        return response.json()
    from server import inference
    return inference._redact_sync(text, mode).to_dict()


def measure(examples, mode, port):
    start = time.monotonic()
    hits = exact = covered = false_positives = leaks = gold = 0
    missed = []
    for i, example in enumerate(examples, start=1):
        output = predict(example["text"], mode, port)
        spans = output["detected_spans"]
        labels = example["label"]
        gold += len(labels)
        for span in spans:
            if any(span["start"] < g["end"] and g["start"] < span["end"] for g in labels):
                hits += 1
            else:
                false_positives += 1
        for g in labels:
            a, b = g["start"], g["end"]
            exact += any(s["start"] == a and s["end"] == b for s in spans)
            if all(any(s["start"] <= j < s["end"] for s in spans) for j in range(a, b)):
                covered += 1
            else:
                missed.append(i)
            leaks += example["text"][a:b] in output["redacted_text"]
    # Preserve 2.12 exact boundaries and 2.11 precision at each operating
    # point. A partial overlap by itself does not pass.
    precision = hits / max(1, hits + false_positives)
    aggressive = mode == "aggressive"
    passed = (gold >= 32 and covered == gold and not leaks and exact >= 29
              and precision >= (30/32 if aggressive else 30/31)
              and false_positives <= (2 if aggressive else 1))
    print(json.dumps(dict(mode=mode, examples=len(examples), gold=gold, fully_covered=covered,
                          missed_rows=missed, exact=exact, residual=leaks, fp=false_positives,
                          precision=round(precision, 4),
                          seconds=round(time.monotonic() - start, 2), passed=passed)), flush=True)
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--port", type=int)
    group.add_argument("--simulate-int8", action="store_true")
    args = parser.parse_args()
    examples = [json.loads(row) for row in CORPUS.read_text(encoding="utf-8").splitlines()]
    with tempfile.TemporaryDirectory() as tmp:
        if not args.port:
            os.environ["PF_DICT_PATH"] = str(Path(tmp) / "empty.json")
            from server import inference, vocab
            if not inference._checkpoint_is_valid(inference.checkpoint_dir()) or not vocab.is_present():
                raise SystemExit("Local checkpoint and tokenizer vocabulary required")
        if args.simulate_int8:
            simulate_int8()
        checks = [measure(examples, mode, args.port)
                  for mode in ("balanced", "conservative", "aggressive")]
        return int(not all(checks))


if __name__ == "__main__":
    raise SystemExit(main())
