from __future__ import annotations

from pathlib import Path

from jeeves_core.core.tempfiles import make_temp_dir


def test_make_temp_dir_removes_directory_after_context_when_keep_temp_is_false() -> (
    None
):
    tmp_path: Path | None = None

    with make_temp_dir(keep_temp=False) as created:
        tmp_path = created
        assert created.exists()
        (created / "iteration-001-implement.output").write_text(
            "artifact",
            encoding="utf-8",
        )

    assert tmp_path is not None
    assert not tmp_path.exists()


def test_make_temp_dir_preserves_directory_after_context_when_keep_temp_is_true() -> (
    None
):
    tmp_path: Path | None = None

    with make_temp_dir(keep_temp=True) as created:
        tmp_path = created
        assert created.exists()
        (created / "iteration-001-review.output").write_text(
            "artifact",
            encoding="utf-8",
        )

    assert tmp_path is not None
    assert tmp_path.exists()
    assert (tmp_path / "iteration-001-review.output").exists()
    (tmp_path / "iteration-001-review.output").unlink()
    tmp_path.rmdir()
