# Changelog

All notable changes to SVGConverter are documented in this file.

This project follows [Semantic Versioning](https://semver.org/) and uses
[Conventional Commits](https://www.conventionalcommits.org/).

## Unreleased

## 1.10.0 - 2026-12-30

### Added

- Optional time limit for previews: `timeout` in
  `svgconverter.preview_process.create_preview()`, `--timeout` in the preview
  command, and a field in the GUI's advanced settings. The default is no limit.

### Changed

- Embed mode copies the original image into the SVG in small chunks and checks
  the result without loading it. A 100 MiB BMP now needs about 2 MiB of extra
  memory instead of 500 MiB, and the SVG output is byte-identical.

### Fixed

- A damaged PNG no longer stops the rest of a batch. It is reported as a failure of
  that file.
- Batch conversion reports directories and files that cannot be read as per-file
  failures and converts the remaining images. Recursive scans no longer skip
  unreadable subfolders silently, and the CLI no longer exits with a traceback.
- Conversions no longer replace the input image when the output is the same file
  under another path spelling, a symlink, or a hard link. They fail with
  `InputPathError`, also when a batch output would replace another input.

## 1.9.0 - 2026-10-23

### Added

- Responsive Embed/Vectorize conversion previews and native file/folder dropping.
- Shared tracing presets, compact SVG output without coordinate rounding, and versioned JSON conversion reports.

### Fixed

- Validate generated SVG before replacing output and reject destructive animated-image preprocessing.
- Bundle and verify the Windows VTracer backend; require patched Pillow on supported newer Python versions.

## 1.8.2 - 2026-10-12

### Fixed

- Concurrent conversions no longer replace each other's SVG when overwrite is
  disabled. Filesystems without hard-link support use exclusive rename where
  available, preserving sequential conversion without replacing other outputs.

- The CLI accepts `--output-dir` for a single image file, with the same
  skip, overwrite, and failure reporting as batch conversion.

- TIFF preprocessing no longer reads the original raster bytes before decoding.
- SonarQube CI now waits for the Quality Gate and reports failed gates as job
  failures.

### Changed

- Simplified output publication, raster re-encoding decisions, and GUI button
  state handling without changing conversion behavior.
- Documented the reviewed local path design choices for Sonar's S8707 rule.

## 1.8.1 - 2026-10-07

### Changed

- Embed mode now stores TIFF inputs as lossless PNG, using the first page of
  multi-page files, instead of embedding the original TIFF bytes. PNG embed
  options also apply to TIFF inputs.

### Fixed

- Images above Pillow's decompression-bomb pixel limit are now reported as
  per-file conversion failures instead of aborting the whole batch.
- Embedded SVG dimensions now honour EXIF orientation, so rotated photos are no
  longer shrunk and letterboxed; re-encoded rasters apply the orientation
  before resizing.
- TIFF conversions now display in browsers that cannot render `image/tiff`,
  such as Chrome and Firefox.

## 1.8.0 - 2026-09-17

### Added

- Reworked the GUI into an explicit select, configure, and convert workflow.
- Grouped general, embed, and vectorize controls into sections that open when
  needed.
- Added mode descriptions that say what each mode produces, plus inline guidance
  for advanced settings in Traditional Chinese, English, and Japanese.
- Added inline completion feedback with batch counts, conversion metrics,
  output-folder access, and a reset action for converting more images.

### Changed

- Selecting files or a folder no longer starts conversion immediately; users
  now confirm settings and start conversion explicitly.
- GUI documentation now explains raster embedding, vector paths, and advanced
  option trade-offs in plain language.

## 1.7.2 - 2026-09-17

### Added

- Added Windows CI coverage for an installed CLI conversion and validation of
  the generated SVG document.

### Changed

- Documented the accepted design-choice dispositions for the three Sonar S8707
  findings and the `allowed_root` boundary for untrusted integrations.

### Fixed

- Corrected the Python API batch examples in both README files to report the
  `BatchResult` returned by `convert_paths()`.

## 1.7.1 - 2026-09-14

### Added

- Optional `allowed_root` path boundaries for the Python API, batch conversion,
  facade, and CLI, including symlink-aware validation for untrusted integrations.

### Changed

- Refactored batch candidate planning and execution into focused helpers without
  changing the default local path behavior.
- Documented the local filesystem trust model and secure integration guidance.

### Fixed

- Removed redundant Pillow exception handling and clarified the related test
  assertion.

## 1.7.0 - 2026-09-13

### Added

- SonarQube Cloud analysis with imported pytest coverage and pull request
  Quality Gate reporting.
- Maintainer documentation for SonarQube Cloud setup, baseline review, and
  rollout.

### Changed

- Split GitHub Actions into focused quality, build, SonarQube, and release
  workflows.

## 1.6.0 - 2026-09-13

### Added

- GUI controls for embed/vectorize modes, output directories, overwrite and
  recursive conversion, plus embed optimization and common vectorize options.
- CI coverage reporting with an 85% minimum and Pyright static type checking.
- README workflow overview and mode-selection examples for faster project
  evaluation.

### Changed

- Split core conversion models, errors, raster embedding, vectorization, and
  batch processing into focused modules while keeping the public API stable.
- Stage embed and vectorize outputs before atomically replacing the destination,
  preserving existing SVGs when a conversion fails.

## 1.5.0 - 2026-08-12

### Added

- GUI file selection, non-blocking batch progress, cancellation, and per-file
  failure details.
- Windows CI builds a standalone GUI executable and attaches it to tagged
  GitHub Releases.

### Changed

- Batch API callers can receive per-file progress updates and request a clean
  cancellation between files.

## 1.4.0 - 2026-08-12

### Added

- WebP, BMP, and TIFF input support in embed and vectorize modes, including
  correct self-contained data URI MIME types.
- Opt-in recursive directory conversion that preserves nested output paths.
- Multi-input batch conversion through the Python API and CLI.
- Opt-in embed raster preprocessing for downscaling, JPEG quality, and PNG
  compression/optimization.

### Changed

- Batch conversion now reports converted, skipped, and failed items; existing
  SVG outputs are skipped unless overwrite is explicitly requested.
- Conversion metrics report source, embedded-raster, and SVG byte sizes.

## 1.3.0 - 2026-08-10

### Added

- Optional VTracer-backed `vectorize` mode for actual SVG path generation.
- Vectorize CLI controls for colour handling, curve fitting, and output detail.
- GitHub Flow guidance and a separate maintainer release guide.

### Changed

- User README files now focus on usage and conversion behavior rather than
  maintainer release operations.

## 1.2.0 - 2026-08-10

### Added

- Installable `src/svgconverter` package, public Python API, and CLI.
- Separate `svgconverter-gui` command and package-safe localization resources.
- Automated tests, Ruff checks, package build checks, and CI.
- A tag-driven PyPI Trusted Publishing workflow.

### Changed

- Clarified that the current conversion mode embeds raster bytes in SVG; it
  does not produce vector paths.
- PNG and JPEG data URIs now use their actual MIME types.
