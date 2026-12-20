"""server/cleanup.py: only cache folders the config no longer uses are listed, and deleted only with --delete.

    python3 tests/test_cleanup.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from zemaneh_shamayim.server import cleanup  # noqa: E402


def main() -> int:
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + msg)
        ok &= bool(cond)

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        source = {"name": "s", "vertical_crs": "EPSG:3855", "paths": ["a.tif"]}
        path = tmp / "config.json"
        path.write_text(json.dumps({"data_dir": str(tmp), "terrain": {"layers": {"sources": [source]},
                                                                       "fine": {"sources": [source]}}}))
        cfg = cleanup.load_config(str(path))
        kinds = {kind: (root, used) for kind, root, _, used in cleanup.current_folders(cfg)}

        def make(root, name):
            (root / name).mkdir(parents=True)
            (root / name / "x.npy").write_bytes(b"1234")
            return root / name

        old = [make(root, "0" * 10 if kind != "base surfaces" else "0" * 10 + "-srtm")
               for kind, (root, _) in kinds.items()]
        other = make(kinds["merged tiles"][0], "my-own-folder")

        found, notes = cleanup.unused(cfg)
        check(not found and len(notes) == 3, "the folders in use don't exist yet: nothing is offered")
        cleanup.main(["--config", str(path), "--delete"])
        check(all(p.exists() for p in old), "  and nothing is deleted")

        kept = [make(root, used) for root, used in kinds.values()]
        found, _ = cleanup.unused(cfg)
        check(sorted(p for _, p in found) == sorted(old), "the old folders are found")
        cleanup.main(["--config", str(path)])
        check(all(p.exists() for p in old), "without --delete they stay")
        cleanup.main(["--config", str(path), "--delete"])
        check(not any(p.exists() for p in old), "with --delete they are gone")
        check(all(p.exists() for p in kept) and other.exists(), "the folders in use and other folders stay")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
