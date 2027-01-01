"""The root dispatcher that starts dashboard-queued tests: runs the real script with fake systemd commands."""

from __future__ import annotations

import json
import os
import resource
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dashboard.strategy_tests import StrategyTestRequest, StrategyTests
from dashboard.time_machine import queue_run

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/linux/bin/lebprime-research-dispatch"
pytestmark = pytest.mark.skipif(sys.platform != "linux" or not shutil.which("flock"), reason="needs bash and flock (Linux)")

FAKES = {
    # A unit is active while $FAKE/active/<unit> exists; $FAKE/result/<unit> holds how it ended.
    "systemctl": """case "$1" in
is-active) [[ -e "$FAKE/active/$3" ]];;
show) cat "$FAKE/result/$5" 2>/dev/null || echo success;;
stop) rm -f "$FAKE/active/$2";;
esac""",
    "logger": ":",
    "basename": 'echo x >> "$FAKE/basename_calls"; exec /usr/bin/basename "$@"',
    # Same output as `lebprime-research --detach`. The last argument is the test folder.
    "research": """id=$(/usr/bin/basename "${@: -1}"); echo "$id" >> "$FAKE/starts"
[[ -e "$FAKE/slow" ]] && sleep 1
[[ -e "$FAKE/broken_$id" ]] && exit 1
n=$(wc -l < "$FAKE/starts"); unit=$(printf 'lebprime-research-20260101-%06d' "$n")
touch "$FAKE/active/$unit"
echo "started $unit. Follow it: journalctl -fu $unit" """,
}


class Bench:
    def __init__(self, tmp: Path) -> None:
        self.fake, self.state = tmp / "fake", tmp / "dispatch"
        self.queue = tmp / "reports/dashboard_tests"
        for d in (self.fake / "active", self.fake / "result", self.fake / "bin", self.state, self.queue):
            d.mkdir(parents=True)
        for name, body in FAKES.items():
            path = self.fake / "bin" / name
            path.write_text("#!/usr/bin/env bash\n" + body + "\n")
            path.chmod(0o755)
        self.env = {**os.environ, "FAKE": str(self.fake), "PATH": f"{self.fake / 'bin'}:/usr/bin:/bin",
                    "LEBPRIME_DISPATCH_QUEUE": str(self.queue), "LEBPRIME_DISPATCH_STATE": str(self.state),
                    "LEBPRIME_DISPATCH_RESEARCH": str(self.fake / "bin/research")}
        self.tests = StrategyTests(tmp / "reports", self.state, tmp / "M1")

    def add(self, n: int) -> str:
        test_id = f"20260101-{n:06d}-abcdef"
        (self.queue / test_id).mkdir()
        (self.queue / test_id / "request.json").write_text("{}")
        return test_id

    def popen(self) -> subprocess.Popen:
        return subprocess.Popen(["bash", str(SCRIPT)], env=self.env)

    def run(self) -> None:
        subprocess.run(["bash", str(SCRIPT)], env=self.env, check=True, timeout=60)

    def starts(self) -> list[str]:
        path = self.fake / "starts"
        return path.read_text().split() if path.exists() else []

    def finish(self, test_id: str, result: str = "success") -> None:
        unit = (self.state / f"{test_id}.unit").read_text().strip()
        (self.fake / "result" / unit).write_text(result)
        (self.fake / "active" / unit).unlink()


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return Bench(tmp_path)


def test_dashboard_and_time_machine_requests_are_picked_up_in_order(bench: Bench) -> None:
    strategy = bench.tests.create(StrategyTestRequest(symbols=["XAUUSD"], timeframe="M5", start="2024-01-01", end="2025-01-01"))["id"]
    time.sleep(1.1)  # ids start with the second, and the queue runs in id order
    machine = queue_run(bench.tests, {"symbol": "XAUUSD", "timeframe": "M5", "side": "BUY", "entry1": 2000.0, "sl": 1995.0}, source="manual").name
    assert json.loads((bench.queue / machine / "request.json").read_text())["kind"] == "time_machine"
    bench.run()
    assert bench.starts() == [strategy]
    assert bench.tests.state(strategy, {}) == "RUNNING" and bench.tests.state(machine, {}) == "QUEUED"
    bench.finish(strategy)
    bench.run()
    assert bench.starts() == [strategy, machine]
    bench.finish(machine)
    bench.run()
    bench.run()
    assert bench.starts() == [strategy, machine]  # nothing is repeated
    assert bench.tests.state(machine, {"state": "COMPLETED"}) == "COMPLETED"


def test_one_test_at_a_time(bench: Bench) -> None:
    first, second = bench.add(1), bench.add(2)
    for _ in range(3):
        bench.run()
    assert bench.starts() == [first]
    bench.finish(first)
    bench.run()
    assert bench.starts() == [first, second]


def test_two_dispatchers_at_once_start_one_test(bench: Bench) -> None:
    first = bench.add(1)
    bench.add(2)
    (bench.fake / "slow").touch()
    one = bench.popen()
    deadline = time.time() + 20
    while not bench.starts() and time.time() < deadline:
        time.sleep(0.02)
    two = bench.popen()  # while the first one is still starting its test
    assert two.wait(20) == 0 and one.wait(20) == 0
    assert bench.starts() == [first]


def test_failed_job_does_not_block_the_next(bench: Bench) -> None:
    first, second = bench.add(1), bench.add(2)
    bench.run()
    bench.finish(first, "exit-code")
    bench.run()
    assert (bench.state / f"{first}.done").read_text().startswith("exit-code ")
    assert bench.tests.state(first, {}) == "FAILED"
    assert bench.starts() == [first, second]


def test_job_that_cannot_start_is_retried_then_dropped(bench: Bench) -> None:
    first, second = bench.add(1), bench.add(2)
    broken = bench.fake / f"broken_{first}"
    broken.touch()
    bench.run()
    bench.run()
    assert bench.tests.state(first, {}) == "QUEUED"
    bench.run()
    assert (bench.state / f"{first}.done").read_text().startswith("start_failed ")
    bench.run()
    assert bench.starts() == [first] * 3 + [second]
    assert not list(bench.state.glob("*.tries"))


def test_short_start_problem_does_not_lose_the_test(bench: Bench) -> None:
    first = bench.add(1)
    broken = bench.fake / f"broken_{first}"
    broken.touch()
    bench.run()
    broken.unlink()
    bench.run()
    assert bench.tests.state(first, {}) == "RUNNING"
    assert not list(bench.state.glob("*.tries"))


def test_cancel_queued_and_running(bench: Bench) -> None:
    first, second, third = bench.add(1), bench.add(2), bench.add(3)
    bench.run()
    bench.tests.cancel(first)
    bench.tests.cancel(second)
    bench.run()
    assert bench.tests.state(first, {}) == bench.tests.state(second, {}) == "CANCELED"
    assert bench.starts() == [first, third]


def test_thousands_of_finished_tests_cost_almost_nothing(bench: Bench) -> None:
    for n in range(5000):
        (bench.state / f"{bench.add(n)}.done").write_text("success 2026-01-01T00:00:00Z\n")
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    bench.run()
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    assert not bench.starts()
    assert not (bench.fake / "basename_calls").exists()  # no program per folder: that took 30 s of CPU per run
    assert (after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime) < 3  # about 0.2 s; wide for a busy machine
    waiting = bench.add(999999)
    bench.run()
    assert bench.starts() == [waiting]
