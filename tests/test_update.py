import subprocess

import pytest

import yap


def git(cwd, *args):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A local clone tracking a bare 'origin' with one release on each channel."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    work = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    git(work, "config", "user.email", "t@t")
    git(work, "config", "user.name", "t")
    git(work, "remote", "add", "origin", str(remote))
    (work / "f.txt").write_text("one\n")
    # A stub install.sh so apply_update's dep-sync step is exercised harmlessly.
    (work / "install.sh").write_text("#!/bin/bash\nexit 0\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "c1")
    git(work, "branch", "-m", "main")
    git(work, "push", "-qu", "origin", "main")
    git(work, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
    git(work, "tag", "bark", "v0.1.0^{commit}")
    git(work, "tag", "growl", "v0.1.0^{commit}")
    git(work, "push", "-q", "origin", "v0.1.0", "bark", "growl")
    monkeypatch.setattr(yap, "REPO_ROOT", work)
    return work


def release(repo, version):
    """New commit on origin/main + move growl there."""
    (repo / "f.txt").write_text(f"content for {version}\n")
    git(repo, "commit", "-qam", version)
    git(repo, "tag", "-a", version, "-m", version)
    git(repo, "tag", "-f", "growl", f"{version}^{{commit}}")
    git(repo, "push", "-q", "origin", "main", version)
    git(repo, "push", "-qf", "origin", "growl")
    # Local clone stays one release behind: rewind the working tree.
    git(repo, "reset", "-q", "--hard", "v0.1.0^{commit}")
    git(repo, "tag", "-d", version)
    git(repo, "tag", "-f", "growl", "v0.1.0^{commit}")


def test_up_to_date(repo):
    chk = yap.check_for_updates("bark")
    assert chk["status"] == "up_to_date"
    assert chk["version"] == "v0.1.0"


def test_update_available_with_behind_count(repo):
    release(repo, "v0.1.1")
    chk = yap.check_for_updates("growl")
    assert chk["status"] == "update_available"
    assert chk["version"] == "v0.1.1"
    assert chk["behind"] == 1
    # channels resolve independently
    assert yap.check_for_updates("bark")["status"] == "up_to_date"


def test_dirty_refused(repo):
    (repo / "f.txt").write_text("edited\n")
    assert yap.check_for_updates("bark")["status"] == "dirty"


def test_off_main_refused(repo):
    git(repo, "checkout", "-qb", "feature")
    assert yap.check_for_updates("bark")["status"] == "not_on_main"


def test_missing_channel_tag(repo):
    git(repo, "tag", "-d", "bark")
    git(repo, "push", "-q", "origin", ":refs/tags/bark")
    chk = yap.check_for_updates("bark")
    assert chk["status"] == "check_failed"
    assert "cut a release" in chk["error"]


def test_apply_update_lands_on_target(repo):
    release(repo, "v0.1.1")
    chk = yap.check_for_updates("growl")
    res = yap.apply_update(chk)
    assert res["status"] == "applied"
    assert res["version"] == "v0.1.1"
    assert git(repo, "rev-parse", "HEAD") == chk["target"]
    assert (repo / "f.txt").read_text() == "content for v0.1.1\n"


def test_apply_update_surfaces_sync_failure(repo):
    # A release whose install.sh fails: reset --hard restores that broken copy,
    # so the sync step must surface the error while the tree stays on target.
    (repo / "install.sh").write_text("#!/bin/bash\necho boom >&2\nexit 1\n")
    git(repo, "commit", "-qam", "release with broken sync")
    git(repo, "tag", "-a", "v0.1.1", "-m", "v0.1.1")
    git(repo, "tag", "-f", "growl", "HEAD")
    git(repo, "push", "-q", "origin", "main", "v0.1.1")
    git(repo, "push", "-qf", "origin", "growl")
    git(repo, "reset", "-q", "--hard", "v0.1.0^{commit}")
    git(repo, "tag", "-d", "v0.1.1")
    chk = yap.check_for_updates("growl")
    assert chk["status"] == "update_available"
    res = yap.apply_update(chk)
    assert res["status"] == "sync_failed"
    assert "boom" in res["error"]
