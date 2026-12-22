#!/usr/bin/env python3
"""Generate an ordered PRRTE batch and apply only its verified passing prefix."""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import sys

from apply_reconciled_pmix_state import ValidationError, fsync_directory, locked_state, read_regular_file
from collect_pmix_child_results import atomic_write
from run_scheduled_prrte import SHA, STATE, discover, read_checkpoint, resolve_pmix_master, test_pair, write_json

SETUP = """set -euo pipefail
module load miniforge3/23.11.0-0
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1
"""


def generate(output, suite):
    if not SHA.fullmatch(suite):
        raise ValueError("invalid suite revision")
    output.mkdir()
    with locked_state(STATE):
        baseline = read_checkpoint(STATE)
    head, commits = discover(output / "discovery.git", baseline["prrte_commit"])
    candidate = resolve_pmix_master() if commits else None
    manifest = dict(baseline=baseline, suite=suite, head=head, commits=commits,
                    pmix_candidate=candidate)
    pipeline = render(manifest)
    write_json(output / "manifest.json", manifest)
    write_json(output / "pipeline.yml", pipeline)
    print("Discovered {} PRRTE commits after {}".format(len(commits), baseline["prrte_commit"]))


def render(manifest):
    suite = manifest["suite"]
    pinned = manifest["baseline"]["pmix_commit"]
    candidate = manifest.get("pmix_candidate") or pinned
    pipeline = {
        "stages": ["test", "apply"],
        "include": [{"project": "ci/resources/templates", "ref": "main", "file": ["/runners.yml"]}],
        "variables": {"OLCF_SERVICE_ACCOUNT": "gen243_auser", "FF_GIT_URLS_WITHOUT_TOKENS": "1"},
    }
    jobs = []
    for sha in manifest["commits"]:
        name = "prrte-" + sha
        jobs.append(name)
        pipeline[name] = {
            "stage": "test", "extends": ".frontier-shell-runner", "timeout": "2h",
            "resource_group": "pmix-python-suite-frontier",
            "variables": {"RUNNER_SCRIPT_TIMEOUT": "1h50m", "RUNNER_AFTER_SCRIPT_TIMEOUT": "5m"},
            "script": [SETUP + "python3 ci/prrte_batch.py test " + " ".join((sha, suite, pinned, candidate))],
            "after_script": ["python3 ci/cleanup_pmix_slurm_jobs.py"],
            "artifacts": {"when": "always", "expire_in": "14 days", "paths": [
                "ci-prrte-results/" + sha + ".json",
                ".ci-work/$CI_JOB_ID/reframe/run-report.json",
                ".ci-work/$CI_JOB_ID/reframe/run-console.log",
                ".ci-work/$CI_JOB_ID/reframe/stage/**/rfm_build.*",
                ".ci-work/$CI_JOB_ID/reframe/stage/**/rfm_job.*",
                ".ci-work/$CI_JOB_ID/reframe/stage/**/prrte-source.env",
                ".ci-work/$CI_JOB_ID/pmix-policy.json",
                ".ci-work/$CI_JOB_ID/pmix-pinned-attempt/run-report.json",
                ".ci-work/$CI_JOB_ID/pmix-pinned-attempt/run-console.log",
                ".ci-work/$CI_JOB_ID/pmix-pinned-attempt/stage/**/rfm_build.*",
                "ci-results/slurm-cleanup-$CI_JOB_ID.json",
            ]},
        }
    payload = shlex.quote(json.dumps(manifest, separators=(",", ":")))
    pipeline["apply-prrte-checkpoint"] = {
        "stage": "apply", "extends": ".frontier-shell-runner", "when": "always",
        "dependencies": jobs,
        "script": ["python3 ci/prrte_batch.py apply " + payload],
        "artifacts": {"when": "always", "expire_in": "14 days", "paths": ["prrte-batch-summary.json", "latest-summary.txt"]},
    }
    return pipeline


def test_commit(sha, suite, pinned, candidate):
    env = os.environ
    if not SHA.fullmatch(sha) or not SHA.fullmatch(suite) or env["CI_COMMIT_SHA"] != suite:
        raise ValueError("invalid PRRTE test identity")
    output = Path("ci-prrte-results")
    output.mkdir(exist_ok=True)
    record = output / (sha + ".json")
    if record.exists():
        record.unlink()
    root = Path(env["CI_PROJECT_DIR"]) / ".ci-work" / env["CI_JOB_ID"]
    prefix = root / "reframe"
    root.mkdir(parents=True)
    check_env = dict(env, PMIX_JOB_ROOT=str(root), PMIX_RFM_PREFIX=str(prefix),
                     PMIX_RFM_REPORT_FILE=str(prefix / "run-report.json"),
                     PRRTE_COMMIT=sha, PRRTE_BRANCH="master")
    code, policy = test_pair(check_env, pinned, candidate)
    actual = policy["attempts"][-1]["pmix_commit"]
    write_json(record, dict(prrte_commit=sha, pmix_commit=actual, suite_commit=suite,
                            job_id=env["CI_JOB_ID"], pipeline_id=env["CI_PIPELINE_ID"],
                            exit_code=code, pmix_policy=policy))
    return code if code >= 0 else 128 - code


