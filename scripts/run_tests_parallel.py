#!/usr/bin/env python3
"""Run the test suite in parallel shards: `python scripts/run_tests_parallel.py [-n N] [pytest args]`.

The files are dealt to the shards by their recorded duration (tests/shard_weights.json: seconds per file,
heaviest first, each to the shard that is lightest so far), and a shard runs its files in the usual
alphabetical order in a pytest process of its own. So a run is reproducible: the same files meet in the
same order every time, whatever the machine does. A file without a recorded weight is dealt after all the
others, so a new test file moves no other file. `--record` runs the suite once in one process and writes
the weights anew (do that when the shards have drifted apart). With
BSENTINEL_DATABASE_URL set every shard gets an empty database of its own (`<database>_s<i>`) - the DB tests
truncate tables and would trample each other in one.

Exit code 0 only when every shard passed. The output of a failed shard is printed in full.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
COUNT = re.compile(r"(\d+) (passed|failed|error|errors|skipped|subtests passed)")


# The same shards everywhere (laptop, CI), whatever the number of cores: only then is a run reproducible.
SHARDS = 8
WEIGHTS = ROOT / "tests" / "shard_weights.json"
DURATION = re.compile(r"\s*([\d.]+)s (?:call|setup|teardown)\s+tests/([^:]+)::")


def deal(names: list[str], shards: int) -> dict[int, list[str]]:
    """The files of each shard: the weighed ones heaviest first to the lightest shard, then the others."""
    weights = json.loads(WEIGHTS.read_text()) if WEIGHTS.exists() else {}
    known = sorted((n for n in names if n in weights), key=lambda n: (-weights[n], n))
    load = [0.0] * shards
    dealt: dict[int, list[str]] = {}
    for name in [*known, *sorted(n for n in names if n not in weights)]:
        shard = load.index(min(load))
        load[shard] += weights.get(name, 1.0)
        dealt.setdefault(shard, []).append(name)
    return {shard: sorted(files) for shard, files in dealt.items()}


def record(pytest_args: list[str]) -> int:
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--durations=0", *pytest_args]
    done = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    weights: dict[str, float] = {}
    for line in done.stdout.splitlines():
        found = DURATION.match(line)
        if found:
            weights[found[2]] = weights.get(found[2], 0.0) + float(found[1])
    print(done.stdout.strip().splitlines()[-1])
    if done.returncode == 0:
        WEIGHTS.write_text(json.dumps({k: round(v, 1) for k, v in sorted(weights.items())}, indent=1) + "\n")
        print(f"wrote {WEIGHTS.relative_to(ROOT)} ({len(weights)} files)")
    return done.returncode


def own_database(url: str, shard: int) -> str:
    import psycopg
    from psycopg import sql

    parts = urlsplit(url)
    name = f"{parts.path.lstrip('/')}_s{shard}"
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    return urlunsplit(parts._replace(path=f"/{name}"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-n", type=int, default=SHARDS, help="number of shards")
    parser.add_argument("--record", action="store_true", help="measure every file and write the weights")
    args, pytest_args = parser.parse_known_args()
    if args.record:
        return record(pytest_args)
    shards = max(1, args.n)
    dealt = deal([path.name for path in (ROOT / "tests").glob("test_*.py")], shards)
    files = {shard: [f"tests/{name}" for name in names] for shard, names in dealt.items()}
    url = os.environ.get("BSENTINEL_DATABASE_URL")
    if url and not (urlsplit(url).scheme.startswith("postgres") and urlsplit(url).path.strip("/")):
        print("BSENTINEL_DATABASE_URL must be a postgresql:// URL that names a database (the shards' are derived)")
        return 2
    if not url and os.environ.get("BSENTINEL_DB_TESTS"):
        # the DB tests truncate tables: all shards in the one default database would trample each other
        print("BSENTINEL_DB_TESTS is set without BSENTINEL_DATABASE_URL: set the URL, or run plain pytest")
        return 2
    started = time.monotonic()
    running = []
    for shard, names in sorted(files.items()):
        env = dict(os.environ)
        if url:
            env["BSENTINEL_DATABASE_URL"] = own_database(url, shard)
        log = tempfile.TemporaryFile(mode="w+")
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *pytest_args, *names]
        running.append((shard, names, log, subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=log, stderr=log)))
    totals: dict[str, int] = {}
    failed = []
    for shard, names, log, proc in running:
        code = proc.wait()
        log.seek(0)
        text = log.read()
        last = text.strip().splitlines()[-1] if text.strip() else "(no output)"
        for number, what in COUNT.findall(last):
            totals[what] = totals.get(what, 0) + int(number)
        print(f"shard {shard} ({len(names)} files): {last.strip('= ')}", flush=True)
        if code != 0:
            failed.append((shard, names, text))
    for shard, names, text in failed:
        print(f"\n===== shard {shard} failed: pytest -q {' '.join(names)} =====\n{text}")
    summary = ", ".join(f"{n} {what}" for what, n in totals.items())
    print(f"{'FAILED' if failed else 'OK'}: {summary} in {time.monotonic() - started:.0f}s ({shards} shards)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
