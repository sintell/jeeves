from __future__ import annotations

from pathlib import Path

from jeeves_core.core.tempfiles import make_temp_dir


def test_make_temp_dir_creates_repo_local_run_directory(tmp_path: Path) -> None:
    lifecycle = make_temp_dir(tmp_path, keep_temp=False)

    with lifecycle as created:
        assert created.exists()
        assert created.parent == tmp_path / ".jeeves" / "runs"
        lifecycle.mark_manifest_created()
        lifecycle.mark_successful()

    assert not created.exists()


def test_make_temp_dir_removes_successful_directory_when_keep_temp_is_false(
    tmp_path: Path,
) -> None:
    lifecycle = make_temp_dir(tmp_path, keep_temp=False)

    with lifecycle as created:
        (created / "iteration-001-implement.output").write_text(
            "artifact",
            encoding="utf-8",
        )
        lifecycle.mark_manifest_created()
        lifecycle.mark_successful()

    assert not created.exists()


def test_make_temp_dir_preserves_successful_directory_when_keep_temp_is_true(
    tmp_path: Path,
) -> None:
    lifecycle = make_temp_dir(tmp_path, keep_temp=True)

    with lifecycle as created:
        (created / "iteration-001-review.output").write_text(
            "artifact",
            encoding="utf-8",
        )
        lifecycle.mark_manifest_created()
        lifecycle.mark_successful()

    assert created.exists()
    assert (created / "iteration-001-review.output").exists()


def test_make_temp_dir_preserves_failed_directory_after_manifest_creation(
    tmp_path: Path,
) -> None:
    lifecycle = make_temp_dir(tmp_path, keep_temp=False)

    with lifecycle as created:
        (created / "run-manifest.json").write_text("{}\n", encoding="utf-8")
        lifecycle.mark_manifest_created()

    assert created.exists()
    assert (created / "run-manifest.json").exists()


def test_make_temp_dir_removes_directory_when_manifest_never_created(
    tmp_path: Path,
) -> None:
    lifecycle = make_temp_dir(tmp_path, keep_temp=True)

    with lifecycle as created:
        assert created.exists()

    assert not created.exists()
