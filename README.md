# VORTUP: Instrumentation software for the SLO-OCT device at EyePod

VORTUP controls the UC Davis SLO-OCT instrument: it acquires, processes, displays and saves swept-source OCT data.


## Table of contents

* [Overview](#overview)
* [Hardware](#hardware)
* [Installation](#installation)
* [Settings](#settings)
  * [Engine Parameters dialog](#engine-parameters-dialog)
  * [Dispersion](#dispersion)
* [Operation](#operation)
  * [Starting and stopping](#starting-and-stopping)
  * [Save and Load settings](#save-and-load-settings)
  * [Show scan pattern](#show-scan-pattern)
  * [Scan types](#scan-types)
  * [Saving volumes](#saving-volumes)
  * [Plot key commands](#plot-key-commands)
* [Known issues and limitations](#known-issues-and-limitations)
* [Getting help](#getting-help)
* [License](#license)
* [Acknowledgments](#acknowledgments)


## Overview

VORTUP is a PyQt5 application built on [vortex](https://www.vortex-oct.dev/), an open-source library for real-time OCT engines. You choose a scan pattern, configure it, and press **Start**. The OCT engine then:

* acquires raw spectra with an Alazar digitizer, which is clocked by the laser's k-clock and triggered by the laser's sweep trigger;
* drives the X/Y galvanometer mirrors, and outputs synchronization strobes, through a National Instruments (NI-DAQmx) card;
* processes the spectra into A-scans on an NVIDIA GPU (CUDA), including DC subtraction, windowing, dispersion correction and FFT;
* displays live plots for the current scan: en face images, cross-sections (B-scans), A-scan profiles and raw spectra;
* saves raw spectra volumes to disk on request.

There are four scan types: **Raster** (volume imaging), **Aiming** (two orthogonal lines for positioning), **Line** (one line repeated, with an optional trigger pulse) and **Galvo Tuning** (for calibrating the galvo delay). You can switch between scan types while the engine is running.

The main window contains:

* **File menu**: save the current settings, or load settings from a file. See [Save and Load settings](#save-and-load-settings).
* **View menu**: plot the selected scan type's pattern. See [Show scan pattern](#show-scan-pattern).
* **Scan Configuration**: a *Scan type* selector and the parameters for the selected scan.
* **Engine Configuration**: opens the [Engine Parameters dialog](#engine-parameters-dialog).
* **Start** / **Stop**: start and stop the OCT engine.
* **Dispersion**: dispersion correction coefficients, which can be changed while running.
* **Saving Volume Data**: the data folder and the volume-saving buttons.
* **Plot area** (right side): live plots for the current scan. It is empty until the engine is started.
* **Status bar**: the date and time, and the engine status (`Active: blk_util … disp_blks … inflight_blks …` while running). While running it also shows the timing of the scan being output, for example `raster: 2.50 µs/A-scan · 623.0 ms/volume (1.61 vol/s)`. The time per volume includes the flyback between B-scans; hover over it for the number of sweeps and acquired A-scans per volume. It updates when a scan is sent to the engine (at **Start** and when you switch scan type), so edits to a scan's settings show once they take effect.

<!-- TODO: add an updated, annotated screenshot of the main window here. -->

There are two related tools:

* **OCTShow** (`python OCTShow.py`) is a viewer for volumes saved by VORTUP. It reprocesses the saved spectra and shows them with the same plots and key commands. See [Viewing saved volumes](#viewing-saved-volumes).
* **File acquisition** mode replays a saved spectra file through the engine instead of the Alazar card. It needs no laser, digitizer or galvos (a GPU is still needed). It is useful for testing and for running on a machine away from the instrument.


## Hardware

VORTUP expects the following hardware:

| Component | Details |
|---|---|
| Swept-source laser | Provides the sweep trigger and the k-clock. It is connected by USB serial (9600 baud) on the COM port set in the engine settings. At Start the app checks that the laser is on, and refuses to start if it is not. The app never turns the laser on or off itself. |
| Alazar digitizer | The current instrument uses an ATS9373. Acquisition uses the external k-clock, an external trigger, one input channel and the AUX I/O port. |
| NI-DAQmx card | Device `Dev1` (the name in NI-MAX). Two analog outputs drive the galvos, and one digital port provides the strobes. |
| Galvanometer scanners | Slow (Y) and fast (X) axes, driven by the NI analog outputs. |
| NVIDIA GPU | Required in all modes, including file acquisition. CUDA 12. The current instrument uses an RTX 4080 SUPER. |
| OCT detector | Balanced detector output to the Alazar input channel. |

### Connections

| From | To | Purpose |
|---|---|---|
| Laser sweep trigger | Alazar **TRIG IN** | Starts each A-scan record. A trigger range of 0 mV means a TTL trigger. |
| Laser k-clock | Alazar **ECLK** (external clock) | Sampling clock, linear in wavenumber. *trig(ext)/sweep* sets the number of k-clock edges per sweep. |
| Detector output | Alazar channel **A** | OCT interferogram. 50 Ω, DC coupled, 400 mV range. |
| Alazar **AUX I/O** | NI **PFI12** | The Alazar card passes the sweep trigger out on AUX I/O. On the NI card it becomes the sample clock for the galvo and strobe outputs, so they stay synchronized with acquisition (one output sample per A-scan). |
| NI `Dev1/ao0` | Slow-axis galvo driver | Slow (Y) scan waveform. |
| NI `Dev1/ao1` | Fast-axis galvo driver | Fast (X) scan waveform. |
| NI `Dev1/port0`, line 7 | External equipment | **Volume strobe**: one pulse at the start of each volume. It is always enabled when strobes are enabled. |
| NI `Dev1/port0`, line *n* | External equipment (e.g. a flash) | **Line scan event strobe**, on the line set in the line scan's *device line#*. See [Trigger+Save](#triggersave-strobe-pulse-and-save). |

```
                 sweep trigger                     ┌──────────────┐
  ┌─────────┐ ──────────────────► TRIG IN          │              │
  │  Swept  │    k-clock                           │    Alazar    │  AUX I/O (trigger out)
  │ source  │ ──────────────────► ECLK             │   digitizer  │ ─────────────┐
  │  laser  │                                      │              │              │
  └────┬────┘    detector signal ─► CH A           └──────┬───────┘              │
       │ USB serial (status)                              │ PCIe                 ▼
       ▼                                                  ▼               ┌─────────────┐
  ┌──────────────────────────────────────────────────────────────┐        │  NI-DAQmx   │
  │                  PC running VORTUP + NVIDIA GPU               │ ◄────► │  Dev1       │
  └──────────────────────────────────────────────────────────────┘        │  PFI12 clk  │
                                                                          └──┬────┬───┬─┘
                                                                     ao0 slow│ ao1│   │port0
                                                                             ▼ fast▼   ▼
                                                                        galvo drivers  strobes
                                                                                       (line 7 = volume)
```

The NI channel names and the clock terminal are settings (see [Galvo](#galvo) and [Strobe](#strobe)), so you can wire them differently if you change the settings to match.

In file acquisition mode there is no Alazar, galvo or strobe output, and no laser check.

`setmzi.py` is a separate utility that sets the laser's MZI delay over the serial port: `python setmzi.py <mzi_ns> [--port COM3]`.


## Installation

Requirements:

* Windows, with Python 3.10 or 3.12. Hardware has not been tested on Linux. On Linux, only file acquisition works.
* NVIDIA driver and CUDA 12.
* AlazarTech driver (ATS-SDK) for the digitizer.
* NI-DAQmx driver.

The app reports its version with `git describe` at startup, so it must be run from a git clone:

```
git clone https://github.com/djsperka/vortup
cd vortup
pip install -r requirements.txt
```

`requirements.txt` installs vortex and the released `vortex_oct_tools` package from the vortex package index (`https://vortex-oct.dev/stable`). The image widgets and [plot key commands](#plot-key-commands) are in VORTUP's own `ucdplots` package, which builds on `vortex_oct_tools`, so no other install is needed.

### Initial configuration file

The app reads its settings from `~/.octui/octui.conf`. To create it, run this once from the folder where the code is installed. It copies the seed configuration `octui.conf` from the repository:

```
python OCTUiParams.py --create
```

Then start the application:

```
python OCTUi.py
```

When you close the main window, the app asks whether to save any changed settings (engine parameters, scan parameters, dispersion, data folder, and plot ranges) back to `~/.octui/octui.conf`. You can also save or load settings at any time from the **File** menu (see [Save and Load settings](#save-and-load-settings)).


## Settings

### Engine Parameters dialog

Click **Engine Configuration** to open the *OCT Engine Parameters* dialog. It can only be opened while the engine is stopped. Changes take effect when you click **OK**, and are used the next time the engine is started.

<!-- TODO: add an updated screenshot of the OCT Engine Parameters dialog here. -->

The "Typical" column shows the values in use on the instrument.

#### Acquisition

These settings configure the Alazar card.

| Setting | Meaning | Typical |
|---|---|---|
| **sweep/s** | Laser sweep (A-scan) rate. It is also the sample rate of the NI galvo and strobe outputs, which are clocked by the sweep trigger. | 400000 |
| **trig(ext)/sweep** | Number of k-clock edges (samples) per sweep. This sets the record length (rounded to the card's alignment). | 1024 |
| **trigger range (mV)** | Full-scale range of the trigger input. 0 means TTL. See the Alazar documentation. | 0 |
| **trigger level fraction** | Trigger threshold, as a fraction of the trigger range. | 0.1 |
| **trig dly(samples)** | Delay between the trigger and the start of the record, in samples. | 127 |
| **use internal trigger clock** | Sample with the Alazar's internal clock instead of the k-clock on ECLK. When checked, *int clock rate* and *trig(int)/sweep* are enabled and *ext clock level %* is disabled. *Not tested.* | unchecked |
| **int clock rate** | Internal sampling clock rate (samples/s). Only used with the internal clock. See the Alazar documentation for allowed values. | 500000000 |
| **trig(int)/sweep** | Samples per sweep when using the internal clock. In file acquisition mode, this must equal the number of samples per A-scan in the input file. | 1280 |
| **ext clock level %** | Threshold for the external (k-clock) clock, as a percentage. | 50 |
| **input channel** | Alazar input channel for the OCT signal (A–D). | A |
| **input range (mV)** | Input range of that channel. *The ATS9373 only accepts the 400 mV range.* | 400 |
| **Laser COM port** | Serial port of the laser, e.g. `COM3`. If left blank, the laser-on check at Start is skipped. | COM3 |

#### Memory/processing

These settings tune GPU and system memory use. A-scans are acquired and processed in *blocks*. Each block is filled with newly acquired data, processed on the GPU, then formatted and passed to the plots (and to disk when saving). Ideally the engine should process 50–200 blocks per second (block rate = sweep/s ÷ Ascan/block). The rate can be checked with the profiler: check *Save profiler data*, then run the [vortex profiler tool with `--statistics`](https://www.vortex-oct.dev/rel/v0.5.1/doc/develop/profiler/#statistics).

| Setting | Meaning | Typical |
|---|---|---|
| **Ascan/block** | A-scans per block. It also sets the length of the DC-subtraction averaging window (2 × Ascan/block). | 4000 |
| **blocks to allocate** | Total number of blocks allocated. | 128 |
| **preload count** | Number of blocks queued before the engine starts. This is also the NI output buffer depth. | 32 |
| **process slots** | Number of blocks the GPU can process at the same time. | 2 |

#### Galvo

The galvanometers are driven by NI analog outputs. The checkbox in the *Galvo* title turns the galvo outputs on (checked) or off (unchecked). The engine runs without them, but the mirrors won't move.

| Setting | Meaning | Typical |
|---|---|---|
| **Delay(s)** | Galvo delay, in seconds: the time between a voltage being output and the mirror reaching that position. The galvo waveform is sent early by this amount (rounded to whole A-scans). Measure it with the [Galvo Tuning](#galvo-tuning) scan. | 0.000105 |
| **SLOW units/V** | Scan units per volt on the slow axis. Scan extents are given in scan units, so this sets the scan size. | 2.5 |
| **SLOW limits(V)** | Minimum and maximum output voltage on the slow axis. | -3, 3 |
| **FAST units/V** | Scan units per volt on the fast axis. | 2.5 |
| **FAST limits(V)** | Minimum and maximum output voltage on the fast axis. | -3, 3 |
| **clock source** | NI terminal that receives the sweep trigger from the Alazar AUX I/O, used as the output sample clock. | pfi12 |
| **SLOW axis device** | NI analog output channel (`device/channel`) for the slow axis. | Dev1/ao0 |
| **FAST axis device** | NI analog output channel for the fast axis. | Dev1/ao1 |
| **max velocity (units/s)** | Galvo velocity limit for both axes, in scan units per second. vortex plans the flyback between B-scans and the corners of each scan so they stay within this limit and the acceleration limit. | 32000 |
| **max accel (units/s²)** | Galvo acceleration limit for both axes, in scan units per second². | 8e7 |

Each scan is planned for the engine's **sweep/s** rate (one galvo sample per sweep). vortex plans the whole galvo path within the two limits above and within each axis's voltage range: *limits(V)* × *units/V*, for example ±3 V × 2.5 = ±7.5 scan units. The whole path includes the A-scans, the flyback between B-scans, the return to the start of the volume, and switches between scans. Without the position limit, flyback that overshoots would be clipped by the NI output without warning. Higher limits give shorter flyback and faster volumes, but the mirrors must be able to follow. *sweep/s* must be the laser's actual sweep rate: the galvo output is clocked by the laser, so a wrong value scales the real velocity by the error, and the real acceleration by its square.

A scan that cannot fit these limits is refused, and the log says why (for example `axis 0 violated lower position limit during motion planning: -9.70 < -7.5`):

* **Start** does not start the engine.
* Switching to that scan type while running keeps the current scan running and selects it again. To fix the refused scan, stop the engine, select it, and change its settings.
* The [scan pattern window](#show-scan-pattern) shows the message.

To make a scan fit, reduce its extent, increase its A-scans per B-scan (slower lines need less room to stop), or raise the acceleration limit. Stopping from speed v at acceleration a takes v²/(2a) of travel beyond the end of each line. Settings files from before these two settings existed get the limits their scans were effectively run with. Those are vortex's defaults (8000 units/s and 5e6 units/s²) scaled to the sweep rate: ×(sweep/s ÷ 100000) for velocity and the square of that for acceleration, which is 32000 and 8e7 at 400000 sweeps/s. Their scans therefore don't change. To calibrate the limits for your galvos, see the `galvo_tuner.py` demo in vortex.

#### Strobe

Strobes are digital pulses generated by the engine in step with the scan, for synchronizing other equipment. The checkbox in the *Strobe* title turns the strobe outputs on or off. When strobes are on, line 7 always carries a volume strobe (one pulse per volume). The line scan can add an [event strobe](#triggersave-strobe-pulse-and-save).

| Setting | Meaning | Typical |
|---|---|---|
| **clock source** | NI terminal used as the strobe sample clock. Normally the same terminal as the galvo clock. | pfi12 |
| **out device** | NI digital port for the strobes. A port has 8 lines (0–7). Each strobe chooses its line. | Dev1/port0 |

#### Other

| Setting | Meaning |
|---|---|
| **log level** | Verbosity of the console log, for both the vortex engine components and the app. *Lower is more verbose*: 0 = trace, 1 = debug, 2 = info, 3 = warnings, 4 = errors. |
| **Save profiler data** | Write engine profiling data to `profiler.log` in the current working directory, for analysis with the [vortex profiler tool](https://www.vortex-oct.dev/rel/v0.5.1/doc/develop/profiler/). |
| **Use file acquisition** | Replay a saved spectra file instead of acquiring from the Alazar card. There is no galvo output, strobe output or laser check. |
| **Select** / **File:** | Choose the input `.npy` file for file acquisition. It holds raw uint16 spectra. Set *trig(int)/sweep* to the file's samples per A-scan. |

### Dispersion

The **Dispersion** group in the main window sets the dispersion correction coefficients, which correct wavelength-dependent phase distortion:

| Setting | Meaning |
|---|---|
| **C2 (s\*\*2/m) x10e-6** | Second-order coefficient ("linear chirp", or group velocity dispersion), in units of 10⁻⁶ s²/m. |
| **C3 (s\*\*3/m) x10e-9** | Third-order coefficient ("quadratic chirp", or third-order dispersion), in units of 10⁻⁹ s³/m. |

Each box takes a value from -1000 to 1000, with 2 decimal places. You can type a value, or put the cursor on a digit and use the up/down arrow keys or the mouse wheel to change that digit.

While the engine is running, a change is applied right away to the processing (after you press Enter or leave the box). Watch the cross-section sharpen as you adjust. When stopped, the values are used at the next Start. Dispersion is saved with the other settings when you close the app.


## Operation

### Starting and stopping

1. Turn on the laser (in Alazar mode).
2. Choose the *Scan type* and set its parameters (see [Scan types](#scan-types)).
3. Click **Start**. The app:
   * checks that the laser is on. If it is off, or can't be reached on its COM port, an error is logged and the engine is not started. Fix the problem and press Start again.
   * builds the engine and shows the plots for the current scan.

   While running, *Engine Configuration* and *Start* are disabled, and the *Saving Volume Data* buttons are enabled.
4. Click **Stop** to stop the engine. Closing the main window also stops it.

Choosing a different *Scan type* while the engine is running switches to that scan at once, without restarting. The plot area switches to that scan's plots.

**Extents** are entered as `min,max` (e.g. `-1.3,0.7`), or as a single value `v`, which means `-v,v`. They are in scan units, which are converted to galvo volts with the *units/V* settings.

### Save and Load settings

The **File** menu saves the current settings or loads a saved set. The settings are the engine parameters, the parameters of every scan type and the selected scan type, the dispersion, the data folder, and the plot settings (y limits and contrast).

| Menu item | Shortcut | Action |
|---|---|---|
| **Save settings** | Ctrl+S | Save the current settings to `~/.octui/octui.conf`, overwriting it. These are the settings used the next time the app starts. |
| **Save settings as...** | Ctrl+Shift+S | Save the current settings to a file you choose. The dialog opens in `~/.octui`, with the name `octui-saved-YYYY-MM-DD-hhmm.conf` (the current date and time) filled in. You can edit the name or choose another folder before saving. `octui.conf` is not changed. |
| **Load settings from file...** | Ctrl+O | Choose a settings file (the dialog opens in `~/.octui`) and replace the current settings with it. |

Loading settings:

* Is only available while the engine is stopped. The menu item is disabled while it runs.
* If the current settings have unsaved changes, the app first asks whether to save them to `octui.conf` (**Save**), drop them (**Discard**), or not load (**Cancel**).
* Updates the main window from the file: the scan types and their parameters, the selected scan type, the dispersion and the data folder. The log level takes effect at once. The plot settings take effect at the next **Start**. The plots from the previous run are cleared.
* Does not change the file that **Save settings** writes. It is still `octui.conf`. The loaded settings count as unsaved changes, so when you close the app it asks whether to save them to `octui.conf`.
* If the file can't be read as a settings file, shows an error and leaves the current settings unchanged.

Any `.conf` file in this format can be loaded, including the `.conf` files written next to saved volumes (see [Saving volumes](#saving-volumes)). This restores the settings used for a recording.

### Show scan pattern

**View → Show scan pattern...** opens a window that plots the pattern of the scan type selected in *Scan Configuration*, using the values shown there. You don't need to press Start first. The plot is made from the scan that vortex would be given if the scan started now. Use it to check the extents, angle and direction of a scan.

* **Space** tab: the path in x and y. Each A-scan is marked with an x, coloured by when it is acquired: dark blue at the start of the volume, yellow at the end (see the colorbar). The pink line is the full scan path. The red dot marks the first A-scan. Black dots show the flyback between B-scans, when nothing is acquired. The legend at the upper right lists these symbols. Large scans show only every k-th B-scan (with all of its A-scans), and the title says so. Zoom in with the toolbar to see the individual marks.
* **Time** tab: position, velocity and acceleration of each axis over one volume. Acquired stretches are shaded. Long scans are drawn as a min/max envelope. Zoom in with the toolbar to see the waveform itself, and further in to see each sample marked with +.
* x is the galvo slow channel and y is the fast channel. Values are in scan units, before the conversion to volts (*units/volt* in the Engine Parameters dialog). If a galvo's units/volt is negative, or the galvos are mounted differently, the instrument's pattern is mirrored or rotated compared with this plot.
* **Angle** rotates the pattern counter-clockwise. At 0°, B-scans run along y, the fast axis.
* The window stays open while you work. Press **Refresh** after changing a value. It redraws on its own when you choose another scan type or load settings.

### Scan types

#### Raster

A raster scan images a volume: a series of B-scans along the fast axis, stepped across the slow axis.

| Setting | Meaning |
|---|---|
| **fast extent** | Extent along each B-scan (fast axis). |
| **slow extent** | Extent across the B-scans (slow axis). |
| **A per B** | A-scans per B-scan. |
| **B per Vol** | B-scans per volume. |
| **bidirectional?** | If checked, alternate B-scans are acquired in opposite directions, with no flyback. |
| **Angle** | Rotation of the scan pattern, in degrees (-180 to 180). |

The plots are on two tabs:

* **default**:
  * **En face**: a maximum-intensity projection over depth, built up as B-scans arrive. If a depth slab is set on the cross-section, the projection covers only the slab.
  * **Cross section**: the most recent B-scan.
  * **raw spectra**: one raw spectrum from the B-scan, minus the mean spectrum, in mV, plotted against k-clock sample.
  * **ascan**: an averaged A-scan from the current B-scan, in dB, plotted against depth.
* **DAQ**: a 3×3 grid of thumbnail en face images. While this tab is showing, each new volume adds a thumbnail, and a copy of its data is kept with it. The newest thumbnail has a red outline.
  * **Click** a thumbnail to select it (green outline). A selected thumbnail is protected from being overwritten.
  * **Double-click** a thumbnail to save it as `<data folder>/<YYYY-MM-DD>/<timestamp>.npz`. The file contains `ascan` (the en face image) and `spectra` (the raw spectra for that volume).

#### Aiming

The aiming scan traces a cross: two orthogonal B-scans, repeated continuously. Use it to position the subject.

| Setting | Meaning |
|---|---|
| **Aim extent** | Extent of each arm of the cross. |
| **A per B** | A-scans per arm. |
| **B per V** | Size of the display buffer. It does not change the scan pattern. |
| **bidirectional?** | Alternate direction on successive B-scans. |
| **Angle** | Rotation of the cross, in degrees (-180 to 180). |

The plots are two cross-sections, **horiz** and **vert** (one for each arm), plus **raw spectra** and an **ascan** (averaged over the whole B-scan).

#### Line

The line scan repeats one B-scan along a single line. *Lines per V* repeats make one "volume".

| Setting | Meaning |
|---|---|
| **Line extent** | Extent of the line. |
| **A per B** | A-scans per line. |
| **Lines per V** | Number of repeats of the line in one volume. |
| **Angle** | Rotation of the line, in degrees (-180 to 180). |
| **Bidirectional** | Alternate direction on successive lines. |
| **Enable scan with output trigger** | Enables the event strobe and the **Trigger+Save** button. |
| **Trigger at (ms)** | Time of the pulse after the start of the triggered volume, in ms. The time includes the flyback between lines, so the pulse can fall during a line or during flyback. Resolution is one sweep (2.5 µs at 400000 sweeps/s). Must be less than the volume's duration. |
| **device line#** | The digital output line (0–6) on the strobe port for the pulse. Line 7 is used by the volume strobe. |

The plots are a **Cross section** (the most recent line) and an **Ascan** (averaged over the line, in dB).

##### Trigger+Save: strobe pulse and save

The line scan can issue one strobe pulse (for example, to fire a flash) and save the volume that contains it.

Setup:

1. In the [Engine Parameters dialog](#engine-parameters-dialog), check **Strobe** and set the strobe clock source and out device.
2. In the line scan settings, check **Enable scan with output trigger**, and set **Trigger at (ms)** and **device line#**.
3. Set the data folder in *Saving Volume Data*.
4. Start the engine with the line scan selected.

Click **Trigger+Save** while the line scan is running. The app then:

1. interrupts the looping line scan with a single, non-repeating volume of *Lines per V* lines. That volume has a trigger marker at the sweep *Trigger at (ms)* after the volume starts. The log shows the sample, the line and whether it falls during A-scans or flyback.
2. issues a pulse on *device line#* when that marker is reached. The pulse lasts 100 sweep periods (0.25 ms at 400000 sweeps/s).
3. saves one volume, exactly as described in [Saving volumes](#saving-volumes).
4. resumes normal, looping line scanning.

Notes:

* The engine must be running before you click Trigger+Save.
* The strobe settings (*Enable scan with output trigger* and *device line#*) are read when the app starts, or when settings are loaded. If you change them, stop the engine, choose **File → Save settings**, then load `~/.octui/octui.conf` with **File → Load settings from file...**. Restarting the app also works. See [Known issues](#known-issues-and-limitations).
* The time is converted to sweeps with the engine's sweep rate (*sweep/s* in the Engine Parameters dialog, `ssrc_triggers_per_second`): one sample is output per sweep, flyback included. The volume start can be checked on DO line 7 (the volume strobe), so on a scope the delay from line 7 to *device line#* should be *Trigger at (ms)*.
* If *Trigger at (ms)* is not less than the volume's duration, a warning giving the duration is logged, no pulse is issued, and the volume is still saved.
* Settings files from before this change give the trigger as a line number (`strobe_bscan_index`). They are converted on loading to the time at which that line starts.

#### Galvo Tuning

This scan is used to measure the galvo **Delay(s)** setting. It sweeps the same line forward and back (it is always bidirectional).

| Setting | Meaning |
|---|---|
| **Line extent** | Extent of the line. |
| **A per B** | A-scans per line. |
| **Lines per V** | Number of lines per volume. |

The plots are:

* **one way** and **other way**: cross-sections from the forward and reverse sweeps.
* **Galvo tuning**: for each A-scan position, the peak intensity over depth, averaged over the volume. The forward sweeps are shown in one color (red) and the reverse sweeps in another (blue).

If the galvo delay is wrong, the forward and reverse sweeps image the sample at shifted positions. The two cross-sections, and the red and blue curves, are then offset from each other horizontally. To tune the delay:

1. Image a sample with lateral structure and start the Galvo Tuning scan.
2. Note the offset between the red and blue curves. Press **Y** on the trace to rescale it if needed.
3. Click **Stop**, open **Engine Configuration**, and change **Galvo → Delay(s)**.
4. Click **Start** and compare again. Repeat until the two curves (and the two cross-sections) line up.

### Saving volumes

The **Saving Volume Data** box in the main window saves raw spectra from the running scan. Its buttons are enabled only while the engine is running.

| Control | Meaning |
|---|---|
| **Data folder** / **Change** | The folder where data is saved. Click *Change* to choose it. It is saved in the settings. |
| **Save Fixed # of Volumes** | Choose a number of volumes (1–16) and click **Save Fixed N** to save that many consecutive volumes. |
| **Save Volumes (user stop)** | Click **Save Continuous** to save every volume until you click **STOP Save Continuous**. |

Saving starts at the next volume boundary, so the first saved volume is complete. The scan that is currently selected is the one saved. Any scan type can be saved.

Each save creates two files in a folder for that day:

```
<data folder>/<YYYY-MM-DD>/<YYYY-MM-DD-HHMMSS>.npy
<data folder>/<YYYY-MM-DD>/<YYYY-MM-DD-HHMMSS>.conf
```

* The `.npy` file is a NumPy array of **raw spectra** (uint16, not processed A-scans), with shape `(volumes, bscans, ascans, samples, 1)`. Files can be large. For example, one 500 × 500 raster volume with 1024 samples per A-scan is about 512 MB.
* The `.conf` file is a copy of all the settings at the time of the save (engine, scans, dispersion), in the same JSON format as `octui.conf`.

Load a saved file in Python with:

```python
import numpy as np
data = np.load("2026-06-24-161034.npy", mmap_mode="r")   # (volumes, bscans, ascans, samples, 1)
```

The Raster scan's **DAQ** tab has its own way to save single volumes as `.npz` (see [Raster](#raster)). The line scan's [Trigger+Save](#triggersave-strobe-pulse-and-save) saves one volume through the path described here.

#### Viewing saved volumes

`OCTShow.py` opens a saved `.npy` file. It reprocesses the spectra on the GPU, using the dispersion and settings from the matching `.conf` file, and shows an en face image and a cross-section:

```
python OCTShow.py [file.npy] [--volume N] [--bscan N] [--config PATH] [--dispersion C2 C3]
```

With no file given, a file dialog opens in the data folder. `--volume` and `--bscan` choose what is shown first. `--config` names the settings file used for the dialog's starting folder, and for volumes that have no `.conf` (default `~/.octui/octui.conf`). `--dispersion` overrides the saved dispersion coefficients (in s²/m and s³/m, e.g. `-1.799e-05 1e-11`).

In OCTShow, all the [2D image key commands](#2d-images-en-face-and-cross-section) work, plus these:

| Input | Action |
|---|---|
| Click or drag on the en face | Choose the B-scan shown in the cross-section (marked by a yellow line). |
| **Up** / **Down** (en face) | Previous / next B-scan. |
| **Shift+Up** / **Shift+Down** (en face) | Move 10 B-scans. |
| **S** on the cross-section | Choose a depth slab. The en face then shows only that depth range. |
| **D** (en face) or **Home** (cross-section) | Clear the depth slab. |

The B-scan slider and the volume selector below the plots do the same thing.

### Plot key commands

Click a plot to give it keyboard focus. Keys act only on the plot that has focus. Press **?** or **F1** on any plot to show a list of its keys (any key or click hides the list). When a plot gets focus, a short summary of its keys is also shown in the status bar.

#### Linear plots (A-scan, raw spectra, galvo tuning)

| Key | Action |
|---|---|
| **Y** | Autoscale the y axis. The plot collects the data range over the next full volume, then sets the limits. On a log axis, the limits are rounded out to whole decades. |
| **L** | Switch the y axis between linear and log scales. Each scale remembers its own limits. |
| **?** / **F1** | Show the key list. |

The y limits are saved with the settings when you close the app.

#### 2D images (en face and cross-section)

These keys are provided by `UCDNumpyImageWidget` (in `ucdplots`), except **H** and the histogram strip, which come from VORTUP's `ImageContrastPanel`.

Contrast:

| Key | Action |
|---|---|
| **[** / **-** | Lower / raise the display minimum. |
| **]** / **=** | Lower / raise the display maximum. |
| **Y** or **A** | Fit the display range to the image's minimum and maximum (with 10% padding). |
| **P** | Set the display range once, to the 1st–99.5th percentiles of the image. |
| **C** | Turn continuous percentile auto-contrast on or off. It refits on every update. An **AUTO** badge shows while it is on. Adjusting the range by hand turns it off. |
| **H** | Show or hide the histogram strip next to the image. Drag the shaded region, or its edges, to set the display range. |

View:

| Input | Action |
|---|---|
| **Z** / **Shift+Z**, or mouse wheel | Zoom in / out (about the center of the plot). |
| **R** / **Shift+R** | Rotate by +30° / -30°. |
| **F** / **Shift+F** | Step through flips: none, horizontal, vertical, both. |
| **Home** | Reset zoom, rotation and flip, and clear the depth slab. (The contrast range is not reset.) |
| **E** | Export the displayed image to a file (PNG, JPEG, TIFF, etc.). |
| **?** / **F1** | Show the key list. |

Depth slab (cross-sections):

| Input | Action |
|---|---|
| **S**, then two left clicks | Choose a depth slab. After **S**, a red line follows the mouse; click to set the first edge, then click again to set the second edge. The lines turn green, and a *depth r0–r1* badge shows the slab. |
| Left click near a green line, then left click | Move that edge of the slab. |
| Right click | Cancel placing or moving a slab. |
| **Home** | Clear the slab. |

The depth slab affects the other plots:

| Scan | Effect of a slab on the cross-section |
|---|---|
| Raster | The en face shows the maximum over the slab only, and the A-scan plot shows only the slab's depth range. The raw spectra plot is not affected. |
| Line | The A-scan plot shows only the slab's depth range. |
| Aiming | The A-scan plot shows the slab's depth range. The most recently set slab (horiz or vert) is used. |
| Galvo Tuning | No effect. |

The contrast settings (range, auto-contrast, percentiles and histogram visibility) for each plot are saved with the settings when you close the app.


## Known issues and limitations

* **Some scan settings are only read at app startup.** The engine's buffers are sized from the scan settings in place when the app started, and the line scan's strobe settings are read at that time too. After changing *A per B*, *B per Vol*/*B per V*, *Lines per V*, or the line scan's *Enable scan with output trigger* or *device line#*, stop the engine, save the settings (**File → Save settings**), and reload them (**File → Load settings from file...**, choosing `~/.octui/octui.conf`). Restarting the app also works.
* **Trigger+Save before the engine starts** causes an error. Start the engine first.
* **Save Fixed N**: the count of saved volumes and the closing of the file have not been fully verified on the instrument (issue 57). Check saved files with `np.load`.
* **Internal trigger clock** acquisition has not been tested.


## Getting help

Contact the developer at djsperka_at_ucdavis_dot_edu.


## License

Copyright &copy; 2025 The Regents of the University of California, Davis campus. All Rights Reserved.

Please see the [LICENSE](LICENSE.md) file for more information.


## Acknowledgments

Development of this software was supported by NIH Vision Research Core Grant, P30EY012576.

This software relies on many software packages and products. Here are a few significant ones:

* [Vortex - An open-source library for building real-time OCT engines in C++ or Python.](https://www.vortex-oct.dev/)
* [Qt](https://www.qt.io/)
* [PyQt - a set of Python bindings for the Qt application framework.](https://www.riverbankcomputing.com/software/pyqt/)
