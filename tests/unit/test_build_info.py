"""Tests for ``build_info``: which commit the running server was started from.

The version number does not change between merges to the fork, so a caller
could not tell a server that needed a restart from one that did not. The
commit of the checkout is read from plain files, with no ``git`` subprocess.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from apple_mail_fast_mcp import build_info

SHA_A = "a" * 40
SHA_B = "b" * 40


def _checkout(root: Path, head: str = "ref: refs/heads/main\n") -> Path:
    git = root / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text(head)
    package = root / "src" / "apple_mail_fast_mcp"
    package.mkdir(parents=True)
    return package / "build_info.py"


class TestReadCommit:
    def test_a_branch_with_a_loose_ref(self, tmp_path: Path) -> None:
        here = _checkout(tmp_path)
        (tmp_path / ".git" / "refs" / "heads" / "main").write_text(SHA_A + "\n")
        assert build_info.read_commit(here) == SHA_A[:12]

    def test_a_branch_only_in_packed_refs(self, tmp_path: Path) -> None:
        here = _checkout(tmp_path)
        (tmp_path / ".git" / "packed-refs").write_text(
            "# pack-refs with: peeled fully-peeled sorted\n"
            f"{SHA_B} refs/heads/other\n"
            f"{SHA_A} refs/heads/main\n"
            f"^{SHA_B}\n"
        )
        assert build_info.read_commit(here) == SHA_A[:12]

    def test_a_loose_ref_wins_over_a_packed_one(self, tmp_path: Path) -> None:
        here = _checkout(tmp_path)
        (tmp_path / ".git" / "packed-refs").write_text(f"{SHA_B} refs/heads/main\n")
        (tmp_path / ".git" / "refs" / "heads" / "main").write_text(SHA_A + "\n")
        assert build_info.read_commit(here) == SHA_A[:12]

    def test_a_detached_head(self, tmp_path: Path) -> None:
        here = _checkout(tmp_path, head=SHA_B + "\n")
        assert build_info.read_commit(here) == SHA_B[:12]

    def test_a_worktree(self, tmp_path: Path) -> None:
        main = tmp_path / "main"
        _checkout(main)
        (main / ".git" / "refs" / "heads" / "wt").mkdir()
        (main / ".git" / "refs" / "heads" / "wt" / "x").write_text(SHA_B + "\n")
        admin = main / ".git" / "worktrees" / "x"
        admin.mkdir(parents=True)
        (admin / "HEAD").write_text("ref: refs/heads/wt/x\n")
        (admin / "commondir").write_text("../..\n")
        tree = tmp_path / "tree"
        package = tree / "src" / "apple_mail_fast_mcp"
        package.mkdir(parents=True)
        (tree / ".git").write_text(f"gitdir: {admin}\n")
        assert build_info.read_commit(package / "build_info.py") == SHA_B[:12]

    def test_a_worktree_whose_branch_is_packed(self, tmp_path: Path) -> None:
        main = tmp_path / "main"
        _checkout(main)
        (main / ".git" / "packed-refs").write_text(f"{SHA_A} refs/heads/wt/x\n")
        admin = main / ".git" / "worktrees" / "x"
        admin.mkdir(parents=True)
        (admin / "HEAD").write_text("ref: refs/heads/wt/x\n")
        (admin / "commondir").write_text("../..\n")
        tree = tmp_path / "tree"
        package = tree / "src" / "apple_mail_fast_mcp"
        package.mkdir(parents=True)
        (tree / ".git").write_text("gitdir: ../main/.git/worktrees/x\n")
        assert build_info.read_commit(package / "build_info.py") == SHA_A[:12]

    def test_no_checkout_is_unknown(self, tmp_path: Path) -> None:
        package = tmp_path / "site-packages" / "apple_mail_fast_mcp"
        package.mkdir(parents=True)
        assert build_info.read_commit(package / "build_info.py") == "unknown"

    @pytest.mark.parametrize(
        "head",
        ["", "ref: refs/heads/missing\n", "not a sha\n", "ref: ../../etc/passwd\n",
         "ref: /etc/passwd\n", "g" * 40 + "\n"],
    )
    def test_anything_unexpected_is_unknown(self, tmp_path: Path, head: str) -> None:
        here = _checkout(tmp_path, head=head)
        assert build_info.read_commit(here) == "unknown"

    def test_an_unexpected_failure_is_unknown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(_root: Path) -> None:
            raise RuntimeError("symlink loop")

        monkeypatch.setattr(build_info, "_git_directories", boom)
        assert build_info.read_commit(_checkout(tmp_path)) == "unknown"

    def test_a_ref_that_is_not_a_sha_is_unknown(self, tmp_path: Path) -> None:
        here = _checkout(tmp_path)
        (tmp_path / ".git" / "refs" / "heads" / "main").write_text("ref: nonsense\n")
        assert build_info.read_commit(here) == "unknown"

    def test_this_checkout_reads_as_a_commit(self) -> None:
        # The real thing, whatever layout the tests run from (a worktree too).
        if not (Path(build_info.__file__).resolve().parents[2] / ".git").exists():
            pytest.skip("not running from a checkout")
        commit = build_info.read_commit()
        assert len(commit) == 12
        assert all(c in "0123456789abcdef" for c in commit)


class TestReport:
    def test_same_commit_needs_no_restart(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(build_info, "COMMIT_AT_START", SHA_A[:12])
        monkeypatch.setattr(build_info, "read_commit", lambda: SHA_A[:12])
        report = build_info.report()
        assert report["commit_at_start"] == SHA_A[:12]
        assert report["commit_on_disk"] == SHA_A[:12]
        assert report["restart_needed"] is False
        assert report["version"]
        assert report["started_at"].endswith("+00:00")

    def test_a_newer_commit_on_disk_needs_a_restart(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(build_info, "COMMIT_AT_START", SHA_A[:12])
        monkeypatch.setattr(build_info, "read_commit", lambda: SHA_B[:12])
        assert build_info.report()["restart_needed"] is True

    @pytest.mark.parametrize(
        ("start", "disk"),
        [("unknown", SHA_A[:12]), (SHA_A[:12], "unknown"), ("unknown", "unknown")],
    )
    def test_unknown_is_not_reported_as_up_to_date(
        self, monkeypatch: pytest.MonkeyPatch, start: str, disk: str
    ) -> None:
        monkeypatch.setattr(build_info, "COMMIT_AT_START", start)
        monkeypatch.setattr(build_info, "read_commit", lambda: disk)
        assert build_info.report()["restart_needed"] is None

    def test_a_failing_read_does_not_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom() -> str:
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(build_info, "read_commit", boom)
        report = build_info.report()
        assert report["commit_on_disk"] == "unknown"
        assert report["restart_needed"] is None
