"""Developer helper: re-run a conflicted 3-way merge with CRLF normalized to LF.

Usage (during a conflicted `git merge`): python tools/lf_merge.py path [path ...]
Writes the merged file (conflict markers only where real conflicts remain) and prints the count.
"""
import subprocess
import sys
import tempfile
from pathlib import Path


def stage(i: int, path: str) -> bytes:
    r = subprocess.run(["git", "show", f":{i}:{path}"], capture_output=True)
    return r.stdout.replace(b"\r\n", b"\n") if r.returncode == 0 else b""


def main(paths):
    for path in paths:
        with tempfile.TemporaryDirectory() as d:
            names = []
            for i, tag in ((2, "ours"), (1, "base"), (3, "theirs")):
                f = Path(d) / tag
                f.write_bytes(stage(i, path))
                names.append(str(f))
            r = subprocess.run(["git", "merge-file", "-p", "-L", "ours", "-L", "base", "-L", "theirs", *names],
                               capture_output=True)
            Path(path).write_bytes(r.stdout)
            print(f"{path}: {r.returncode} conflict(s)")


if __name__ == "__main__":
    main(sys.argv[1:])
