"""Conservative test summary parsing and event classification unit tests."""

import sys

from install import SOURCE

sys.path.insert(0, str(SOURCE))
from monitoring import is_test_command, item_phase, record_test, test_counts

assert (
    is_test_command("python -m pytest -q")
    and is_test_command("npm run test")
    and not is_test_command("git status")
)
assert test_counts("pytest", "=== 2 passed, 1 failed, 3 skipped ===") == {
    "passed": 2,
    "failed": 1,
    "skipped": 3,
}
assert test_counts(
    "python -m unittest", "Ran 6 tests in 0.1s\nFAILED (failures=1, errors=1, skipped=1)"
) == {"passed": 3, "failed": 2, "skipped": 1}
assert test_counts("npm test", "Tests: 1 failed, 7 passed, 8 total") == {
    "passed": 7,
    "failed": 1,
    "skipped": 0,
}
assert test_counts("cargo test", "test result: ok. 8 passed; 0 failed; 0 ignored") == {
    "passed": 8,
    "failed": 0,
    "skipped": 0,
}
assert test_counts("ctest", "90% tests passed, 1 tests failed out of 10") == {
    "passed": 9,
    "failed": 1,
    "skipped": 0,
}
assert test_counts("pytest", "process ended with code 0") is None
assert item_phase({"type": "commandExecution", "command": "pytest"}) == "testing"
assert item_phase({"type": "fileChange"}) == "editing"
s = {}
item = {
    "type": "commandExecution",
    "id": "cmd",
    "command": "pytest",
    "status": "completed",
    "exitCode": 0,
    "aggregatedOutput": "=== 5 passed ===",
}
assert record_test(s, "thread", item) and not record_test(s, "thread", item)
assert s["test_progress"]["passed"] == 5 and s["test_progress"]["runs_ok"] == 1
assert record_test(s, "thread", {**item, "id": "unknown", "aggregatedOutput": None, "exitCode": 1})
assert (
    s["test_progress"]["runs_failed"] == 1
    and s["test_progress"]["unparsed"] == 1
    and s["test_progress"]["failed"] == 0
)
print(
    "PASS: observed phase/test runs, pytest/Jest/unittest/cargo/ctest counts, unknown output and duplicate completion"
)