def publish_report(summary, report, pipeline_url):
    results = report["results"]
    counts = {status: sum(item["status"] == status for item in results)
              for status in ("passed", "failed", "incomplete")}
    labels = {"up_to_date": "No new commits to test.",
              "passed": "All tested commits passed",
              "blocked": "Blocked",
              "stale": "Checkpoint changed after discovery"}
    lines = ["PRRTE testing status", "", "Result: " + labels[report["status"]]]
    if results:
        lines.append("Commits: {passed} passed / {failed} failed / {incomplete} incomplete".format(**counts))
    else:
        lines += ["", "No tests ran during this check."]
    if pipeline_url:
        lines.append("Pipeline: " + pipeline_url)
    if report["blocker"]:
        lines.append("First blocker: " + report["blocker"])
    if report.get("previous_pmix_commit") != report["pmix_commit"]:
        lines.append("OpenPMIx pin advanced from " + report["previous_pmix_commit"])
    lines += ["", "Last known good commit:", report["checkpoint"],
              "OpenPMIx pin: " + report["pmix_commit"]]
    affected = [item for item in results if item["status"] != "passed"]
    if affected:
        lines += ["", "Failed or incomplete commits"]
        lines += ["{}: {}{}".format(item["prrte_commit"], item["status"],
                                   " (" + item["reason"] + ")" if item.get("reason") else "")
                  for item in affected]
    write_json(summary, report)
    atomic_write(summary.with_name("latest-summary.txt"), ("\n".join(lines) + "\n").encode())


def apply(manifest, env, state=STATE, results=Path("ci-prrte-results"),
          summary=Path("prrte-batch-summary.json")):
    suite = manifest["suite"]
    if suite != env["CI_COMMIT_SHA"] or not SHA.fullmatch(suite):
        raise ValueError("PRRTE apply suite does not match discovery")
    baseline = manifest["baseline"]
    pinned = baseline["pmix_commit"]
    candidate = manifest.get("pmix_candidate") or pinned
    if not SHA.fullmatch(pinned) or not SHA.fullmatch(candidate):
        raise ValueError("invalid manifest OpenPMIx revisions")
    proposed = baseline
    statuses = []
    blocker = None
    for sha in manifest["commits"]:
        if not SHA.fullmatch(sha):
            raise ValueError("invalid PRRTE commit in manifest")
        try:
            record = json.loads(read_regular_file(results / (sha + ".json")).decode())
            valid = (
                isinstance(record, dict) and record.get("prrte_commit") == sha
                and record.get("pmix_commit") in (pinned, candidate) and record.get("suite_commit") == suite
                and record.get("pipeline_id") == env["CI_PIPELINE_ID"]
                and re.fullmatch(r"[1-9][0-9]*", str(record.get("job_id")))
                and type(record.get("exit_code")) is int
            )
            if valid and record["pmix_commit"] != pinned:
                policy = record.get("pmix_policy", {})
                attempts = policy.get("attempts", [])
                valid = (policy.get("pinned") == pinned and policy.get("candidate") == candidate
                         and policy.get("fallback_attempted") is True and len(attempts) == 2
                         and attempts[0].get("pmix_commit") == pinned
                         and type(attempts[0].get("exit_code")) is int and attempts[0]["exit_code"] != 0
                         and attempts[1] == dict(pmix_commit=candidate, exit_code=record["exit_code"]))
        except (OSError, ValidationError, ValueError, TypeError, AttributeError, KeyError):
            valid = False
        status = ("passed" if record["exit_code"] == 0 else "failed") if valid else "incomplete"
        item = dict(prrte_commit=sha, status=status, pmix_commit=record["pmix_commit"] if valid else None)
        if (blocker is None and status == "passed" and proposed["pmix_commit"] != pinned
                and record["pmix_commit"] == pinned):
            status = "incomplete"
            item.update(status=status, reason="retest with the newly validated OpenPMIx pin")
        statuses.append(item)
        if blocker is None:
            if status == "passed":
                proposed = dict(schema_version=1, pmix_commit=record["pmix_commit"], prrte_commit=sha,
                                suite_commit=suite, job_id=record["job_id"])
            else:
                blocker = sha
    report = dict(pmix_commit=proposed["pmix_commit"], previous_pmix_commit=pinned,
                  pmix_candidate=candidate, suite_commit=suite, upstream_head=manifest["head"],
                  previous=baseline["prrte_commit"], blocker=blocker, results=statuses,
                  checkpoint=proposed["prrte_commit"])
    with locked_state(state):
        current = read_checkpoint(state)
        if current != baseline:
            report.update(status="stale", checkpoint=current["prrte_commit"], pmix_commit=current["pmix_commit"])
            publish_report(summary, report, env.get("CI_PIPELINE_URL"))
            print("PRRTE checkpoint changed after discovery", file=sys.stderr)
            return 1
        if proposed != baseline:
            write_json(state, proposed)
            fsync_directory(state.parent)
    report["status"] = "blocked" if blocker else "passed" if statuses else "up_to_date"
    publish_report(summary, report, env.get("CI_PIPELINE_URL"))
    print(json.dumps(report, indent=2))
    return int(blocker is not None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("generate", "test", "apply"))
    parser.add_argument("value")
    parser.add_argument("suite", nargs="?")
    parser.add_argument("pinned", nargs="?")
    parser.add_argument("candidate", nargs="?")
    args = parser.parse_args()
    if args.action == "generate":
        generate(Path(args.value), os.environ["CI_COMMIT_SHA"])
        return 0
    if args.action == "test":
        return test_commit(args.value, args.suite, args.pinned, args.candidate)
    return apply(json.loads(args.value), os.environ)


if __name__ == "__main__":
    sys.exit(main())
