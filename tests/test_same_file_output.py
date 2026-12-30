from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from queue import Queue
from threading import Event

import pytest
from PIL import Image

from svgconverter import (
    InputPathError,
    convert_directory,
    convert_file,
    convert_paths,
)
from svgconverter.cli import main
from svgconverter.gui import GuiConversionOptions, SVGConverterApp

PathPair = tuple[Path, Path]


def create_image(path: Path, color: str = "red") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (3, 2), color).save(path, format="PNG")
    return path


def exact_path(directory: Path) -> PathPair:
    source = create_image(directory / "photo.png")
    return source, source


def relative_path(directory: Path) -> PathPair:
    source = create_image(directory / "photo.png")
    return source, Path(os.path.relpath(source))


def parent_traversal(directory: Path) -> PathPair:
    source = create_image(directory / "photo.png")
    return source, directory / ".." / directory.name / "photo.png"


def symlinked_parent(directory: Path) -> PathPair:
    source = create_image(directory / "photo.png")
    link = directory.with_name("linked")
    link.symlink_to(directory, target_is_directory=True)
    return source, link / "photo.png"


def symlinked_source(directory: Path) -> PathPair:
    target = create_image(directory / "photo.svg")
    source = directory / "photo.png"
    source.symlink_to(target)
    return source, target


def symlinked_output(directory: Path) -> PathPair:
    source = create_image(directory / "photo.png")
    output = directory / "photo.svg"
    output.symlink_to(source)
    return source, output


def hard_linked_output(directory: Path) -> PathPair:
    source = create_image(directory / "photo.png")
    output = directory / "photo.svg"
    os.link(source, output)
    return source, output


@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize(
    "create_paths",
    [
        exact_path,
        relative_path,
        parent_traversal,
        symlinked_parent,
        symlinked_source,
        symlinked_output,
        hard_linked_output,
    ],
)
def test_output_that_is_the_source_is_rejected_before_staging(
    tmp_path: Path,
    create_paths: Callable[[Path], PathPair],
    overwrite: bool,
) -> None:
    directory = tmp_path / "images"
    source, output = create_paths(directory)
    original = source.read_bytes()
    entries = {path: path.is_symlink() for path in directory.iterdir()}

    with pytest.raises(InputPathError, match="same file"):
        convert_file(source, output, overwrite=overwrite)

    assert source.read_bytes() == original
    assert output.samefile(source)
    assert {path: path.is_symlink() for path in directory.iterdir()} == entries


@pytest.mark.parametrize("json_output", [False, True])
def test_cli_keeps_a_source_that_is_also_the_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], json_output: bool
) -> None:
    source = create_image(tmp_path / "photo.png")
    original = source.read_bytes()
    arguments = [str(source), "--output", str(source), "--overwrite"]

    if json_output:
        assert main([*arguments, "--json"]) == 1
        failure = json.loads(capsys.readouterr().out)["failed"][0]
        assert failure["error_type"] == "InputPathError"
    else:
        with pytest.raises(SystemExit) as exit_status:
            main(arguments)
        assert exit_status.value.code == 1
        assert "same file" in capsys.readouterr().err
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]


def test_batch_reports_a_same_file_output_and_converts_other_images(
    tmp_path: Path,
) -> None:
    source, target = symlinked_source(tmp_path)
    original = target.read_bytes()
    other = create_image(tmp_path / "valid.png")

    result = convert_directory(tmp_path, overwrite=True)

    assert result.converted == (other.with_suffix(".svg"),)
    assert [failure.input_path for failure in result.failed] == [source]
    assert isinstance(result.failed[0].error, InputPathError)
    assert target.read_bytes() == original


def test_batch_output_cannot_replace_a_different_input(tmp_path: Path) -> None:
    first = create_image(tmp_path / "first.png")
    # The second input's image data is stored where the first output would go.
    target = create_image(tmp_path / "first.svg", "blue")
    second = tmp_path / "second.png"
    second.symlink_to(target)
    original = target.read_bytes()

    result = convert_paths([first, second], overwrite=True)

    assert target.read_bytes() == original
    assert [failure.input_path for failure in result.failed] == [first]
    assert result.converted == (tmp_path / "second.svg",)


def test_gui_conversion_reports_a_same_file_output(tmp_path: Path) -> None:
    source, target = symlinked_source(tmp_path)
    original = target.read_bytes()
    app = object.__new__(SVGConverterApp)
    app._events = Queue()
    app._cancel_event = Event()

    app._run_conversion(
        (str(source),), GuiConversionOptions("embed", None, True, False, None, None)
    )

    events = [app._events.get_nowait() for _ in range(app._events.qsize())]
    kind, result = events[-1]
    assert kind == "done"
    assert result.failure_count == 1
    assert isinstance(result.failed[0].error, InputPathError)
    assert target.read_bytes() == original
