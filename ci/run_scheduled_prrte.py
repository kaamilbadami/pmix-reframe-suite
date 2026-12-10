#!/usr/bin/env python3
"""Test the oldest unverified PRRTE master commit against a fixed OpenPMIx revision."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from apply_reconciled_pmix_state import ensure_no_symlink_components, fsync_directory, locked_state, read_regular_file
from collect_pmix_child_results import atomic_write

PMIX = "9dc9c8d6af6cb643e69310669aa5a82fe087a18b"
BASELINE = {
    "schema_version": 1,
    "pmix_commit": PMIX,
    "prrte_commit": "26f665c184be978b7ba2e62a03c2250d4e27e8a9",
    "suite_commit": "6d60495469844b3e0b6a6bf2b43cc628b1388438",
    "job_id": "264887",
}
SHA = re.compile(r"[0-9a-f]{40}")
UPSTREAM = "https://github.com/openpmix/prrte.git"
STATE = Path("/lustre/orion/gen243/world-shared/kbadami/openpmix-ci/prrte-master.json")


def write_json(path, data):
    atomic_write(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode())


def discover(repo, baseline):
    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], universal_newlines=True, timeout=180
        ).strip()

    repo.mkdir()
    git("init", "--bare")
    git("fetch", "--no-tags", UPSTREAM, "refs/heads/master")
    head = git("rev-parse", "FETCH_HEAD")
    history = git("rev-list", "--first-parent", head).splitlines()
    if baseline not in history:
        raise ValueError("PRRTE checkpoint is not on the upstream master first-parent history")
    commits = list(reversed(history[:history.index(baseline)]))
    if not SHA.fullmatch(head) or any(not SHA.fullmatch(commit) for commit in commits):
        raise ValueError("invalid PRRTE discovery revision")
    return head, commits


def execute_candidate(argv, env):
    venv = Path(env["PMIX_JOB_ROOT"]) / "venv" / "bin"
    python = str(venv / "python")
    subprocess.check_call([sys.executable, "-m", "venv", str(venv.parent)], env=env)
    subprocess.check_call(
        [python, "-m", "pip", "install", "Cython==3.2.6", "reframe-hpc==4.10.0"], env=env)
    return subprocess.call(argv, env=dict(env, PMIX_PYTHON=python, RFM_BIN=str(venv / "reframe")))


def read_checkpoint(state):
    checkpoint = json.loads(read_regular_file(state).decode()) if state.exists() else BASELINE
    if (checkpoint.get("schema_version") != 1 or checkpoint.get("pmix_commit") != PMIX
            or not SHA.fullmatch(checkpoint.get("prrte_commit", ""))
            or not SHA.fullmatch(checkpoint.get("suite_commit", ""))):
        raise ValueError("invalid PRRTE checkpoint or different OpenPMIx baseline")
    return checkpoint


def run(env, state=STATE, find=discover, execute=execute_candidate):
    root = Path(env["PMIX_JOB_ROOT"])
    suite = env["CI_COMMIT_SHA"]
    if not SHA.fullmatch(suite):
        raise ValueError("invalid suite revision")
    state = ensure_no_symlink_components(state)
    with locked_state(state):
        checkpoint = read_checkpoint(state)

        previous = checkpoint["prrte_commit"]
        head, commits = find(root / "prrte-discovery.git", previous)
        result_file = root / "prrte-schedule.json"
        result = dict(pmix_commit=PMIX, suite_commit=suite, previous=previous,
                      upstream_head=head, discovered=len(commits), status="up_to_date")
        if not commits:
            write_json(result_file, result)
            print("No new PRRTE commits after " + previous, flush=True)
            return 0

        target = commits[0]
        result.update(status="running", prrte_commit=target)
        write_json(result_file, result)
        print("Testing PRRTE {} with OpenPMIx {} ({} pending)".format(
            target, PMIX, len(commits)), flush=True)
        status = execute(["bash", "ci/run_exact_pmix_commit.sh"], env=dict(
            env, PMIX_COMMIT=PMIX, PRRTE_COMMIT=target, PRRTE_BRANCH="master"))
        if status == 0:
            write_json(state, dict(schema_version=1, pmix_commit=PMIX, prrte_commit=target,
                                   suite_commit=suite, job_id=env["CI_JOB_ID"]))
            fsync_directory(state.parent)
        result.update(status="passed" if status == 0 else "failed", exit_code=status)
        write_json(result_file, result)
        return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(run(os.environ))
