"""Exercise discovery against the real test files and runner declarations."""

import json
import os
import subprocess
import unittest
from pathlib import Path


class MatrixTests(unittest.TestCase):
    def test_linux_coverage_and_scheduled_mac_assignments(self):
        root = Path(__file__).resolve().parents[1]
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
            for online_runners in (0, 1, 4, 6, 12, 100):
                with self.subTest(platform=platform, online_runners=online_runners):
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
                    self.assertEqual(
                        {entry["os"] for entry in matrix},
                        {"ubuntu-26.04" if platform == "linux" else "macOS-15"},
                    )
                    self.assertEqual(
                        {entry["python_version"] for entry in matrix},
                        {"3.12", "3.13", "3.14"},
                    )
                    local = {entry["path"] for entry in matrix if entry["local"]}
                    self.assertEqual(
                        local,
                        eligible if platform == "linux" and online_runners else set(),
                    )


if __name__ == "__main__":
    unittest.main()
