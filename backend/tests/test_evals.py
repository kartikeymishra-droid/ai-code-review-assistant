import json
import sys
from pathlib import Path

EVALS = Path(__file__).parent.parent / "evals"
sys.path.insert(0, str(EVALS))

from run import score  # noqa: E402

E = {"file": "a.py", "category": "security", "start_line": 10, "end_line": 10}


def finding(**changes):
    return {**E, **changes}


def test_matching_rules():
    assert score([finding()], [E]) == (1, 0, 0)
    assert score([finding(start_line=11, end_line=12)], [E]) == (1, 0, 0)
    assert score([finding(start_line=12, end_line=12)], [E]) == (0, 1, 1)
    assert score([finding(category="correctness")], [E]) == (0, 1, 1)
    assert score([finding(), finding()], [E]) == (1, 1, 0)  # repeats are not free
    assert score([], [E]) == (0, 0, 1)


def test_expected_lines_point_at_code():
    for spec_file in EVALS.glob("corpus/*/case.json"):
        for e in json.loads(spec_file.read_text("utf-8"))["expected"]:
            lines = (spec_file.parent / "head" / e["file"]).read_text("utf-8").split("\n")
            assert lines[e["start_line"] - 1].strip()
