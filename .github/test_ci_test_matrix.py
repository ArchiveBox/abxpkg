"""Exercise discovery against the real test files and runner declarations."""

import json
import os
import subprocess
import unittest
from pathlib import Path


class MatrixTests(unittest.TestCase):
    def test_linux_job_budget_and_scheduled_mac_assignments(self):
        root = Path(__file__).resolve().parents[1]
        durations = json.loads(
            Path(__file__).with_name("ci_test_durations.json").read_text(),
        )
        files = sorted(root.glob("tests/test_*.py"))
        ordinary = [
            path
            for path in files
            if not any(
                marker in path.read_text()
                for marker in (
                    "@pytest.mark.root_required",
                    "@pytest.mark.docker_required",
                )
            )
        ]
        previous_mac = {str(path.relative_to(root)) for path in ordinary[1::2]}
        eligible = {
            str(path.relative_to(root))
            for path in ordinary
            if "# ci-runner: hosted" not in path.read_text().splitlines()[:5]
        }
        for platform in ("linux", "macos"):
            for online_runners, budget in (
                (0, 0),
                (1, 0),
                (4, 4),
                (6, 12),
                (12, 24),
                (100, 100),
            ):
                with self.subTest(
                    platform=platform,
                    online_runners=online_runners,
                    budget=budget,
                ):
                    result = subprocess.run(
                        [
                            "uv",
                            "run",
                            "--no-project",
                            "python",
                            ".github/ci_test_matrix.py",
                        ],
                        cwd=root,
                        env={
                            **os.environ,
                            "CI_TEST_PLATFORM": platform,
                            "LOCAL_CI_ONLINE_RUNNERS": str(online_runners),
                            "UGNAS_CI_MAX_JOBS": str(budget),
                        },
                        text=True,
                        capture_output=True,
                        check=True,
                    )
                    matrix = json.loads(result.stdout.removeprefix("tests="))
                    paths = [entry["path"] for entry in matrix]
                    expected = (
                        {str(path.relative_to(root)) for path in files}
                        if platform == "linux"
                        else previous_mac
                    )
                    self.assertEqual(set(paths), expected)
                    self.assertEqual(len(paths), len(expected))
                    seconds = [durations.get(path, 60) for path in paths]
                    self.assertEqual(seconds, sorted(seconds, reverse=True))
                    self.assertEqual(
                        {entry["os"] for entry in matrix},
                        {"ubuntu-26.04" if platform == "linux" else "macOS-15"},
                    )
                    self.assertEqual(
                        {entry["python_version"] for entry in matrix},
                        {"3.12", "3.13", "3.14"},
                    )
                    # A full budget must still include every eligible file.
                    # With a smaller budget the long files run on hosted CPUs.
                    local = [
                        entry["path"] for entry in reversed(matrix) if entry["local"]
                    ]
                    candidates = [path for path in reversed(paths) if path in eligible]
                    self.assertEqual(
                        local,
                        candidates[:budget]
                        if platform == "linux" and online_runners
                        else [],
                    )


if __name__ == "__main__":
    unittest.main()
