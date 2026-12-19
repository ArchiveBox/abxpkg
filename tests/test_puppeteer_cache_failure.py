"""Only explicit incomplete-cache diagnostics may discard a browser download."""

import pytest
import subprocess
import sys
import textwrap

from abxpkg import PuppeteerProvider


@pytest.mark.parametrize(
    "reason",
    [
        "Installing system dependencies requires root privileges",
        "apt-get satisfy failed with exit code 100",
    ],
)
def test_dependency_failure_preserves_browser_cache(tmp_path, reason):
    provider = PuppeteerProvider(install_root=tmp_path)
    build = tmp_path / "cache" / "chrome" / "linux-157.0.8103.38"
    build.mkdir(parents=True)
    receipt = build / "download.receipt"
    receipt.write_text("completed browser download\n")
    output = (
        f"All providers failed for chrome 157.0.8103.38:\n  - DefaultProvider: {reason}"
    )

    assert not provider._cleanup_partial_browser_cache(output, "chrome")
    assert receipt.read_text() == "completed browser download\n"


def test_explicit_missing_executable_discards_incomplete_cache(tmp_path):
    provider = PuppeteerProvider(install_root=tmp_path)
    build = tmp_path / "cache" / "chrome" / "linux-157.0.8103.38"
    build.mkdir(parents=True)
    (build / "interrupted-download").write_bytes(b"partial download")
    output = f"The browser folder ({build}) exists but the executable is missing"

    assert provider._cleanup_partial_browser_cache(output, "chrome")
    assert not build.exists()


@pytest.mark.parametrize(
    ("interruption", "phase"),
    [("signal", "download"), ("timeout", "download"), ("signal", "extract")],
)
def test_interrupted_download_preserves_installed_browser(
    tmp_path,
    interruption,
    phase,
):
    # Interrupt the real installer once it has opened its actual download file.
    # A separate process keeps the intentional SIGINT out of pytest's handler.
    script = textwrap.dedent("""
        import os
        import hashlib
        import signal
        import subprocess
        import threading
        from pathlib import Path
        from abxpkg import PuppeteerProvider

        root = Path(__import__('sys').argv[1])
        interruption = __import__('sys').argv[2]
        phase = __import__('sys').argv[3]
        provider = PuppeteerProvider(install_root=root, min_release_age=0,
                                     postinstall_scripts=True)
        def configured(version):
            return provider.get_provider_with_overrides(overrides={
                'chromedriver': {'install_args': [f'chromedriver@{version}']},
            })
        installed = configured('156.0.8078.47').install('chromedriver')
        assert installed and installed.loaded_abspath
        binary = installed.loaded_abspath.resolve()
        def digest(path):
            with path.open('rb') as stream:
                return hashlib.file_digest(stream, 'sha256').hexdigest()
        before = digest(binary)
        cache = root / 'cache' / 'chromedriver'
        previous = set(cache.iterdir())
        interrupted = threading.Event()
        finished = threading.Event()
        installer_pids = []
        def interrupt_download():
            installer = None
            while not finished.wait(0.001):
                if installer is None:
                    processes = subprocess.check_output(
                        # Ignore terminal/COLUMNS width: long runner cache
                        # paths must not truncate the real install arguments.
                        ['ps', '-ww', '-axo', 'pid=,ppid=,command='], text=True,
                    )
                    for line in processes.splitlines():
                        pid, parent, command = line.strip().split(None, 2)
                        # A child can still display this Python -c script
                        # between fork and exec; its source also names the
                        # target version, but it is not yet the installer.
                        if (int(parent) == os.getpid() and ' -c ' not in command
                                and ' install ' in command
                                and 'chromedriver@157.0.8103.38' in command):
                            installer = int(pid)
                    continue
                created = set(cache.iterdir()) - previous
                # Current Puppeteer keeps the zip and extracted directory
                # inside .install-tmp-* until the completed build is published.
                # Observe the requested phase, not just staging-dir creation.
                ready = (any(p.suffix == '.zip' or
                             (p.is_dir() and any(p.glob('*.zip')))
                             for p in created) if phase == 'download'
                         else any((p / 'extracted').is_dir()
                                  if p.name.startswith('.install-tmp-')
                                  else p.is_dir() for p in created))
                if ready:
                    # Freeze the actual installer while its real download is
                    # incomplete, so a fast connection cannot finish extraction
                    # during Popen's KeyboardInterrupt grace period.
                    os.killpg(os.getpgid(installer), signal.SIGSTOP)
                    installer_pids.append(installer)
                    interrupted.set()
                    if interruption == 'signal':
                        os.kill(os.getpid(), signal.SIGINT)
                    return
        observer = threading.Thread(target=interrupt_download)
        observer.start()
        try:
            try:
                target = configured('157.0.8103.38')
                if interruption == 'timeout':
                    # Allow the real installer to reach the download before
                    # the observer freezes it; two seconds expired during
                    # startup on CI, bypassing the partial-download check.
                    target.install_timeout = 4
                target.install('chromedriver')
            except (KeyboardInterrupt, subprocess.TimeoutExpired) as error:
                expected = KeyboardInterrupt if interruption == 'signal' else subprocess.TimeoutExpired
                assert isinstance(error, expected), error
            else:
                raise AssertionError('Real browser download was not interrupted')
        finally:
            finished.set()
            observer.join()
        assert interrupted.is_set()
        for pid in installer_pids:
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise AssertionError(f'Interrupted installer group {pid} is still running')
        assert digest(binary) == before
        assert set(cache.iterdir()) == previous, list(cache.iterdir())
        assert '156.0.8078.47' in installed.exec(cmd=['--version']).stdout
        recovered = configured('157.0.8103.38').install('chromedriver')
        assert recovered and recovered.loaded_abspath
        assert '157.0.8103.38' in recovered.exec(cmd=['--version']).stdout
        assert digest(binary) == before
    """)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(tmp_path / "puppeteer"),
            interruption,
            phase,
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
