"""How fast the merge queue lands pull requests on this machine.

    python demo/bench.py            # 300 pull requests
    python demo/bench.py 1000

Everything happens in a temporary folder, deleted afterwards. Each pull request adds one file,
so none conflicts and no checks run: this measures landing alone, not testing.
"""

import argparse
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hangar import flow  # noqa: E402
from hangar.local import LocalForge  # noqa: E402


def branches(git_dir, count):
    """`count` branches off main, each adding one file, written in a single git process."""
    who = "committer bench <bench@hangar.invalid> 0 +0000\n"
    stream = [f"commit refs/heads/main\n{who}data 5\nstart\nM 100644 inline README\ndata 6\nbench\n\n"]
    for i in range(count):
        stream.append(f"commit refs/heads/b{i}\n{who}data 6\nchange\nfrom refs/heads/main\n"
                      f"M 100644 inline files/{i}.txt\ndata 2\nx\n\n")
    subprocess.run(["git", "-C", str(git_dir), "fast-import", "--quiet"],
                   input="".join(stream).encode(), check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("count", nargs="?", type=int, default=300)
    count = parser.parse_args().count
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
        forge = LocalForge(home)
        forge.create_repo("bench")
        branches(forge.path("bench"), count)
        for i in range(count):
            number = forge.create_pr("bench", f"change {i}", f"b{i}")["number"]
            forge.queue_pr("bench", number)
        start = time.perf_counter()
        landed = flow.land(forge)
        seconds = time.perf_counter() - start
    print(f"{landed} of {count} landed in {seconds:.1f} s: {seconds / max(landed, 1):.3f} s each, "
          f"about {int(86400 * landed / seconds):,} a day")
    return 0 if landed == count else 1


if __name__ == "__main__":
    sys.exit(main())
