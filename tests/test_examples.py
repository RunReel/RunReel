from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from test_schema import VALIDATOR as V1_VALIDATOR
from test_trace_v2 import VALIDATOR

from runreel.trace import dumps
from runreel.trace.tracer import record

ROOT = Path(__file__).parent.parent
# From Python 3.12, comprehensions run inline (PEP 709), so traces differ in two families.
FAMILY = "py312" if sys.version_info >= (3, 12) else "py310"
GOLDEN = Path(__file__).parent / "fixtures" / "golden" / FAMILY
FROZEN = Path(__file__).parent / "fixtures" / "v1" / "golden" / FAMILY  # format 1's, kept
EXAMPLES = {
    "binary_search": "binary_search([1, 3, 4, 7, 9, 11, 15], 9)",
    "bst_insert": "build([5, 3, 8, 1, 4])",
    "dijkstra": "dijkstra(G, 0)",
    "lcs": 'lcs("ABCBDAB", "BDCABA")',
    "reverse_list": "reverse(build([1, 2, 3, 4, 5]))",
}


@pytest.mark.parametrize("name", EXAMPLES)
def test_example_matches_its_golden_trace(name: str) -> None:
    trace = record(ROOT / "examples" / f"{name}.py", EXAMPLES[name], schema=2)
    VALIDATOR.validate(json.loads(dumps(trace)))
    # Which Python recorded it changes from run to run, so the goldens leave it out.
    expected = json.dumps({**trace, "python": ""}, indent=1, ensure_ascii=False) + "\n"
    golden = GOLDEN / f"{name}.json"
    if os.environ.get("RUNREEL_UPDATE_GOLDEN"):
        golden.parent.mkdir(parents=True, exist_ok=True)
        golden.write_text(expected, encoding="utf-8")
    assert golden.read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("name", EXAMPLES)
def test_format_1_is_still_written_as_before(name: str) -> None:
    trace = record(ROOT / "examples" / f"{name}.py", EXAMPLES[name], schema=1)
    V1_VALIDATOR.validate(json.loads(dumps(trace)))
    expected = json.dumps(trace, indent=1, ensure_ascii=False) + "\n"
    assert (FROZEN / f"{name}.json").read_text(encoding="utf-8") == expected


@pytest.mark.parametrize("name", EXAMPLES)
def test_format_2_costs_little_more_than_format_1(name: str) -> None:
    """Format 2 adds its tables but sends the stack as changes, so a trace grows by at most 5%
    and 1 KB."""
    old, new = (
        len(dumps(json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))).encode())
        for folder in (FROZEN, GOLDEN)
    )
    assert new <= old * 1.05 + 1024
