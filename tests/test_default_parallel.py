"""The default terrain.max_parallel: cores, held to what the memory budget allows.

    python tests/test_default_parallel.py
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zemaneh_shamayim import common  # noqa: E402

GB = 1024 ** 3


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what)
    if not ok:
        sys.exit(1)


def machine(tmp: Path, total_gb: float, limit: str | None = None):
    proc, cg = tmp / "proc", tmp / "cgroup"
    (proc / "self").mkdir(parents=True)
    (cg / "system.slice" / "api.service").mkdir(parents=True)
    (proc / "meminfo").write_text(f"MemTotal:       {int(total_gb * GB // 1024)} kB\nMemFree: 1 kB\n")
    (proc / "self" / "cgroup").write_text("0::/system.slice/api.service\n")
    (cg / "system.slice" / "api.service" / "memory.max").write_text("max\n")
    if limit:
        (cg / "system.slice" / "memory.max").write_text(limit + "\n")
    return common.memory_budget_mb(proc, cg)


with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    check(machine(d / "a", 16) == 12 * 1024, "no limit: 75% of the machine's memory")
    check(machine(d / "b", 16, str(8 * GB)) == 8 * 1024, "a lower limit on a parent cgroup is the budget")
    check(machine(d / "c", 16, str(64 * GB)) == 12 * 1024, "a higher limit changes nothing")
    check(common.memory_budget_mb(d / "none", d) is None, "no /proc: unknown")

    real_cores, real_budget = common.usable_cores, common.memory_budget_mb
    try:
        common.usable_cores = lambda: 6
        for budget, want, what in ((13484, 2, "an 18 GB, 6-core server"), (64000, 6, "plenty of memory: the cores"),
                                   (3000, 1, "too little for the API: still 1"), (None, 6, "unknown: the cores")):
            common.memory_budget_mb = lambda b=budget: b
            check(common.default_parallel() == want, f"{what}: {want}")
        common.memory_budget_mb = lambda: 13484
        (d / "config.json").write_text(json.dumps({"terrain": {"max_parallel": 3}}))
        check(common.load_config(str(d / "config.json"))["terrain"]["max_parallel"] == 3, "a set value is kept")
        check(common.load_config(str(d / "absent.json"))["terrain"]["max_parallel"] == 2, "unset: the default")
    finally:
        common.usable_cores, common.memory_budget_mb = real_cores, real_budget
