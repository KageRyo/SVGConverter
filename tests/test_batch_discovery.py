from __future__ import annotations

import json
import os
from pathlib import Path
from queue import Queue
from threading import Event

import pytest
from PIL import Image

from svgconverter import InputPathError, convert_directory, convert_paths
from svgconverter.cli import main
from svgconverter.gui import GuiConversionOptions, SVGConverterApp


def create_image(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (3, 2)).save(path, format="PNG")
    return path


def deny_access(monkeypatch: pytest.MonkeyPatch, denied: Path) -> None:
    """Fail to list ``denied`` or to stat it, as for missing permissions."""

    real_scandir, real_stat = os.scandir, os.stat

    def scandir(path: str | Path = ".") -> object:
        if Path(path) == denied:
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path)

    def stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if isinstance(path, (str, Path)) and denied in Path(path).parents:
            raise PermissionError(13, "Permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "listdir", scandir)
    monkeypatch.setattr(os, "stat", stat)


def test_recursive_scan_reports_unreadable_subdirectory_and_converts_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    images = tmp_path / "images"
    for name in ("b.png", "readable/a.png", "locked/hidden.png"):
        create_image(images / name)
    deny_access(monkeypatch, images / "locked")

    result = convert_directory(images, tmp_path / "out", recursive=True)

    assert result.converted == (
        tmp_path / "out/b.svg",
        tmp_path / "out/readable/a.svg",
    )
    assert [failure.input_path for failure in result.failed] == [images / "locked"]
    assert isinstance(result.failed[0].error, InputPathError)


def test_unreadable_file_in_a_listed_directory_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    images = tmp_path / "images"
    blocked = create_image(images / "blocked.png")
    create_image(images / "valid.png")
    real_stat = os.stat

    def stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        if path == blocked:
            raise PermissionError(13, "Permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)

    result = convert_directory(images)

    assert result.converted == (images / "valid.svg",)
    assert [failure.input_path for failure in result.failed] == [blocked]
    assert isinstance(result.failed[0].error, InputPathError)


@pytest.mark.parametrize("recursive", [False, True])
@pytest.mark.parametrize("json_output", [False, True])
def test_cli_reports_an_unreadable_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    recursive: bool,
    json_output: bool,
) -> None:
    images = tmp_path / "images"
    create_image(images / "a.png")
    deny_access(monkeypatch, images)
    arguments = [str(images), "--output-dir", str(tmp_path / "out")]
    if recursive:
        arguments.append("--recursive")
    if json_output:
        arguments.append("--json")

    assert main(arguments) == 1

    output = capsys.readouterr().out
    if json_output:
        report = json.loads(output)
        assert report["totals"] == {"converted": 0, "skipped": 0, "failed": 1}
        assert report["failed"][0]["input_path"] == str(images)
        assert report["failed"][0]["error_type"] == "InputPathError"
    else:
        assert f"Failed: {images}:" in output


def test_cli_reports_an_input_below_an_inaccessible_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = create_image(tmp_path / "locked" / "photo.png")
    valid = create_image(tmp_path / "valid.png")
    deny_access(monkeypatch, source.parent)

    assert main([str(source), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["error_type"] == (
        "InputPathError"
    )

    result = convert_paths([source, valid])
    assert result.converted == (valid.with_suffix(".svg"),)
    assert [failure.input_path for failure in result.failed] == [source]


def test_gui_conversion_reports_an_unreadable_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    images = tmp_path / "images"
    create_image(images / "a.png")
    valid = create_image(tmp_path / "valid.png")
    deny_access(monkeypatch, images)
    app = object.__new__(SVGConverterApp)
    app._events = Queue()
    app._cancel_event = Event()

    app._run_conversion(
        (str(images), str(valid)),
        GuiConversionOptions("embed", None, False, False, None, None),
    )

    events = [app._events.get_nowait() for _ in range(app._events.qsize())]
    kind, result = events[-1]
    assert kind == "done"
    assert result.converted == (valid.with_suffix(".svg"),)
    assert [failure.input_path for failure in result.failed] == [images]


@pytest.mark.parametrize("recursive", [False, True])
def test_scan_keeps_order_and_ignores_entries_that_are_not_images(
    tmp_path: Path, recursive: bool
) -> None:
    images = tmp_path / "images"
    for name in ("C.png", "a.PNG", "nested/D.png", "nested/b.png", ".hidden.png"):
        create_image(images / name)
    create_image(tmp_path / "elsewhere" / "outside.png")
    (images / "linked").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    (images / "file-link.png").symlink_to(images / "C.png")
    (images / "dangling.png").symlink_to(images / "missing.png")
    (images / "loop.png").symlink_to(images / "loop.png")
    (images / "folder.png").mkdir()
    (images / "notes.txt").write_text("not an image", encoding="utf-8")

    result = convert_directory(images, tmp_path / "out", recursive=recursive)

    names = [".hidden.svg", "a.svg", "C.svg", "file-link.svg"]
    if recursive:
        names += ["nested/b.svg", "nested/D.svg"]
    assert result.converted == tuple(tmp_path / "out" / name for name in names)
    assert result.failed == ()
