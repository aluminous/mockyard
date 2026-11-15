import sys
from pathlib import Path

EVALS = Path(__file__).resolve().parents[2]
if str(EVALS) not in sys.path:
    sys.path.insert(0, str(EVALS))

# reference/ and wrong/ stand for agent output: their test_mock.py files are mock self-tests
# (run by `mockyard mock check`), not tests of this case.
collect_ignore_glob = ["reference/*", "wrong/*"]
