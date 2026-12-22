#!/usr/bin/env python3
"""Generate an ordered PRRTE batch and apply only its verified passing prefix."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

from apply_reconciled_pmix_state import ValidationError, fsync_directory, locked_state, read_regular_file
from collect_pmix_child_results import atomic_write
from pmix_batch_summary import valid_tested_batch
from pmix_result_summary import age_text, counts, eastern_time, parse_timestamp, runtime_outcomes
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
    epoch = subprocess.check_output(
        ["git", "-C", str(output / "discovery.git"), "show", "-s", "--format=%ct", head],
        universal_newlines=True, timeout=60).strip()
    head_time = datetime.fromtimestamp(int(epoch), timezone.utc).isoformat()
    manifest = dict(baseline=baseline, suite=suite, head=head, commits=commits,
                    pmix_candidate=candidate, upstream_committed_at=head_time)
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
                            exit_code=code, pmix_policy=policy,
                            checks=counts(runtime_outcomes(root)),
                            finished_at=datetime.now(timezone.utc).isoformat()))
    return code if code >= 0 else 128 - code


def count_label(values, count):
    if values["passed"] == count and not values["failed"] and not values["incomplete"]:
        return "{} commit{} passed".format(count, "" if count == 1 else "s")
    return "{passed} passed / {failed} failed / {incomplete} incomplete".format(**values)


def commit_counts(results):
    return {status: sum(item["status"] == status for item in results)
            for status in ("passed", "failed", "incomplete")}


def save_latest_batch(state, report, env):
    """Called under the checkpoint lock; retain the newest tested batch."""
    path = state.with_suffix(".last-tested-batch.json")
    tested = [item for item in report["results"] if item["runtime_observed"]]
    previous = None
    if path.exists():
        try:
            previous = json.loads(read_regular_file(path).decode())
            values = previous.get("commit_counts", {}) if isinstance(previous, dict) else {}
            if not (valid_tested_batch(previous) and isinstance(values, dict)
                    and all(type(values.get(key)) is int and values[key] >= 0
                            for key in ("passed", "failed", "incomplete"))
                    and sum(values[key] for key in ("passed", "failed", "incomplete")) == previous["commits_tested"]):
                raise ValueError("invalid saved PRRTE latest-tested-batch metadata")
        except (OSError, ValidationError, ValueError, TypeError):
            print("warning: PRRTE latest-tested-batch metadata unavailable", file=sys.stderr)
            previous = None
    if not tested:
        return previous
    times = [parse_timestamp(item["finished_at"]) for item in tested]
    times = [value for value in times if value is not None]
    candidate = dict(schema_version=1, pipeline_id=int(env["CI_PIPELINE_ID"]),
                     pipeline_url=env.get("CI_PIPELINE_URL"), commits_tested=len(tested),
                     finished_at=max(times).isoformat() if times else None,
                     commit_counts=commit_counts(tested))
    if not valid_tested_batch(candidate):
        return previous
    if previous and previous["pipeline_id"] > candidate["pipeline_id"]:
        return previous
    write_json(path, candidate)
    return candidate


def publish_report(summary, report, env, state):
    # Checkpoint mtime records the last atomic write, including legacy checkpoints.
    now = datetime.now(timezone.utc)
    good_time = datetime.fromtimestamp(state.stat().st_mtime, timezone.utc) if state.exists() else None
    good_age = (now - good_time).total_seconds() if good_time is not None else None
    good_at = good_time.isoformat() if good_time is not None else None
    tested_batch = save_latest_batch(state, report, env)
    pipeline_url = env.get("CI_PIPELINE_URL")
    results = report["results"]
    totals = commit_counts(results)
    report.update(generated_at=now.isoformat(), last_known_good_recorded_at=good_at,
                  last_known_good_age_seconds=good_age, latest_tested_batch=tested_batch,
                  commit_counts=totals, pipeline_url=pipeline_url)
    labels = {"up_to_date": "No new commits to test.",
              "passed": "All tested commits passed",
              "blocked": "Blocked",
              "stale": "Checkpoint changed after discovery"}
    result_label = labels[report["status"]]
    if report["status"] == "passed":
        result_label = count_label(totals, len(results))
        if len(results) > 1:
            result_label = "All " + result_label
    elif report["status"] == "up_to_date" and report["upstream_head"] == report["checkpoint"]:
        head_time = report.get("upstream_committed_at")
        if parse_timestamp(head_time) is not None:
            result_label = "No new commits to test since {}.".format(eastern_time(head_time))
    lines = ["PRRTE testing status", "", "Result: " + result_label]
    if results:
        if totals["failed"] or totals["incomplete"]:
            lines.append("Commits: " + count_label(totals, len(results)))
        times = [parse_timestamp(item["finished_at"]) for item in results]
        times = [value for value in times if value is not None]
        label = "Tests finished" if any(item["runtime_observed"] for item in results) else "Attempt finished"
        lines.append("{}: {}".format(label, eastern_time(max(times).isoformat() if times else None)))
        if pipeline_url:
            lines.append("Pipeline: " + pipeline_url)
    else:
        lines += ["", "No tests ran during this check."]
    if report["blocker"]:
        lines.append("First blocker: " + report["blocker"])
    if tested_batch and (not results or tested_batch["pipeline_url"] != pipeline_url):
        lines += ["", "Most recent tested batch: " + count_label(
            tested_batch["commit_counts"], tested_batch["commits_tested"]),
            "Tests finished: " + eastern_time(tested_batch.get("finished_at")),
            "Pipeline: " + tested_batch["pipeline_url"]]
    elif not tested_batch and not results:
        lines += ["", "Most recent tested batch: Not recorded yet."]
    recorded = eastern_time(good_at)
    if good_age is not None:
        recorded += " ({})".format(age_text(good_age))
    lines += ["", "Last known good commit:", report["checkpoint"],
              "Checkpoint saved: " + recorded, "OpenPMIx pin: " + report["pmix_commit"]]
    if report["status"] != "stale" and report["previous_pmix_commit"] != report["pmix_commit"]:
        lines.append("OpenPMIx pin advanced from " + report["previous_pmix_commit"])
    affected = [item for item in results if item["status"] != "passed"]
    if affected:
        lines += ["", "Failed or incomplete commits"]
        lines += ["{}: {}{}".format(item["prrte_commit"], item["status"],
                                   " (" + item["reason"] + ")" if item.get("reason") else "")
                  for item in affected]
    lines += ["", "Report generated: " + eastern_time(now.isoformat())]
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
        checks = record.get("checks") if valid else None
        observed = valid and (record["exit_code"] == 0 or (
            isinstance(checks, dict) and all(type(checks.get(key)) is int and checks[key] >= 0
                                            for key in ("passed", "failed", "incomplete"))
            and sum(checks[key] for key in ("passed", "failed", "incomplete")) == 11 and checks["passed"] + checks["failed"] > 0))
        item = dict(prrte_commit=sha, status=status, pmix_commit=record["pmix_commit"] if valid else None,
                    finished_at=record.get("finished_at") if valid else None,
                    runtime_observed=bool(observed))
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
                  upstream_committed_at=manifest.get("upstream_committed_at"),
                  previous=baseline["prrte_commit"], blocker=blocker, results=statuses,
                  checkpoint=proposed["prrte_commit"])
    with locked_state(state):
        current = read_checkpoint(state)
        if current != baseline:
            report.update(status="stale", checkpoint=current["prrte_commit"], pmix_commit=current["pmix_commit"])
            publish_report(summary, report, env, state)
            print("PRRTE checkpoint changed after discovery", file=sys.stderr)
            return 1
        if proposed != baseline:
            write_json(state, proposed)
            fsync_directory(state.parent)
        report["status"] = "blocked" if blocker else "passed" if statuses else "up_to_date"
        publish_report(summary, report, env, state)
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
