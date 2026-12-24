"""deploy/upgrade.sh on a made-up clone and installation, with stand-ins for sudo, systemctl, cargo, pip and curl
(Linux, with bash, git and rsync; skipped elsewhere): the order of the steps, what is copied and what is kept, a
dry run changing nothing, the new version of the script taking over after a pull, and what happens to the
services when each step fails.

    python3 tests/test_upgrade.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "upgrade.sh"
API, FETCH = "zmanim-sky-api.service", "zmanim-sky-fetch.timer"

# Each stand-in writes its command line to $LOG and fails when $FAIL names it
STUB = """#!/bin/bash
echo "{name} $*" >> "$LOG"
case " $FAIL " in *" {name} "*) echo "{name} made to fail" >&2; exit 1 ;; esac
{body}
"""
# Runs the command as this user: -u and the ownership only root can give are left out
SUDO = """[ "$1" = -v ] && exit 0
[ "$1" = -u ] && shift 2
args=(); for a in "$@"; do case "$a" in --chown=*) ;; *) args+=("$a") ;; esac; done
exec "${args[@]}"
"""
SYSTEMCTL = """if [ "$1" = is-enabled ]; then case " $ENABLED " in *" ${@: -1} "*) exit 0 ;; *) exit 1 ;; esac; fi"""


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(mode)


class World:
    """A remote with one commit more than the clone, the clone, and an installation of the clone's version."""

    def __init__(self, tmp: Path):
        self.tmp, self.log = tmp, tmp / "log"
        self.remote, self.clone, self.app, self.units = (tmp / n for n in ("remote", "clone", "app", "units"))
        for name, body in {"sudo": SUDO, "systemctl": SYSTEMCTL, "cargo": "", "curl": "", "journalctl": "",
                           "chown": "", "rsync": f'exec {shutil.which("rsync")} "$@"'}.items():
            write(tmp / "bin" / name, STUB.format(name=name, body=body), 0o755)
        script = SCRIPT.read_text(encoding="utf-8")
        for name, text in {"code.py": "old", "requirements.txt": "", ".gitignore": "ignored\n",
                           "config.example.json": '{"api": {}, "terrain": {}}',
                           f"deploy/{API}": "api 1", f"deploy/{FETCH}": "fetch 1"}.items():
            write(self.remote / name, text)
        write(self.remote / "deploy" / "upgrade.sh", script, 0o755)
        self.git(self.remote, "init", "-q", "-b", "main")
        self.commit("first")
        self.git(tmp, "clone", "-q", str(self.remote), str(self.clone))
        shutil.copytree(self.clone, self.app, ignore=shutil.ignore_patterns(".git"))
        write(self.app / "venv" / "bin" / "pip", STUB.format(name="pip", body=""), 0o755)
        write(self.app / "config.json", '{"api": {"host": "0.0.0.0", "port": 1234}, "secret": "t0ken"}', 0o644)
        write(self.units / API, "api 1")
        write(self.units / FETCH, "fetch 1")
        write(self.remote / "code.py", "new")
        write(self.remote / "deploy" / API, "api 2")
        write(self.remote / "deploy" / FETCH, "fetch 2")
        write(self.remote / "deploy" / "upgrade.sh", script.replace('say "Done:', 'say "Done by the new script:'), 0o755)
        self.commit("second")

    def git(self, where: Path, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=where,
                              check=True, capture_output=True, text=True).stdout

    def commit(self, message: str) -> None:
        self.git(self.remote, "add", "-A")
        self.git(self.remote, "commit", "-q", "-m", message)

    def run(self, *args: str, fail: str = "", enabled: str = f"{API} {FETCH}") -> tuple[int, str, list[str]]:
        """(exit status, output, the stand-ins' command lines)"""
        self.log.write_text("")
        env = {**os.environ, "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "LOG": str(self.log), "FAIL": fail,
               "ENABLED": enabled, "ZMANIM_SKY_APP": str(self.app), "ZMANIM_SKY_UNITS": str(self.units),
               "ZMANIM_SKY_STATUS_WAIT_S": "1"}
        env.pop("SUDO_USER", None)
        p = subprocess.run(["bash", str(self.clone / "deploy" / "upgrade.sh"), *args], env=env, timeout=60,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        calls = [c for c in self.log.read_text().splitlines() if not c.startswith("sudo ")]
        return p.returncode, p.stdout, calls

    def installed(self) -> dict[str, str]:
        return {str(p.relative_to(self.tmp)): p.read_text() for d in (self.app, self.units)
                for p in sorted(d.rglob("*")) if p.is_file()}


def steps(calls: list[str]) -> list[str]:
    """The calls that change or check something, shortened to the command and its first word."""
    return [" ".join(c.split()[:2]) for c in calls if "is-enabled" not in c]


def test_dry_run(w: World) -> None:
    before, head = w.installed(), w.git(w.clone, "rev-parse", "HEAD")
    code, out, calls = w.run("--dry-run")
    check(code == 0 and "second" in out, f"the new commit is listed: {out}")
    check(w.installed() == before and w.git(w.clone, "rev-parse", "HEAD") == head and not calls,
          f"nothing changed, no sudo or systemctl: {calls}")


def test_upgrade(w: World) -> None:
    write(w.clone / "ignored", "private")
    write(w.clone / "untracked", "private")
    code, out, calls = w.run("--yes")
    check(code == 0, out)
    check("Done by the new script" in out, f"the pulled script took over: {out}")
    check(steps(calls) == ["systemctl stop", "rsync -a", "chown zmanim-sky:", "cargo build", "pip install",
                           "systemctl daemon-reload", "systemctl start", "curl -fsS"], f"the order: {calls}")
    check(f"systemctl stop {FETCH} {API}" in calls and f"systemctl start {FETCH} {API}" in calls, calls)
    check("http://127.0.0.1:1234/v1/status" in calls[-1], calls[-1])
    check((w.app / "code.py").read_text() == "new" and (w.units / API).read_text() == "api 2", "installed")
    check(not (w.app / "ignored").exists() and not (w.app / "untracked").exists(), "only tracked files copied")
    check(not (w.app / ".git").exists() and (w.app / "venv/bin/pip").exists(), ".git left out, venv kept")
    check(json.loads((w.app / "config.json").read_text())["secret"] == "t0ken", "config.json kept")
    check((w.app / "config.json").stat().st_mode & 0o777 == 0o600, "and private")
    check("config.json (the defaults apply): terrain" in out and "t0ken" not in out, f"new sections only: {out}")
    code, out, calls = w.run("--yes")
    check(code == 0 and "\n0 files" in out and "systemctl start" in steps(calls), f"again, with nothing new: {out}")


def test_edited_unit(w: World) -> None:
    write(w.units / API, "api 1, edited here")
    code, out, _ = w.run("--yes")
    check(code == 0 and "not replaced: " + API in out, out)
    check((w.units / API).read_text() == "api 1, edited here", "the edited unit is kept")
    check((w.units / FETCH).read_text() == "fetch 2", "the other one is replaced")


def test_only_enabled(w: World) -> None:
    code, out, calls = w.run("--yes", enabled=API)
    check(code == 0 and f"systemctl start {API}" in calls, f"a timer that is off stays off: {calls}")
    code, out, calls = w.run("--yes", enabled="")
    check(code == 0 and "not enabled" in out and not any(s in steps(calls) for s in ("systemctl start", "curl -fsS")),
          f"{out}\n{calls}")


def test_refusals(w: World) -> None:
    before = w.installed()
    code, out, calls = w.run()
    check(code == 1 and "use --yes" in out and not calls, f"nobody to ask: {out}")
    code, out, calls = w.run("--nonsense")
    check(code == 1 and "unknown option" in out, out)
    write(w.clone / "code.py", "edited")
    code, out, calls = w.run("--yes")
    check(code == 1 and "uncommitted changes" in out and "code.py" in out and not calls, out)
    w.git(w.clone, "checkout", "-q", "code.py")
    (w.app / "config.json").rename(w.tmp / "aside")
    code, out, calls = w.run("--yes")
    check(code == 1 and "no installation" in out and not calls, out)
    (w.tmp / "aside").rename(w.app / "config.json")
    check(w.installed() == before, "nothing installed by any of them")


def test_failures(w: World) -> None:
    code, out, calls = w.run("--yes", fail="rsync")
    check(code != 0 and steps(calls) == ["systemctl stop", "rsync -a", "systemctl start"], f"old code started: {calls}")
    check((w.app / "code.py").read_text() == "old", "and still whole")
    code, out, calls = w.run("--yes", fail="pip")
    check(code != 0 and "services STOPPED" in out and "systemctl start" not in steps(calls), f"{out}\n{calls}")
    code, out, calls = w.run("--yes", fail="cargo")
    check(code == 0 and "WARNING: the build failed" in out, f"goes on with numpy: {out}")
    code, out, calls = w.run("--yes", fail="curl")
    check(code == 1 and "did not answer" in out and "journalctl -u" in steps(calls), f"{out}\n{calls}")


def main() -> int:
    missing = [c for c in ("bash", "git", "rsync") if not shutil.which(c)]
    if not sys.platform.startswith("linux") or missing:
        print(f"skipped: needs Linux with bash, git and rsync ({sys.platform}, missing: {missing or 'nothing'})")
        return 0
    for test in (test_dry_run, test_upgrade, test_edited_unit, test_only_enabled, test_refusals, test_failures):
        with tempfile.TemporaryDirectory() as tmp:
            test(World(Path(tmp)))
        print(f"ok  {test.__name__}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
