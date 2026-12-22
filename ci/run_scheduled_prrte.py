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
from pmix_result_summary import runtime_outcomes
from run_pmix_with_prrte_fallback import prrte_build_failed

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
    if (checkpoint.get("schema_version") != 1 or not SHA.fullmatch(checkpoint.get("pmix_commit", ""))
            or not SHA.fullmatch(checkpoint.get("prrte_commit", ""))
            or not SHA.fullmatch(checkpoint.get("suite_commit", ""))):
        raise ValueError("invalid PRRTE checkpoint")
    return checkpoint


def resolve_pmix_master():
    fields = subprocess.check_output(
        ["git", "ls-remote", "--exit-code", "https://github.com/openpmix/openpmix.git",
         "refs/heads/master"], universal_newlines=True, timeout=60).split()
    if len(fields) != 2 or not SHA.fullmatch(fields[0]) or fields[1] != "refs/heads/master":
        raise ValueError("could not resolve an exact OpenPMIx master revision")
    return fields[0]


def pmix_incompatible(prefix):
    if not prrte_build_failed(prefix / "run-report.json"):
        return False
    # A compile failure by itself is insufficient: require an explicit PMIx
    # compatibility diagnostic from PRRTE configure.
    for path in (prefix / "stage").glob("**/build_prrte*/rfm_build.err"):
        if re.search(r"configure: error:.*(?:PRRTE requires (?:a )?PMIx|PMIX_CAP_[A-Z_]+|PMIx release of at least)",
                     path.read_text(errors="replace"), re.IGNORECASE):
            return True
    return False


def test_pair(env, pinned, candidate, execute=execute_candidate):
    """Keep PRRTE fixed; retry once on an explicit PMIx incompatibility."""
    if not SHA.fullmatch(pinned) or (candidate is not None and not SHA.fullmatch(candidate)):
        raise ValueError("invalid OpenPMIx pin or fallback")
    root = Path(env["PMIX_JOB_ROOT"])
    prefix = root / "reframe"
    if Path(env["PMIX_RFM_PREFIX"]) != prefix:
        raise ValueError("fallback requires the isolated ReFrame prefix")
    policy = dict(pinned=pinned, candidate=candidate, attempts=[], fallback_attempted=False)

    def save():
        write_json(root / "pmix-policy.json", policy)

    def attempt(revision):
        child = dict(env, PMIX_COMMIT=revision, PMIX_RFM_REPORT_FILE=str(prefix / "run-report.json"))
        try:
            code = execute(["bash", "ci/run_exact_pmix_commit.sh"], child)
        except subprocess.CalledProcessError as error:
            code = error.returncode
        if code == 0 and any(outcome != "passed" for outcome in runtime_outcomes(root).values()):
            print("OpenPMIx/PRRTE pair lacks all 11 passing runtime checks", file=sys.stderr)
            code = 1
        policy["attempts"].append(dict(pmix_commit=revision, exit_code=code))
        save()
        return code

    save()
    status = attempt(pinned)
    if status != 0 and candidate and candidate != pinned and pmix_incompatible(prefix):
        # No runtime jobs were launched after the failed build. Preserve the
        # original tree and reuse the canonical prefix for the second attempt.
        prefix.rename(root / "pmix-pinned-attempt")
        policy["fallback_attempted"] = True
        save()
        print("Retrying PRRTE {} with OpenPMIx {} after dependency incompatibility".format(
            env["PRRTE_COMMIT"], candidate), flush=True)
        status = attempt(candidate)
    return status, policy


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
        pinned = checkpoint["pmix_commit"]
        result = dict(pmix_commit=pinned, suite_commit=suite, previous=previous,
                      upstream_head=head, discovered=len(commits), status="up_to_date")
        if not commits:
            write_json(result_file, result)
            print("No new PRRTE commits after " + previous, flush=True)
            return 0

        target = commits[0]
        result.update(status="running", prrte_commit=target)
        write_json(result_file, result)
        print("Testing PRRTE {} with OpenPMIx {} ({} pending)".format(
            target, pinned, len(commits)), flush=True)
        status, policy = test_pair(dict(env, PRRTE_COMMIT=target, PRRTE_BRANCH="master"),
                                   pinned, resolve_pmix_master(), execute)
        actual = policy["attempts"][-1]["pmix_commit"]
        if status == 0:
            write_json(state, dict(schema_version=1, pmix_commit=actual, prrte_commit=target,
                                   suite_commit=suite, job_id=env["CI_JOB_ID"]))
            fsync_directory(state.parent)
        result.update(status="passed" if status == 0 else "failed", exit_code=status,
                      pmix_commit=actual, pmix_policy=policy)
        write_json(result_file, result)
        return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(run(os.environ))
