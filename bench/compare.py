"""Compara um resultado do benchmark com um baseline e falha em regressões acima da tolerância.

    uv run python -m bench.compare novo.json --baseline bench/baseline-ci.json --tolerance 0.5

Em runner compartilhado use tolerância alta (0.5 = 50%): serve para pegar regressões
grosseiras, não diferenças pequenas. Para comparações finas, use hardware dedicado.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# (caminho, maior_é_melhor)
METRICS: list[tuple[str, bool]] = [
    ("ingest_new_keys.ingest.requests_per_second", True),
    ("ingest_new_keys.ingest.latency_ms.p95", False),
    ("overwrite_same_keys.ingest.requests_per_second", True),
    ("delivery_fast_receiver.deliveries_per_second", True),
]


def get(data: dict[str, Any], path: str) -> float | None:
    node: Any = data["scenarios"]
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return float(node) if isinstance(node, int | float) else None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("result", type=Path)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--tolerance", type=float, default=0.5)
    args = parser.parse_args()
    new = json.loads(args.result.read_text())
    base = json.loads(args.baseline.read_text())
    failures = []
    print(f"{'métrica':55} {'baseline':>10} {'atual':>10} {'variação':>9}")
    for path, higher in METRICS:
        b, n = get(base, path), get(new, path)
        if b is None or n is None or b == 0:
            print(f"{path:55} {'—':>10} {'—':>10}")
            continue
        change = (n - b) / b
        worse = -change if higher else change
        flag = "  REGRESSÃO" if worse > args.tolerance else ""
        print(f"{path:55} {b:10.1f} {n:10.1f} {change:+8.0%}{flag}")
        if flag:
            failures.append(path)
    for name, scenario in new["scenarios"].items():
        if "error" in scenario:
            failures.append(f"{name}: {scenario['error']}")
    if failures:
        print("\nFalhou:", ", ".join(failures))
        sys.exit(1)
    print("\nSem regressões acima da tolerância.")


if __name__ == "__main__":
    main()
