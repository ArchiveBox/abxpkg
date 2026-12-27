import os
import shutil
from pathlib import Path

from abxpkg import EnvProvider
from abxpkg.config import _fingerprints_match, _realpath


def test_fingerprints_survive_subsecond_timestamp_loss(tmp_path):
    path = tmp_path / "metadata.py"
    shutil.copyfile(__file__, path)
    timestamp = 1_700_000_000_987_654_321
    os.utime(path, ns=(timestamp, timestamp))
    provider = EnvProvider()
    before = provider._fingerprint_paths([path])
    rounded = timestamp // 1_000_000_000 * 1_000_000_000
    os.utime(path, ns=(rounded, rounded))
    after = provider._fingerprint_paths([path])
    assert before[0]["mtime_ns"] == timestamp
    assert after[0]["mtime_ns"] == rounded
    assert _fingerprints_match(before, after)
    assert _fingerprints_match(before)
    assert not _fingerprints_match(before, exact_timestamps=True)


def test_fingerprints_deduplicate_aliases_and_recheck_symlinks(tmp_path):
    path = tmp_path / "metadata.py"
    shutil.copyfile(__file__, path)
    alias = tmp_path / "alias.py"
    alias.symlink_to(path)
    provider = EnvProvider()
    before = provider._fingerprint_paths([path, alias, path])
    assert len(before) == 1
    assert _fingerprints_match(before, exact_timestamps=True)

    # Resolution memoization is limited to one read: replacing a cached path
    # with a symlink must invalidate even when the file metadata is identical.
    moved = tmp_path / "moved.py"
    shutil.copy2(path, moved)
    path.unlink()
    path.symlink_to(moved)
    assert not _fingerprints_match(before, exact_timestamps=True)


def test_fingerprints_still_reject_timestamp_size_and_mode_changes(tmp_path):
    path = tmp_path / "metadata.py"
    shutil.copyfile(Path(__file__), path)
    provider = EnvProvider()
    before = provider._fingerprint_paths([path])
    original = path.stat()
    later = original.st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(later, later))
    assert not _fingerprints_match(before)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    path.chmod(original.st_mode ^ 0o100)
    assert not _fingerprints_match(before)
    path.chmod(original.st_mode)
    with path.open("ab") as output:
        output.write(b"\n")
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert not _fingerprints_match(before)


def test_resolution_memo_preserves_symlink_parent_semantics(tmp_path):
    actual = tmp_path / "actual"
    (actual / "nested").mkdir(parents=True)
    shutil.copyfile(__file__, actual / "metadata.py")
    alias = tmp_path / "alias"
    alias.symlink_to(actual / "nested", target_is_directory=True)
    path = str(alias / ".." / "metadata.py")
    assert _realpath(path, {}) == os.path.realpath(path)
    assert _realpath(path, {}) == str((actual / "metadata.py").resolve())


def test_same_second_changes_invalidate_precise_fingerprints(tmp_path):
    path = tmp_path / "metadata.py"
    shutil.copyfile(__file__, path)
    first = 1_700_000_000_123_456_789
    os.utime(path, ns=(first, first))
    provider = EnvProvider()
    before = provider._fingerprint_paths([path])
    later = first + 200_000_000
    os.utime(path, ns=(later, later))
    assert not _fingerprints_match(before)
    assert not _fingerprints_match(before, provider._fingerprint_paths([path]))
