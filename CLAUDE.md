# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

VORTUP is a PyQt5 GUI that controls the UC Davis SLO-OCT instrument. It is built on the [vortex](https://www.vortex-oct.dev/) OCT engine (`vortex_oct_cuda12x`), with an Alazar digitizer for acquisition, NI-DAQmx for galvo and strobe output, CUDA (cupy) for processing, and a serial-connected laser source. The target is Windows with Python 3.10/3.12. Real hardware has not been tested on Linux. On Linux, `FILE_ACQUISITION` mode (replaying a uint16 spectra file) is the only way to run the engine.

## Commands

```bash
pip install -r requirements.txt          # pulls vortex from --extra-index-url https://vortex-oct.dev/stable
python OCTUiParams.py --create           # write default config to ~/.octui/octui.conf (seeded from ./octui.conf)
python OCTUi.py                          # run the application (reads ~/.octui/octui.conf)
python OCTShow.py [file.npy]             # view a saved volume (file dialog if no file given)
```

Linting (config in `pyproject.toml`; generated `Ui_*.py` files are excluded):

```bash
pip install -r requirements-dev.txt
ruff check .              # bugs, print()/commented-out code, deprecations, import order
ruff check --fix .        # apply safe autofixes
ruff format .             # format code
mypy .                    # type check (vortex/cupy/PyQt5 imports are skipped)
pre-commit install        # run ruff on every commit
```

`OCTShow.py` is a standalone viewer for volumes saved by OCTUi. The saved `.npy` holds raw uint16 spectra, shape `(volumes, bscans, ascans, samples, 1)`, so it reprocesses them with vortex's `CUDAProcessor`, set up as in `VtxBaseEngine` (shared `spectral_filter()`) and using the sibling `.conf`. It shows the result in the same widgets as OCTUi by wrapping the volume in a host "endpoint" (`HostVolumeEndpoint`).

**Depth slab**: S on a cross-section, then two clicks, chooses a depth slab, i.e. rows of the A-scan. `UCDNumpyImageWidget` (`ucdplots/imagewidget.py`) stores it in data rows (`slab`) and emits `new_slice(r0, r1)`. Home emits `slice_cleared`. The helpers apply the slab to the en face (`section`) and to the A-scan plot (`TraceWidget.set_samples`), but not to the raw spectra plot, which is in k-space.

There is no test suite or build step. `TestPlotWidget.py`, `*_example.py`, `myqt_app.py`, `scan_explorer.py` and `Galvo.py` are standalone scripts and manual test harnesses, run directly with `python <file>`.

`OCTUi.py` calls `git describe` on this repo at startup (GitPython), so it must run from a git checkout.

### Qt Designer files

Each `Foo.ui` has a generated `Ui_Foo.py` (pyuic5). Never hand-edit a `Ui_*.py` file. Edit the `.ui` file and regenerate:

```bash
pyuic5 Foo.ui -o Ui_Foo.py
```

The hand-written widget class (`Foo.py`) inherits from both the Qt base class and `Ui_Foo`, then calls `self.setupUi(self)`.

## vortex-tools dependency and `ucdplots`

vortup uses the official `vortex_oct_tools==0.4.0` package (pinned in `requirements.txt`, imported as `vortex_tools`). From it, vortup uses only `vortex_tools.ui.backend.base.BaseImageWidget`, plus `vortex_tools.scan` in `testing/scan_explorer.py`.

The image widgets live in vortup's own `ucdplots/` package. It was moved in from the UC Davis fork of vortex-tools (`C:\work\pkgs\vortex-tools`, gitlab.com/djsperka/vortex-tools, commit c4050e4), so the fork is no longer needed:
- `ucdplots/imagewidget.py`: `UCDNumpyImageWidget` (contrast keys, percentile auto-contrast, depth slab), `PlotCmdStates`, `image_histogram`. It subclasses upstream's `BaseImageWidget`.
- `ucdplots/keyhelp.py`: `KeyHelp`, `KeyHelpMixin` (the `?`/F1 overlay and status-bar summary).
- `ucdplots/display.py`: `RasterEnFaceWidget`, `CrossSectionImageWidget` and the other endpoint widgets, always based on `UCDNumpyImageWidget`. Upstream's `display.py` picks its base class at import time, so it can't be reused. The raster en face also draws the scan's leading edge.

Import these from `ucdplots`, never from `vortex_tools.ui.display`/`keyhelp`/`backend.ucdqt`. Changes to the plot widgets go in `ucdplots/`. vortex-tools is BSD-3-Clause, and `ucdplots/LICENSE` must stay with the code.

## Architecture

**Entry point: `OCTUi.py`** (`OCTUi` QObject). It owns the main window (`OCTUiMainWindow`), the parameters (`OCTUiParams`), one `ScanGUIHelper` per configured scan, and the engine (`VtxEngine`). On each Start it builds a new engine and replaces the plot widgets in `stackedWidgetDummy`.

**Parameters** (`OCTUiParams.py`, `VtxEngineParams.py`, `ScanParams.py`): dataclasses serialized to JSON.
- `vtx: VtxEngineParams` holds hardware and engine settings. It is edited in `VtxEngineParamsDialog`.
- `scn: ScanParams` holds `current_index` plus a `scans` dict mapping a name to `RasterScanParams | AimingScanParams | LineScanParams | GalvoTuningScanParams`.
- `settings` holds per-scan plot settings such as ranges and ylims, as returned by `helper.getSettings()`.
- `data_root` is the folder chosen in the "Saving Volume Data" box (`SaveVolumeGroupBox`). It is `""` when not set, which is also how config files written before this field existed load.
- `_octui_decoder.from_dict` works out which dataclass to build **from the set of keys present**. If you add or rename a field on a params dataclass, update the matching key-set check and constructor call in the decoder. Otherwise old config files will load as plain dicts or will raise errors.
- Setters mark the params dirty. On close the app offers to save.

**Scan GUI helpers** (`ScanGUIHelper.py` and its subclasses `RasterScanGuiHelper.py`, `AimingScanGUIHelper.py`, `LineScanGUIHelper.py` and `GalvoTuningScanGUIHelper.py`, created by `scanGUIHelperFactory.py`, which dispatches on the params type). Each helper connects one scan type to the engine:
- `edit_widget` is created in `__init__` (from `ScanConfigWidget.py` and the `*ScanConfigWidget.ui` files). It is shown before the engine starts.
- `createEngineComponents(params, samples_per_record)` is called by `VtxEngine` at engine build time. It creates the `FormatPlanner`, the endpoints (null, storage, spectra, ascan) and the plot widget, wrapped in `ScanGUIHelperComponents`. Until this runs, `helper.components` raises an error.
- `getScan()` returns a configured vortex scan. Each helper is given a unique bit flag (`1 << index`), which goes into `marker.Flags` so the formatter routes each block to the correct helper's endpoints.
- `getStrobe()` optionally returns a strobe, which is added to the engine's strobe list.
- Adding a new scan type means adding a params dataclass, a decoder branch, a factory branch, a helper subclass and a config widget/.ui.

**Engine** (`VtxBaseEngine.py` → `VtxEngine.py`):
- `VtxBaseEngine` builds acquisition according to `AcquisitionType`. `ALAZAR_ACQUISITION` uses an Alazar card with an external K-clock and AuxIO trigger out. `FILE_ACQUISITION` uses `FileAcquisition` looping over `cfg.input_file` and has no galvo. Both modes use the same `CUDAProcessor` with dispersion, so an NVIDIA GPU is always required. `VtxBaseEngine` also builds the galvo `DAQmxIO`.
- Because processing is always CUDA, the ascan endpoint is always a device endpoint (`StackDeviceTensorEndpointInt8`, see `ScanGUIHelper._createAscanEndpoint`) and its tensor is a cupy array. Spectra endpoints are host endpoints, and their tensors are numpy arrays. Code that reads an ascan endpoint should reduce on the GPU under `with endpoint.stream:` and transfer with `.get()`. Only `TraceWidget`, which is given both kinds of endpoint, needs to check the array type.
- `VtxEngine` assembles the `EngineConfig`. Every helper's format planner and endpoints are added up front, and switching scan type while running only calls `scan_queue.interrupt(helper.getScan())` (`OCTUi.connectCurrentScan`). Strobes always include `VolumeStrobe(7)`.
- Changing dispersion while running goes through `VtxEngine.update_dispersion`.

**Volume saving** (`OCTUi.volumeCallback` / `volumeCallback2`):
- The null endpoint's volume callback (`volumeCallback`) only calls `helper.volume()`.
- The storage endpoint's volume callback (`volumeCallback2`) does all the saving work:
  - If saving was requested, it opens `SimpleStackUInt16` storage under `<data root>/<YYYY-MM-DD>/<timestamp>.npy` and writes the current params next to it as `.conf`.
  - On later volume ends, it counts saved volumes and closes the storage when done.
- vortex calls an endpoint's volume callback at the volume boundary, after that endpoint has written the volume that just ended and before it writes the next one, even when one block holds both. Opening the storage in the null endpoint's callback instead would put the end of the finished volume into the file, and the same volume end would then count it as saved.
- The current branch also contains a hack that dumps the spectra tensor to `<timestamp>.dat` when the storage is opened. This is the volume that just ended, not the first saved one.

**Logging**: there are two systems.
- App code (`OCTUi`, `OCTUiParams`, `VtxEngine`, `VtxBaseEngine`, `ScanGUIHelper` and subclasses) uses Python `logging.getLogger(...)`, configured by `OCTUi.setup_logging()`.
- vortex components (`Engine`, acquisition, processors, `DAQmxIO`, `FormatPlanner`, endpoints, storage) take a C++ spdlog logger from `vortex.get_console_logger(name, level)`. It writes straight to stderr and ignores Python logging config.
- vortex loggers have `.warn()` but **no `.warning()`**. Their levels run the opposite way to Python's: 0 = trace, 1 = debug, 2 = info, 3 = warn, so lower means more verbose. The `log_level` engine setting uses this vortex scale and controls both systems: `VtxEngine` passes it to every vortex component (including scan helpers via `helper.log_level`), and `OCTUi._applyLogLevel()` maps it to the Python root level with `VtupUtilities.python_log_level`.

**Hardware helpers**: `LaserSource.py` (a `serial.Serial` subclass used as a context manager; Start refuses to run if the laser is off, Alazar mode only), `DAQConst.py` (Alazar channel mapping), `Galvo.py` and `setmzi.py` (standalone utilities).

## Config and data files in the repo

`octui.conf` is the seed config. `*-tupper-*.conf/.txt` and `profiler*.log*` are reference logs and configs from the instrument. Set `save_profiler_data` to write `profiler.log` (through `VORTEX_PROFILER_LOG`). It can be analyzed with the vortex profiler tool (`--statistics`).

# Package Documentation
- We use `vortex` (installed in `C:\Users\User\.conda\envs\vor2x-3.12\Lib\site-packages\vortex`).
- Before writing code using `vortex`, inspect its source code, type stubs (`.pyi`), or docstrings in `.venv` rather than guessing APIs.

