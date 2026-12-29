from __future__ import annotations

import base64
import os
import tracemalloc
from pathlib import Path

import pytest
from PIL import Image

import svgconverter.converter as converter_module
import svgconverter.embed as embed_module
from svgconverter import (
    ConversionError,
    EmbedOptions,
    convert_file,
    convert_file_with_metrics,
)


def create_noise(path: Path, side: int) -> Path:
    Image.frombytes("RGB", (side, side), os.urandom(side * side * 3)).save(path)
    return path


@pytest.mark.parametrize("image_format", ["png", "jpg", "webp", "bmp"])
@pytest.mark.parametrize("remainder", [0, 1, 2])
def test_payload_is_one_continuous_base64_value_across_chunks(
    tmp_path: Path, image_format: str, remainder: int
) -> None:
    source = create_noise(tmp_path / f"photo.{image_format}", 40)
    # Decoders ignore bytes after the image, which allows exact file sizes.
    size = 2 * embed_module._BASE64_CHUNK_BYTES + remainder
    source.write_bytes(source.read_bytes().ljust(size, b"\x07"))

    metric = convert_file_with_metrics(source)

    document = metric.output_path.read_text(encoding="utf-8")
    payload = document.split(";base64,", 1)[1].split('"', 1)[0]
    assert payload == base64.b64encode(source.read_bytes()).decode("ascii")
    assert metric.embedded_raster_bytes == size


def test_embedding_original_bytes_does_not_hold_the_image_in_memory(
    tmp_path: Path,
) -> None:
    source = create_noise(tmp_path / "large.bmp", 2000)
    convert_file(source)  # Load Pillow plugins before measuring.

    tracemalloc.start()
    try:
        convert_file(source, overwrite=True)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < source.stat().st_size / 4


@pytest.mark.parametrize("damage", ["invalid-character", "truncated"])
def test_damaged_large_payload_is_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    source = create_noise(tmp_path / "large.bmp", 500)
    embed_image = converter_module.embed_image

    def write_damaged_output(
        source: Path, destination: Path, options: EmbedOptions | None
    ) -> int:
        embedded_bytes = embed_image(source, destination, options)
        middle = destination.stat().st_size // 2
        if damage == "truncated":
            os.truncate(destination, middle)
        else:
            with destination.open("r+b") as output:
                output.seek(middle)
                output.write(b"<")
        return embedded_bytes

    monkeypatch.setattr(converter_module, "embed_image", write_damaged_output)

    with pytest.raises(ConversionError, match="Invalid SVG XML"):
        convert_file(source)
    assert list(tmp_path.iterdir()) == [source]
