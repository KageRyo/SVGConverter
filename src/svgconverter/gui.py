"""Tkinter desktop interface built on the public batch conversion API."""

from __future__ import annotations

import os
import subprocess
import sys
import tkinter as tk
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from tkinter import filedialog, messagebox, ttk
from typing import Literal, cast

from PIL import Image, ImageTk

from .converter import (
    BatchResult,
    ConversionMode,
    ConversionProgress,
    EmbedOptions,
    SVGConverterError,
    VectorizationDependencyError,
    VectorizeColorMode,
    VectorizeCurveMode,
    VectorizeHierarchy,
    VectorizeOptions,
    convert_paths,
)
from .dragdrop import create_drop_root, normalize_drop_paths
from .i18n import (
    DEFAULT_LOCALE,
    load_translations,
    locale_for_display_name,
    translation_for,
)
from .presets import VECTORIZE_PRESETS, preset_description, vectorize_preset
from .preview import (
    PreviewCancelled,
    PreviewDependencyError,
    PreviewResult,
    PreviewTimeoutError,
)
from .preview_process import create_preview

_POLL_INTERVAL_MS = 75
_IMAGE_FILE_TYPES = [
    (
        "Supported images",
        "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff "
        "*.PNG *.JPG *.JPEG *.WEBP *.BMP *.TIF *.TIFF",
    ),
    ("All files", "*.*"),
]
_EventKind = Literal[
    "progress", "done", "error", "preview_done", "preview_error", "preview_cancelled"
]
_GuiPayload = ConversionProgress | BatchResult | PreviewResult | Exception
_GuiEvent = tuple[_EventKind, _GuiPayload]
_InputSelectionKind = Literal["files", "folder", "mixed"]
_VECTORIZE_COLOR_MODES = ("color", "binary")
_VECTORIZE_HIERARCHIES = ("stacked", "cutout")
_VECTORIZE_CURVE_MODES = ("pixel", "polygon", "spline")


@dataclass(frozen=True)
class GuiConversionOptions:
    """A validated snapshot of settings captured before a GUI batch starts."""

    mode: ConversionMode
    output_dir: str | None
    overwrite: bool
    recursive: bool
    embed_options: EmbedOptions | None
    vectorize_options: VectorizeOptions | None
    preview_timeout: int | None = None


def _optional_int(value: str | int | None, label: str) -> int | None:
    """Parse an optional integer entry, treating an empty value as unset."""

    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} must be a whole number.") from error


def build_embed_options(
    *,
    max_width: str | int | None = None,
    max_height: str | int | None = None,
    jpeg_quality: str | int | None = None,
    png_compress_level: str | int | None = None,
    optimize_png: bool = False,
) -> EmbedOptions | None:
    """Build embed options from the GUI's text fields.

    Returning ``None`` when every field is at its default preserves the core
    API's byte-for-byte embed behavior.
    """

    options = EmbedOptions(
        max_width=_optional_int(max_width, "Maximum width"),
        max_height=_optional_int(max_height, "Maximum height"),
        jpeg_quality=_optional_int(jpeg_quality, "JPEG quality"),
        png_compress_level=_optional_int(png_compress_level, "PNG compression level"),
        optimize_png=optimize_png,
    )
    return options if options.is_enabled else None


def build_preview_timeout(value: str | int | None) -> int | None:
    """Parse the preview time limit; an empty value means no limit."""

    timeout = _optional_int(value, "Preview time limit")
    if timeout is not None and timeout <= 0:
        raise ValueError("Preview time limit must be greater than 0.")
    return timeout


def _choice(value: str, choices: tuple[str, ...], label: str) -> str:
    if value not in choices:
        choices_text = ", ".join(choices)
        raise ValueError(f"{label} must be one of: {choices_text}.")
    return value


def build_vectorize_options(
    *,
    color_mode: str = "color",
    hierarchical: str = "stacked",
    curve_mode: str = "spline",
    filter_speckle: str | int | None = None,
    color_precision: str | int | None = None,
    layer_difference: str | int | None = None,
    path_precision: str | int | None = None,
) -> VectorizeOptions:
    """Build VTracer options from the GUI controls."""

    return VectorizeOptions(
        color_mode=cast(
            VectorizeColorMode,
            _choice(color_mode, _VECTORIZE_COLOR_MODES, "Color mode"),
        ),
        hierarchical=cast(
            VectorizeHierarchy,
            _choice(hierarchical, _VECTORIZE_HIERARCHIES, "Hierarchy"),
        ),
        curve_mode=cast(
            VectorizeCurveMode,
            _choice(curve_mode, _VECTORIZE_CURVE_MODES, "Curve mode"),
        ),
        filter_speckle=_optional_int(filter_speckle, "Filter speckle"),
        color_precision=_optional_int(color_precision, "Color precision"),
        layer_difference=_optional_int(layer_difference, "Layer difference"),
        path_precision=_optional_int(path_precision, "Path precision"),
    )


def format_failure_details(result: BatchResult) -> str:
    """Return one readable line per failed file in a batch result."""

    return "\n".join(
        f"{failure.input_path.name}: {failure.error}" for failure in result.failed
    )


def format_byte_size(value: int) -> str:
    """Format a byte count for compact display in the result panel."""

    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024
    return f"{value} B"


def result_status_key(result: BatchResult) -> str:
    """Choose a translated result heading for a completed batch."""

    if result.cancelled:
        return "result_cancelled"
    if result.failure_count and result.success_count:
        return "result_partial"
    if result.failure_count:
        return "result_failed"
    if result.skipped_count and not result.success_count:
        return "result_skipped"
    return "result_success"


def format_result_counts(result: BatchResult, text: dict[str, str]) -> str:
    """Format the authoritative converted/skipped/failed counters."""

    return text["result_counts"].format(
        converted=result.success_count,
        skipped=result.skipped_count,
        failed=result.failure_count,
    )


