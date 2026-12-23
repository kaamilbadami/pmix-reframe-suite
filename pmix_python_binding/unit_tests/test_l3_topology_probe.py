"""Exercise the actual L3 probe shell command without a PMIx installation."""

import ast
import os
from pathlib import Path
import shlex
import socket
import subprocess
import tempfile
import unittest


WORKLOAD = (
    Path(__file__).resolve().parents[1]
    / "workloads"
    / "spawn_mapping_ppr_l3cache_test.py"
)


def topology_command(proof_dir, cpu_dir):
    # Extract only the shell command expression; importing the workload
    # would initialize a real PMIx tool and execute the regression.
    tree = ast.parse(WORKLOAD.read_text(encoding="utf-8"))
    assignments = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "topology_command"
                for target in node.targets)
    ]
    if len(assignments) != 1:
        raise AssertionError("expected exactly one topology command")
    expression = ast.Expression(assignments[0].value)
    command = eval(
        compile(expression, str(WORKLOAD), "eval"),
        {"__builtins__": {}, "proof_directory_shell": shlex.quote(str(proof_dir))},
    )
    return command.replace(
        "/sys/devices/system/cpu", shlex.quote(str(cpu_dir))
    )


class TopologyProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.proof = self.root / "proof with spaces"
        self.proof.mkdir()
        self.cpu = self.root / "cpu"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        # Any remaining cat subprocess makes the probe fail.
        cat = self.bin / "cat"
        cat.write_text("#!/bin/sh\nexit 97\n", encoding="utf-8")
        cat.chmod(0o755)
        for cpu in range(32):
            for index, level in ((0, 1), (1, 2), (3, 3)):
                cache = self.cpu / f"cpu{cpu}" / "cache" / f"index{index}"
                cache.mkdir(parents=True)
                (cache / "level").write_text(f"{level}\n", encoding="utf-8")
                if level == 3:
                    domain = cpu // 8
                    (cache / "id").write_text(f"{domain}\n", encoding="utf-8")
                    (cache / "shared_cpu_list").write_text(
                        f"{domain * 8}-{domain * 8 + 7}\n", encoding="utf-8"
                    )

    def run_probe(self):
        env = dict(os.environ, PMIX_RANK="0")
        env.pop("BASH_ENV", None)
        env["PATH"] = str(self.bin) + os.pathsep + env["PATH"]
        return subprocess.run(
            ["/bin/bash", "-c", topology_command(self.proof, self.cpu)],
            cwd=str(self.proof), env=env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, universal_newlines=True, timeout=10,
        )

    def test_complete_deduplicated_proof_and_sampled_progress(self):
        result = self.run_probe()
        self.assertEqual(result.returncode, 0, result.stderr)
        files = list(self.proof.glob("topology_*_l3"))
        self.assertEqual(len(files), 1)
        host = socket.gethostname().split(".")[0]
        self.assertEqual(
            set(files[0].read_text().splitlines()),
            {f"{host}|{i}|{8*i}-{8*i+7}" for i in range(4)},
        )
        progress = next(self.proof.glob("*.progress")).read_text()
        self.assertIn("cache-scan-and-sort-finished", progress)
        self.assertIn("proof-rename-start", progress)
        self.assertEqual(progress.count("cache-scan-progress"), 7)
        self.assertFalse(list(self.proof.glob("topology_*_l3.tmp")))

    def test_failed_cache_read_never_publishes_partial_proof(self):
        (self.cpu / "cpu10/cache/index3/id").unlink()
        result = self.run_probe()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(list(self.proof.glob("topology_*_l3")))
        progress = next(self.proof.glob("*.progress")).read_text()
        self.assertIn("read-error", progress)
        self.assertIn("cpu10/cache/index3/id", progress)
        status = next(self.proof.glob("*.status")).read_text()
        self.assertIn("exit_status=1", status)
        self.assertIn("final_exists=no", status)


if __name__ == "__main__":
    unittest.main()