def format_result_metrics(result: BatchResult, text: dict[str, str]) -> str:
    """Format available source, SVG, and embedded-raster size metrics."""

    if not result.metrics:
        return ""
    if len(result.metrics) == 1:
        metric = result.metrics[0]
        lines = [
            text["result_single_size"].format(
                input=metric.input_path.name,
                output=metric.output_path.name,
                input_size=format_byte_size(metric.input_bytes),
                svg_size=format_byte_size(metric.svg_bytes),
            )
        ]
    else:
        lines = [
            text["result_batch_size"].format(
                input_size=format_byte_size(result.total_input_bytes),
                svg_size=format_byte_size(result.total_svg_bytes),
            )
        ]
    embedded_size = result.total_embedded_raster_bytes
    if embedded_size is not None:
        lines.append(
            text["result_embedded_size"].format(size=format_byte_size(embedded_size))
        )
    return "\n".join(lines)


class SVGConverterApp:
    """The standalone GUI application."""

    def __init__(self) -> None:
        self.root, self._drop_available = create_drop_root()
        self.root.title("SVGConverter")
        self.root.minsize(560, 680)
        self.translations = load_translations()
        self.locale = DEFAULT_LOCALE
        self._events: Queue[_GuiEvent] = Queue()
        self._cancel_event = Event()
        self._worker: Thread | None = None
        self._running = False
        self._preview_active = False
        self._closing = False
        self._selected_input_paths: tuple[str, ...] = ()
        self._selected_input_kind: _InputSelectionKind | None = None
        self._last_result: BatchResult | None = None
        self._last_conversion_options: GuiConversionOptions | None = None
        self._result_output_folder: Path | None = None

        initial_name = translation_for(self.locale, self.translations)["name"]
        self.language_var = tk.StringVar(value=initial_name)
        self.status_var = tk.StringVar()
        self.input_summary_var = tk.StringVar()
        self.result_title_var = tk.StringVar()
        self.result_summary_var = tk.StringVar()
        self.result_metrics_var = tk.StringVar()
        self.result_output_var = tk.StringVar()
        self.result_details_var = tk.StringVar()
        self.mode_var = tk.StringVar(value="embed")
        self.output_dir_var = tk.StringVar()
        self.output_summary_var = tk.StringVar()
        self.advanced_expanded = tk.BooleanVar(value=False)
        self.overwrite_var = tk.BooleanVar(value=False)
        self.recursive_var = tk.BooleanVar(value=False)
        self.preview_timeout_var = tk.StringVar()

        self.max_width_var = tk.StringVar()
        self.max_height_var = tk.StringVar()
        self.jpeg_quality_var = tk.StringVar()
        self.png_compress_level_var = tk.StringVar()
        self.optimize_png_var = tk.BooleanVar(value=False)

        self.color_mode_var = tk.StringVar(value="color")
        self.vectorize_preset_var = tk.StringVar(value="default")
        self.preset_description_var = tk.StringVar()
        self.hierarchical_var = tk.StringVar(value="stacked")
        self.curve_mode_var = tk.StringVar(value="spline")
        self.filter_speckle_var = tk.StringVar()
        self.color_precision_var = tk.StringVar()
        self.layer_difference_var = tk.StringVar()
        self.path_precision_var = tk.StringVar()

        controls = ttk.Frame(self.root, padding=20)
        controls.pack(fill=tk.BOTH, expand=True)

        self.input_frame = ttk.LabelFrame(controls)
        self.input_frame.pack(fill=tk.X)
        self.input_frame.columnconfigure(0, weight=1)
        self.input_summary = ttk.Label(
            self.input_frame, textvariable=self.input_summary_var, wraplength=500
        )
        self.input_summary.grid(
            row=0, column=0, columnspan=2, padx=10, pady=(8, 4), sticky=tk.W
        )
        self.files_button = ttk.Button(self.input_frame, command=self.select_files)
        self.files_button.grid(
            row=1, column=0, padx=(10, 4), pady=(4, 10), sticky=tk.EW
        )
        self.folder_button = ttk.Button(self.input_frame, command=self.select_folder)
        self.folder_button.grid(
            row=1, column=1, padx=(4, 10), pady=(4, 10), sticky=tk.EW
        )
        self.drop_target = ttk.Label(self.input_frame, padding=12, relief="groove")
        self.drop_target.grid(
            row=2, column=0, columnspan=2, padx=10, pady=(0, 10), sticky=tk.EW
        )
        if self._drop_available:
            self.drop_target.drop_target_register("DND_Files")  # type: ignore[attr-defined]
            self.drop_target.dnd_bind("<<Drop>>", self._on_drop)  # type: ignore[attr-defined]

        self.mode_frame = ttk.LabelFrame(controls)
        self.mode_frame.pack(fill=tk.X)
        self.mode_label = ttk.Label(self.mode_frame)
        self.mode_label.grid(row=0, column=0, padx=(10, 4), pady=8, sticky=tk.W)
        self.embed_mode_button = ttk.Radiobutton(
            self.mode_frame,
            variable=self.mode_var,
            value="embed",
            command=self._update_option_state,
        )
        self.embed_mode_button.grid(row=0, column=1, padx=4, pady=8, sticky=tk.W)
        self.vectorize_mode_button = ttk.Radiobutton(
            self.mode_frame,
            variable=self.mode_var,
            value="vectorize",
            command=self._update_option_state,
        )
        self.vectorize_mode_button.grid(
            row=0, column=2, padx=(4, 10), pady=8, sticky=tk.W
        )
        self.mode_hint = ttk.Label(self.mode_frame, wraplength=500)
        self.mode_hint.grid(
            row=1, column=0, columnspan=3, padx=10, pady=(0, 8), sticky=tk.W
        )
        self.preset_frame = ttk.Frame(self.mode_frame)
        self.preset_frame.grid(
            row=2, column=0, columnspan=3, padx=10, pady=(0, 8), sticky=tk.EW
        )
        self.preset_label = ttk.Label(self.preset_frame)
        self.preset_label.grid(row=0, column=0, padx=(0, 6), sticky=tk.W)
        self.preset_menu = ttk.Combobox(
            self.preset_frame,
            textvariable=self.vectorize_preset_var,
            values=tuple(VECTORIZE_PRESETS),
            state="readonly",
            width=14,
        )
        self.preset_menu.grid(row=0, column=1, sticky=tk.W)
        self.preset_menu.bind("<<ComboboxSelected>>", self._apply_vectorize_preset)
        self.preset_description = ttk.Label(
            self.preset_frame,
            textvariable=self.preset_description_var,
            wraplength=500,
        )
        self.preset_description.grid(
            row=1, column=0, columnspan=2, pady=(4, 0), sticky=tk.W
        )

        self.output_frame = ttk.LabelFrame(controls)
        self.output_frame.pack(fill=tk.X, pady=(10, 0))
        self.output_frame.columnconfigure(1, weight=1)
        self.output_dir_label = ttk.Label(self.output_frame)
        self.output_dir_label.grid(
            row=0, column=0, padx=(10, 6), pady=(8, 2), sticky=tk.W
        )
        self.output_dir_entry = ttk.Entry(
            self.output_frame, textvariable=self.output_dir_var
        )
        self.output_dir_entry.grid(row=0, column=1, padx=4, pady=(8, 2), sticky=tk.EW)
        self.output_dir_button = ttk.Button(
            self.output_frame, command=self.select_output_directory
        )
        self.output_dir_button.grid(
            row=0, column=2, padx=(4, 10), pady=(8, 2), sticky=tk.E
        )
        self.output_summary = ttk.Label(
            self.output_frame, textvariable=self.output_summary_var, wraplength=500
        )
        self.output_summary.grid(
            row=1, column=0, columnspan=3, padx=10, pady=(0, 2), sticky=tk.W
        )
        self.output_dir_hint = ttk.Label(self.output_frame, wraplength=500)
        self.output_dir_hint.grid(
            row=2, column=0, columnspan=3, padx=10, pady=(0, 8), sticky=tk.W
        )
        self.output_dir_var.trace_add("write", self._on_output_directory_changed)

        self.advanced_toggle = ttk.Button(
            controls, command=self.toggle_advanced_settings
        )
        self.advanced_toggle.pack(fill=tk.X, pady=(10, 0))
        self.advanced_frame = ttk.Frame(controls)

        self.general_options_frame = ttk.LabelFrame(self.advanced_frame)
        self.general_options_frame.pack(fill=tk.X)
        self.overwrite_checkbutton = ttk.Checkbutton(
            self.general_options_frame, variable=self.overwrite_var
        )
        self.overwrite_checkbutton.grid(
            row=0, column=0, padx=(10, 8), pady=8, sticky=tk.W
        )
        self.recursive_checkbutton = ttk.Checkbutton(
            self.general_options_frame, variable=self.recursive_var
        )
        self.recursive_checkbutton.grid(
            row=0, column=1, padx=(8, 10), pady=8, sticky=tk.W
        )
        self.preview_timeout_label, self.preview_timeout_entry = (
            self._add_entry_control(
                self.general_options_frame, 1, self.preview_timeout_var
            )
        )

        self.mode_options_frame = ttk.Frame(self.advanced_frame)
        self.mode_options_frame.pack(fill=tk.X, pady=(10, 0))
        self.embed_options_frame = ttk.LabelFrame(self.mode_options_frame)
        self.embed_options_frame.pack(fill=tk.X)
        self.embed_options_frame.columnconfigure(1, weight=1)
        self.max_width_label, self.max_width_entry = self._add_entry_control(
            self.embed_options_frame, 0, self.max_width_var
        )
        self.max_height_label, self.max_height_entry = self._add_entry_control(
            self.embed_options_frame, 1, self.max_height_var
        )
        self.jpeg_quality_label, self.jpeg_quality_entry = self._add_entry_control(
            self.embed_options_frame, 2, self.jpeg_quality_var
        )
        (
            self.png_compress_level_label,
            self.png_compress_level_entry,
        ) = self._add_entry_control(
            self.embed_options_frame, 3, self.png_compress_level_var
        )
        self.optimize_png_checkbutton = ttk.Checkbutton(
            self.embed_options_frame, variable=self.optimize_png_var
        )
        self.optimize_png_checkbutton.grid(
            row=4, column=0, columnspan=2, padx=10, pady=(4, 2), sticky=tk.W
        )
        self.embed_options_hint = ttk.Label(self.embed_options_frame, wraplength=500)
        self.embed_options_hint.grid(
            row=5, column=0, columnspan=2, padx=10, pady=(0, 8), sticky=tk.W
        )
        self._embed_widgets = [
            self.max_width_entry,
            self.max_height_entry,
            self.jpeg_quality_entry,
            self.png_compress_level_entry,
            self.optimize_png_checkbutton,
        ]

        self.vectorize_options_frame = ttk.LabelFrame(self.mode_options_frame)
        self.vectorize_options_frame.pack(fill=tk.X)
        self.vectorize_options_frame.columnconfigure(1, weight=1)
        self.color_mode_label, self.color_mode_menu = self._add_choice_control(
            self.vectorize_options_frame,
            0,
            self.color_mode_var,
            _VECTORIZE_COLOR_MODES,
        )
        self.hierarchical_label, self.hierarchical_menu = self._add_choice_control(
            self.vectorize_options_frame,
            1,
            self.hierarchical_var,
            _VECTORIZE_HIERARCHIES,
        )
        self.curve_mode_label, self.curve_mode_menu = self._add_choice_control(
            self.vectorize_options_frame,
            2,
            self.curve_mode_var,
            _VECTORIZE_CURVE_MODES,
        )
        self.filter_speckle_label, self.filter_speckle_entry = self._add_entry_control(
            self.vectorize_options_frame, 3, self.filter_speckle_var
        )
        self.color_precision_label, self.color_precision_entry = (
            self._add_entry_control(
                self.vectorize_options_frame, 4, self.color_precision_var
            )
        )
        self.layer_difference_label, self.layer_difference_entry = (
            self._add_entry_control(
                self.vectorize_options_frame, 5, self.layer_difference_var
            )
        )
        self.path_precision_label, self.path_precision_entry = self._add_entry_control(
            self.vectorize_options_frame, 6, self.path_precision_var
        )
        self.vectorize_options_hint = ttk.Label(
            self.vectorize_options_frame, wraplength=500
        )
        self.vectorize_options_hint.grid(
            row=7, column=0, columnspan=2, padx=10, pady=(0, 8), sticky=tk.W
        )
        self._vectorize_choice_widgets = [
            self.preset_menu,
            self.color_mode_menu,
            self.hierarchical_menu,
            self.curve_mode_menu,
        ]
        self._vectorize_entry_widgets = [
            self.filter_speckle_entry,
            self.color_precision_entry,
            self.layer_difference_entry,
            self.path_precision_entry,
        ]

        actions = ttk.Frame(controls)
        actions.pack(fill=tk.X, pady=(14, 0))
        self.convert_button = ttk.Button(
            actions, command=self.convert_selected, state=tk.DISABLED
        )
        self.convert_button.pack(fill=tk.X)
        self.preview_button = ttk.Button(
            actions, command=self.preview_selected, state=tk.DISABLED
        )
        self.preview_button.pack(fill=tk.X, pady=(8, 0))
        self.cancel_button = ttk.Button(
            actions, command=self.cancel_conversion, state=tk.DISABLED
        )
        self.cancel_button.pack(fill=tk.X, pady=(8, 0))
        self.progress = ttk.Progressbar(controls, mode="determinate")
        self.progress.pack(fill=tk.X, pady=(16, 0))
        self.status = ttk.Label(controls, textvariable=self.status_var, wraplength=500)
        self.status.pack(fill=tk.X, pady=(8, 0))

        self.result_frame = ttk.LabelFrame(controls)
        self.result_title = ttk.Label(
            self.result_frame, textvariable=self.result_title_var
        )
        self.result_title.pack(fill=tk.X, padx=10, pady=(8, 2))
        self.result_summary = ttk.Label(
            self.result_frame, textvariable=self.result_summary_var, wraplength=500
        )
        self.result_summary.pack(fill=tk.X, padx=10, pady=2)
        self.result_metrics = ttk.Label(
            self.result_frame, textvariable=self.result_metrics_var, wraplength=500
        )
        self.result_metrics.pack(fill=tk.X, padx=10, pady=2)
        self.result_output = ttk.Label(
            self.result_frame, textvariable=self.result_output_var, wraplength=500
        )
        self.result_output.pack(fill=tk.X, padx=10, pady=2)
        self.result_details = ttk.Label(
            self.result_frame, textvariable=self.result_details_var, wraplength=500
        )
        self.result_details.pack(fill=tk.X, padx=10, pady=2)
        result_actions = ttk.Frame(self.result_frame)
        result_actions.pack(fill=tk.X, padx=10, pady=(6, 8))
        result_actions.columnconfigure(0, weight=1)
        result_actions.columnconfigure(1, weight=1)
        self.open_output_button = ttk.Button(
            result_actions, command=self.open_output_folder, state=tk.DISABLED
        )
        self.open_output_button.grid(row=0, column=0, padx=(0, 4), sticky=tk.EW)
        self.convert_more_button = ttk.Button(
            result_actions, command=self.reset_for_new_conversion
        )
        self.convert_more_button.grid(row=0, column=1, padx=(4, 0), sticky=tk.EW)

        self._always_enabled_settings = [
            self.embed_mode_button,
            self.vectorize_mode_button,
            self.output_dir_entry,
            self.output_dir_button,
            self.overwrite_checkbutton,
            self.recursive_checkbutton,
            self.preview_timeout_entry,
        ]
        self._settings_widgets = [
            *self._always_enabled_settings,
            *self._embed_widgets,
            *self._vectorize_choice_widgets,
            *self._vectorize_entry_widgets,
        ]

        self.language_menu = tk.OptionMenu(
            controls,
            self.language_var,
            *(text["name"] for text in self.translations.values()),
            command=self.change_language,
        )
        self.language_menu.pack(fill=tk.X, pady=(16, 0))
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._refresh_text()

    @staticmethod
    def _add_entry_control(
        parent: ttk.LabelFrame, row: int, variable: tk.StringVar
    ) -> tuple[ttk.Label, ttk.Entry]:
        label = ttk.Label(parent)
        label.grid(row=row, column=0, padx=(10, 6), pady=3, sticky=tk.W)
        entry = ttk.Entry(parent, textvariable=variable, width=14)
        entry.grid(row=row, column=1, padx=(4, 10), pady=3, sticky=tk.EW)
        return label, entry

    @staticmethod
    def _add_choice_control(
        parent: ttk.LabelFrame,
        row: int,
        variable: tk.StringVar,
        values: tuple[str, ...],
    ) -> tuple[ttk.Label, ttk.Combobox]:
        label = ttk.Label(parent)
        label.grid(row=row, column=0, padx=(10, 6), pady=3, sticky=tk.W)
        menu = ttk.Combobox(
            parent,
            textvariable=variable,
            values=values,
            state="readonly",
            width=14,
        )
        menu.grid(row=row, column=1, padx=(4, 10), pady=3, sticky=tk.W)
        return label, menu

    @property
    def _text(self) -> dict[str, str]:
        return translation_for(self.locale, self.translations)

    def _refresh_text(self) -> None:
        text = self._text
        self.input_frame.config(text=text["input"])
        self.drop_target.config(
            text=text["drop_target" if self._drop_available else "drop_unavailable"]
        )
        self.mode_frame.config(text=text["mode"])
        self.mode_label.config(text=text["mode"])
        self.embed_mode_button.config(text=text["embed_mode"])
        self.vectorize_mode_button.config(text=text["vectorize_mode"])
        self.mode_hint.config(text=self._mode_hint_text())
        self.output_frame.config(text=text["output_directory"])
        self.output_dir_label.config(text=text["output_directory"])
        self.output_dir_button.config(text=text["browse"])
        self.output_dir_hint.config(text=text["output_directory_hint"])
        self.advanced_toggle.config(text=text["advanced_settings"])
        self.general_options_frame.config(text=text["general_options"])
        self.overwrite_checkbutton.config(text=text["overwrite"])
        self.recursive_checkbutton.config(text=text["recursive"])
        self.preview_timeout_label.config(text=text["preview_timeout"])
        self.embed_options_frame.config(text=text["embed_options"])
        self.max_width_label.config(text=text["max_width"])
        self.max_height_label.config(text=text["max_height"])
        self.jpeg_quality_label.config(text=text["jpeg_quality"])
        self.png_compress_level_label.config(text=text["png_compress_level"])
        self.optimize_png_checkbutton.config(text=text["optimize_png"])
        self.embed_options_hint.config(text=text["embed_options_hint"])
        self.vectorize_options_frame.config(text=text["vectorize_options"])
        self.preset_label.config(text=text["vectorize_preset"])
        self._refresh_preset_description()
        self.color_mode_label.config(text=text["color_mode"])
        self.hierarchical_label.config(text=text["hierarchical"])
        self.curve_mode_label.config(text=text["curve_mode"])
        self.filter_speckle_label.config(text=text["filter_speckle"])
        self.color_precision_label.config(text=text["color_precision"])
        self.layer_difference_label.config(text=text["layer_difference"])
        self.path_precision_label.config(text=text["path_precision"])
        self.vectorize_options_hint.config(text=text["vectorize_options_hint"])
        self.files_button.config(text=text["select_files"])
        self.folder_button.config(text=text["select_folder"])
        self.convert_button.config(text=text["convert"])
        self.preview_button.config(text=text["preview"])
        self.cancel_button.config(text=text["cancel"])
        self.open_output_button.config(text=text["open_output_folder"])
        self.convert_more_button.config(text=text["convert_more"])
        self._refresh_input_summary()
        self._refresh_output_summary()
        if not self._running:
            self.status_var.set(text["ready"])
        self._update_advanced_visibility()
        self._update_option_state()
        if self._last_result is not None:
            self._render_result_feedback(self._last_result)

    def _mode_hint_text(self) -> str:
        key = (
            "embed_mode_hint"
            if self.mode_var.get() == "embed"
            else "vectorize_mode_hint"
        )
        return self._text[key]

    def _apply_vectorize_preset(self, _event: object = None) -> None:
        """Fill editable controls once; later manual changes stay authoritative."""

        options = vectorize_preset(self.vectorize_preset_var.get())
        for variable, value in (
            (self.color_mode_var, options.color_mode),
            (self.hierarchical_var, options.hierarchical),
            (self.curve_mode_var, options.curve_mode),
            (self.filter_speckle_var, options.filter_speckle),
            (self.color_precision_var, options.color_precision),
            (self.layer_difference_var, options.layer_difference),
            (self.path_precision_var, options.path_precision),
        ):
            variable.set("" if value is None else str(value))
        self._refresh_preset_description()

    def _refresh_preset_description(self) -> None:
        self.preset_description_var.set(
            preset_description(self.vectorize_preset_var.get(), self._text)
        )

    def toggle_advanced_settings(self) -> None:
        """Toggle visibility of the advanced conversion controls."""

        self.advanced_expanded.set(not bool(self.advanced_expanded.get()))
        self._update_advanced_visibility()

    def _update_advanced_visibility(self) -> None:
        if self.advanced_expanded.get():
            self.advanced_frame.pack(fill=tk.X, pady=(10, 0))
        else:
            self.advanced_frame.pack_forget()

    def _update_option_state(self) -> None:
        """Enable controls belonging to the selected conversion mode."""

        if self._running:
            return
        self.mode_hint.config(text=self._mode_hint_text())
        for widget in self._always_enabled_settings:
            widget.configure(state=tk.NORMAL)
        embed_enabled = self.mode_var.get() == "embed"
        if embed_enabled:
            self.preset_frame.grid_remove()
            self.vectorize_options_frame.pack_forget()
            self.embed_options_frame.pack(fill=tk.X)
        else:
            self.preset_frame.grid()
            self.embed_options_frame.pack_forget()
            self.vectorize_options_frame.pack(fill=tk.X)
        for widget in self._embed_widgets:
            widget.configure(state=tk.NORMAL if embed_enabled else tk.DISABLED)
        for widget in self._vectorize_entry_widgets:
            widget.configure(state=tk.DISABLED if embed_enabled else tk.NORMAL)
        for widget in self._vectorize_choice_widgets:
            widget.configure(state=tk.DISABLED if embed_enabled else "readonly")
        self._update_action_state()

    def _update_action_state(self) -> None:
        if self._running:
            return
        self.files_button.configure(state=tk.NORMAL)
        self.folder_button.configure(state=tk.NORMAL)
        self.convert_button.configure(
            state=tk.NORMAL if self._selected_input_paths else tk.DISABLED
        )
        can_preview = (
            self._selected_input_kind == "files"
            and len(self._selected_input_paths) == 1
        )
        self.preview_button.configure(state=tk.NORMAL if can_preview else tk.DISABLED)

    def _build_conversion_options(self) -> GuiConversionOptions:
        """Validate visible controls and return an immutable conversion snapshot."""

        mode_value = self.mode_var.get()
        output_dir = self.output_dir_var.get().strip() or None
        if mode_value == "embed":
            return GuiConversionOptions(
                mode=cast(ConversionMode, mode_value),
                output_dir=output_dir,
                overwrite=bool(self.overwrite_var.get()),
                recursive=bool(self.recursive_var.get()),
                embed_options=build_embed_options(
                    max_width=self.max_width_var.get(),
                    max_height=self.max_height_var.get(),
                    jpeg_quality=self.jpeg_quality_var.get(),
                    png_compress_level=self.png_compress_level_var.get(),
                    optimize_png=bool(self.optimize_png_var.get()),
                ),
                vectorize_options=None,
            )
        if mode_value != "vectorize":
            raise ValueError("Mode must be either embed or vectorize.")
        return GuiConversionOptions(
            mode=cast(ConversionMode, mode_value),
            output_dir=output_dir,
            overwrite=bool(self.overwrite_var.get()),
            recursive=bool(self.recursive_var.get()),
            embed_options=None,
            vectorize_options=build_vectorize_options(
                color_mode=self.color_mode_var.get(),
                hierarchical=self.hierarchical_var.get(),
                curve_mode=self.curve_mode_var.get(),
                filter_speckle=self.filter_speckle_var.get(),
                color_precision=self.color_precision_var.get(),
                layer_difference=self.layer_difference_var.get(),
                path_precision=self.path_precision_var.get(),
            ),
        )

    def select_files(self) -> None:
        """Select one or more individual images for batch conversion."""

        files = filedialog.askopenfilenames(
            parent=self.root,
            title=self._text["select_files"],
            filetypes=_IMAGE_FILE_TYPES,
        )
        if files:
            self._set_selected_inputs(files, "files")

    def _on_drop(self, event: object) -> str:
        """Add dropped selections; conversion still requires the Convert action."""

        if self._running:
            return "refuse_drop"
        try:
            items = self.root.tk.splitlist(getattr(event, "data", ""))
        except tk.TclError:
            self.status_var.set(self._text["drop_invalid"])
            return "refuse_drop"
        accepted, rejected = normalize_drop_paths(items)
        if accepted:
            combined, _ = normalize_drop_paths((*self._selected_input_paths, *accepted))
            directories = sum(Path(path).is_dir() for path in combined)
            kind: _InputSelectionKind = (
                "folder"
                if directories == len(combined) == 1
                else "mixed"
                if directories
                else "files"
            )
            self._set_selected_inputs(combined, kind)
            self.status_var.set(self._text["drop_selected"])
        if rejected:
            self.status_var.set(
                self._text["drop_rejected"].format(items="\n".join(rejected))
            )
        elif not accepted:
            self.status_var.set(self._text["drop_invalid"])
        return "copy" if accepted else "refuse_drop"

    def select_folder(self) -> None:
        """Select a folder whose immediate supported images will be converted."""

        folder = filedialog.askdirectory(
            parent=self.root, title=self._text["select_folder"]
        )
        if folder:
            self._set_selected_inputs((folder,), "folder")

    def _set_selected_inputs(
        self, input_paths: tuple[str, ...] | list[str], kind: _InputSelectionKind
    ) -> None:
        self._hide_result_feedback()
        self._selected_input_paths = tuple(input_paths)
        self._selected_input_kind = kind
        self._refresh_input_summary()
        self._update_action_state()

    def _input_summary_text(self) -> str:
        if not self._selected_input_paths:
            return self._text["no_input_selected"]
        if self._selected_input_kind == "folder":
            folder = Path(self._selected_input_paths[0]).name
            return self._text["selected_folder"].format(folder=folder)
        if self._selected_input_kind == "mixed":
            return self._text["selected_items"].format(
                count=len(self._selected_input_paths)
            )
        if len(self._selected_input_paths) == 1:
            file_name = Path(self._selected_input_paths[0]).name
            return self._text["selected_file"].format(file=file_name)
        return self._text["selected_files"].format(
            count=len(self._selected_input_paths)
        )

    def _refresh_input_summary(self) -> None:
        self.input_summary_var.set(self._input_summary_text())

    def _output_summary_text(self) -> str:
        output_dir = self.output_dir_var.get().strip()
        if not output_dir:
            return self._text["output_same_as_source"]
        return self._text["output_custom"].format(path=output_dir)

    def _refresh_output_summary(self) -> None:
        self.output_summary_var.set(self._output_summary_text())

    def _on_output_directory_changed(self, *_: str) -> None:
        self._refresh_output_summary()

    def convert_selected(self) -> None:
        """Start conversion for the currently selected files or folder."""

        if not self._selected_input_paths:
            self.status_var.set(self._text["no_input_selected"])
            return
        self._start_conversion(self._selected_input_paths)

    def select_output_directory(self) -> None:
        """Choose where generated SVG files should be written."""

        folder = filedialog.askdirectory(
            parent=self.root, title=self._text["output_directory"]
        )
        if folder:
            self.output_dir_var.set(folder)

    def _start_conversion(self, input_paths: tuple[str, ...] | list[str]) -> None:
        if self._running:
            return
        try:
            options = self._build_conversion_options()
        except ValueError as error:
            self.status_var.set(self._text["invalid_options"])
            messagebox.showerror(
                self._text["invalid_options_title"], str(error), parent=self.root
            )
            return

        self._cancel_event.clear()
        self._hide_result_feedback()
        self._last_conversion_options = options
        self._set_running(True)
        self.progress.configure(mode="determinate", value=0, maximum=1)
        self.status_var.set(self._text["starting"])
        self._worker = Thread(
            target=self._run_conversion,
            args=(input_paths, options),
            daemon=True,
        )
        self._worker.start()
        self.root.after(_POLL_INTERVAL_MS, self._poll_events)

    def _run_conversion(
        self,
        input_paths: tuple[str, ...] | list[str],
        options: GuiConversionOptions | None = None,
    ) -> None:
        try:
            conversion_options = (
                options
                if options is not None
                else GuiConversionOptions(
                    mode="embed",
                    output_dir=None,
                    overwrite=False,
                    recursive=False,
                    embed_options=None,
                    vectorize_options=None,
                )
            )
            result = convert_paths(
                input_paths,
                output_dir=conversion_options.output_dir,
                overwrite=conversion_options.overwrite,
                recursive=conversion_options.recursive,
                mode=conversion_options.mode,
                vectorize_options=conversion_options.vectorize_options,
                embed_options=conversion_options.embed_options,
                progress_callback=self._report_progress,
                should_cancel=self._cancel_event.is_set,
            )
        except SVGConverterError as error:
            self._events.put(("error", error))
        except Exception as error:  # Keep unexpected worker failures visible in the UI.
            self._events.put(("error", error))
        else:
            self._events.put(("done", result))

    def _report_progress(self, progress: ConversionProgress) -> None:
        self._events.put(("progress", progress))

    def preview_selected(self) -> None:
        """Preview one file using an immutable snapshot of the visible settings."""

        if self._running:
            return
        if self._selected_input_kind != "files" or len(self._selected_input_paths) != 1:
            self.status_var.set(self._text["preview_select_one"])
            return
        try:
            options = replace(
                self._build_conversion_options(),
                preview_timeout=build_preview_timeout(self.preview_timeout_var.get()),
            )
        except ValueError as error:
            self.status_var.set(self._text["invalid_options"])
            messagebox.showerror(
                self._text["invalid_options_title"], str(error), parent=self.root
            )
            return
        self._cancel_event.clear()
        self._preview_active = True
        self._set_running(True)
        self.progress.configure(mode="indeterminate")
        self.progress.start()
        self.status_var.set(self._text["preview_starting"])
        self._worker = Thread(
            target=self._run_preview,
            args=(self._selected_input_paths[0], options),
            daemon=True,
        )
        self._worker.start()
        self.root.after(_POLL_INTERVAL_MS, self._poll_events)

    def _run_preview(self, input_path: str, options: GuiConversionOptions) -> None:
        try:
            result = create_preview(
                input_path,
                mode=options.mode,
                embed_options=options.embed_options,
                vectorize_options=options.vectorize_options,
                should_cancel=self._cancel_event.is_set,
                timeout=options.preview_timeout,
            )
        except PreviewCancelled as error:
            self._events.put(("preview_cancelled", error))
        except Exception as error:
            self._events.put(("preview_error", error))
        else:
            self._events.put(("preview_done", result))

    def _show_preview_result(self, result: _GuiPayload) -> None:
        if not isinstance(result, PreviewResult):
            return
        self._preview_active = False
        self._set_running(False)
        if self._cancel_event.is_set():
            self.status_var.set(self._text["preview_cancelled"])
            return
        self.status_var.set(self._text["preview_ready"])
        self._open_preview_window(result)

    def _show_preview_error(self, error: _GuiPayload) -> None:
        self._preview_active = False
        self._set_running(False)
        if isinstance(error, PreviewCancelled) or self._cancel_event.is_set():
            self.status_var.set(self._text["preview_cancelled"])
            return
        if isinstance(error, PreviewDependencyError):
            message = self._text["preview_missing_renderer"]
        elif isinstance(error, PreviewTimeoutError):
            message = self._text["preview_timed_out"]
        elif isinstance(error, Exception) and isinstance(
            error.__cause__, VectorizationDependencyError
        ):
            message = self._text["preview_missing_vectorize"]
        else:
            message = self._text["preview_error"].format(error=error)
        self.status_var.set(message)
        messagebox.showerror(self._text["preview"], message, parent=self.root)

    def _open_preview_window(self, result: PreviewResult) -> None:
        window = tk.Toplevel(self.root)
        window.title(
            f"{self._text['preview']}: {result.input_path.name} ({result.mode})"
        )
        content = ttk.Frame(window, padding=16)
        content.pack(fill=tk.BOTH, expand=True)
        for column in range(2):
            content.columnconfigure(column, weight=1)
        self._add_preview_image(
            content,
            0,
            result.source_png,
            self._text["preview_source"],
            result.source_size,
            result.input_bytes,
        )
        self._add_preview_image(
            content,
            1,
            result.rendered_png,
            self._text["preview_output"],
            result.output_size,
            result.svg_bytes,
        )
        note = self._text["preview_snapshot"]
        if result.animated:
            note += "\n" + self._text["preview_animation"]
        ttk.Label(content, text=note, wraplength=720).grid(
            row=3, column=0, columnspan=2, pady=(12, 0), sticky=tk.W
        )

    def _add_preview_image(
        self,
        parent: ttk.Frame,
        column: int,
        png: bytes,
        title: str,
        size: tuple[int, int],
        byte_count: int,
    ) -> None:
        ttk.Label(parent, text=title).grid(row=0, column=column, padx=8, pady=(0, 8))
        with Image.open(BytesIO(png)) as image:
            photo = ImageTk.PhotoImage(image, master=parent)
        label = ttk.Label(parent, image=photo, anchor=tk.CENTER)
        label.preview_image = photo  # type: ignore[attr-defined]
        label.grid(row=1, column=column, padx=8, sticky=tk.NSEW)
        details = self._text["preview_dimensions"].format(
            width=size[0], height=size[1], size=format_byte_size(byte_count)
        )
        ttk.Label(parent, text=details).grid(row=2, column=column, padx=8, pady=(8, 0))

    def _poll_events(self) -> None:
        if self._closing:
            return
        try:
            while True:
                kind, payload = self._events.get_nowait()
                if kind == "progress":
                    self._show_progress(payload)
                elif kind == "done":
                    self._show_result(payload)
                elif kind == "preview_done":
                    self._show_preview_result(payload)
                elif kind in ("preview_error", "preview_cancelled"):
                    self._show_preview_error(payload)
                else:
                    self._show_error(payload)
        except Empty:
            pass

        if self._worker is not None:
            self.root.after(_POLL_INTERVAL_MS, self._poll_events)

    def _show_progress(self, progress: _GuiPayload) -> None:
        if not isinstance(progress, ConversionProgress):
            return
        self.progress.configure(
            maximum=max(progress.total, 1), value=progress.completed
        )
        self.status_var.set(
            self._text["progress"].format(
                completed=progress.completed,
                total=progress.total,
                current=progress.input_path.name,
                converted=progress.converted,
                skipped=progress.skipped,
                failed=progress.failed,
            )
        )

    def _show_result(self, result: _GuiPayload) -> None:
        if not isinstance(result, BatchResult):
            return
        self._set_running(False)
        self._last_result = result
        self._render_result_feedback(result)
        message_key = "cancelled" if result.cancelled else "done"
        message = self._text[message_key].format(
            converted=result.success_count,
            skipped=result.skipped_count,
            failed=result.failure_count,
        )
        self.status_var.set(message)

    def _show_error(self, error: _GuiPayload) -> None:
        self._set_running(False)
        self._last_result = None
        self._result_output_folder = None
        self.result_title_var.set(self._text["result_failed"])
        self.result_summary_var.set(str(error))
        self.result_metrics_var.set("")
        self.result_output_var.set(self._text["result_no_output"])
        self.result_details_var.set("")
        self.open_output_button.configure(state=tk.DISABLED)
        self.result_frame.pack(fill=tk.X, pady=(12, 0), before=self.language_menu)
        self.status_var.set(self._text["error"])
        messagebox.showerror("SVGConverter", str(error), parent=self.root)

    def _render_result_feedback(self, result: BatchResult) -> None:
        self._result_output_folder = self._output_folder_for_result(result)
        self.result_title_var.set(self._text[result_status_key(result)])
        self.result_summary_var.set(format_result_counts(result, self._text))
        self.result_metrics_var.set(format_result_metrics(result, self._text))
        if self._last_conversion_options and self._last_conversion_options.output_dir:
            self.result_output_var.set(
                self._text["result_output_custom"].format(
                    path=self._last_conversion_options.output_dir
                )
            )
        elif result.converted or result.skipped:
            self.result_output_var.set(self._text["result_output_same_as_source"])
        else:
            self.result_output_var.set(self._text["result_no_output"])
        self.result_details_var.set(
            self._text["result_failures"].format(details=format_failure_details(result))
            if result.failed
            else ""
        )
        self.open_output_button.configure(
            state=tk.NORMAL if self._result_output_folder is not None else tk.DISABLED
        )
        self.result_frame.pack(fill=tk.X, pady=(12, 0), before=self.language_menu)

    def _output_folder_for_result(self, result: BatchResult) -> Path | None:
        if self._last_conversion_options and self._last_conversion_options.output_dir:
            folder = Path(self._last_conversion_options.output_dir)
            return folder if folder.is_dir() else None
        output_paths = [
            *result.converted,
            *(item.output_path for item in result.skipped),
        ]
        if not output_paths:
            return None
        folder = output_paths[0].parent
        return folder if folder.is_dir() else None

    def _hide_result_feedback(self) -> None:
        self._last_result = None
        self._result_output_folder = None
        result_frame = getattr(self, "result_frame", None)
        if result_frame is not None:
            result_frame.pack_forget()

    def reset_for_new_conversion(self) -> None:
        """Clear the completed result and return to the input-ready state."""

        if self._running:
            return
        self._selected_input_paths = ()
        self._selected_input_kind = None
        self._last_conversion_options = None
        self._hide_result_feedback()
        self.progress.configure(value=0, maximum=1)
        self._refresh_input_summary()
        self.status_var.set(self._text["ready"])
        self._update_action_state()

    def open_output_folder(self) -> None:
        """Open the most recent conversion's output folder in the OS file manager."""

        folder = self._result_output_folder
        if folder is None:
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except OSError as error:
            self.status_var.set(str(error))

    def _set_running(self, running: bool) -> None:
        self._running = running
        state = tk.DISABLED if running else tk.NORMAL
        self.files_button.config(state=state)
        self.folder_button.config(state=state)
        can_convert = not running and bool(self._selected_input_paths)
        self.convert_button.config(state=tk.NORMAL if can_convert else tk.DISABLED)
        self.preview_button.config(state=tk.DISABLED)
        self.cancel_button.config(state=tk.NORMAL if running else tk.DISABLED)
        self.convert_more_button.config(state=state)
        self.open_output_button.config(
            state=tk.NORMAL
            if not running and self._result_output_folder
            else tk.DISABLED
        )
        if running:
            for widget in self._settings_widgets:
                widget.configure(state=tk.DISABLED)
        else:
            self._worker = None
            self.progress.stop()
            self._update_option_state()

    def cancel_conversion(self) -> None:
        """Request a clean stop after the image currently being processed."""

        self._cancel_event.set()
        self.cancel_button.config(state=tk.DISABLED)
        key = "preview_cancelling" if self._preview_active else "cancelling"
        self.status_var.set(self._text[key])

    def close(self) -> None:
        """Wait asynchronously for worker cleanup before destroying Tk."""

        self._closing = True
        self._cancel_event.set()
        self._finish_close()

    def _finish_close(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            self.root.after(_POLL_INTERVAL_MS, self._finish_close)
            return
        self.root.destroy()

    def change_language(self, display_name: str | tk.StringVar) -> None:
        selected_name = (
            display_name.get()
            if isinstance(display_name, tk.StringVar)
            else display_name
        )
        self.locale = locale_for_display_name(selected_name, self.translations)
        self._refresh_text()

    def run(self) -> None:
        """Start the Tkinter event loop."""

        self.root.mainloop()


def run_gui() -> None:
    """Launch the SVGConverter desktop interface."""

    from multiprocessing import freeze_support

    freeze_support()
    SVGConverterApp().run()
