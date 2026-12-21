# Dual FLIR Recorder v6

A Python/Tkinter program for recording video from **two FLIR / Point Grey cameras at the same time**, built on the Spinnaker SDK (PySpin). It replaces `FlyCapture2Natan.exe` in the lab setup and adds:

- FlyCap-style controls for each camera: sliders for frame rate, exposure and gain, plus a browser for every camera parameter
- recording in the **TWV format** (same file layout as `FlyCapture2Natan.exe`), or raw `.bin`, TIFF stack or AVI, chosen **separately for each camera**
- the **same TCP remote control** as `FlyCapture2Natan.exe`, so `camera.py` / `bleachingtemperature.py` work unchanged
- a **Bleaching experiment** tab that runs the `bleachingtemperature.py` sequence with the Arduino beam blocker (`beamblocker.py`)

File: `dual_flir_recorder_v6.py` (one file). It replaces v5 (`dual_flir_recorder_v5.py`), which is still in the git history.

**New in v6:** **measuring distances** in the live view, with a pixel-size calibration for each camera, a scale bar, and the pixel size saved in every recording's `.json`. See [3.2.1](#321-measuring-distances-new-in-v6).

Also new in v6: a **Help tab** (or **F1** anywhere) that shows this manual, with a clickable table of contents and search. F1 jumps to the section for the tab you are on. Important controls are **coloured**: *● Record this camera* is bold red when on and grey *(OFF - not recorded)* when off; *Save timestamps* / *Save .json* are blue when on and orange when off; *● Start recording* is red and *▶ Run measurement* green. **☾ Dark** (top right of the Cameras tab) switches to dark mode, including the title bars, pop-out windows and the help; **☀ Light** switches back. The choice is remembered (in `dual_flir_recorder_settings.json`).

**New in v5:** `_timestamps.csv` and `.json` are set for each camera separately with *Save timestamps* and *Save .json*, for example to keep timestamps from only one camera in a bleaching experiment (see [5.4](#54-the-sequence) and [7](#7-output-files)). These replace the shared *Also save _timestamps.csv + .json* checkbox.

---

## Contents

1. [Installation](#1-installation)
2. [Starting the program](#2-starting-the-program)
3. [Cameras tab](#3-cameras-tab)
4. [Recording](#4-recording)
5. [Bleaching experiment tab](#5-bleaching-experiment-tab)
6. [Remote control from scripts (TCP)](#6-remote-control-from-scripts-tcp)
7. [Output files](#7-output-files)
8. [Reading the data in Python](#8-reading-the-data-in-python)
9. [TWV file format specification](#9-twv-file-format-specification)
10. [Troubleshooting](#10-troubleshooting)

---

## 1. Installation

Windows x64 only. Dependencies are managed with [uv](https://docs.astral.sh/uv/), which also downloads the right Python (3.10) by itself, so no separate Python install or venv is needed.

One-time setup on a new PC:

1. **Camera driver:** install the Spinnaker SDK **4.4.0.246** from Teledyne FLIR (`SpinnakerSDK_FULL_4.4.0.246_x64.exe`). The Python wheel already contains the Spinnaker libraries; the installer is needed for the USB3/GigE camera drivers. Its version must match the wheel.
2. **PySpin wheel:** download `spinnaker_python-4.4.0.246-cp310-cp310-win_amd64.zip` from the same page and put the `.whl` from it in `wheels/` (it is not on PyPI and not in the repo).
3. **uv:** `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"` (or `pip install uv`).
4. In this folder: `uv sync` (creates `.venv` with the exact versions from `uv.lock`).

The packages it installs are listed in `pyproject.toml`: PySpin, numpy (< 2, required by PySpin), opencv-python, pillow, pyserial (beam blocker), tifffile (TIFF-stack format) and imageio (`bleachingtemperature.py`).

`beamblocker.py` is found automatically if it is next to the program.

> **Close SpinView / FlyCap / FlyCapture2Natan.exe before starting.** A camera can be opened by only one program at a time, and only one program can listen on TCP port 5000.

---

## 2. Starting the program

Double-click `run_recorder.bat` (or `run_recorder_console.bat` to see errors), or:

```bat
uv run dual_flir_recorder_v6.py
```

Other scripts in the folder run the same way, e.g. `uv run bleachingtemperature.py`.

Options:

| Option | Default | Meaning |
|---|---|---|
| `--port` | `5000` | TCP port for remote commands (same as FlyCapture2Natan.exe) |
| `--host` | `127.0.0.1` | interface to listen on (`0.0.0.0` = also accept other PCs) |

The window has two tabs, **Cameras** and **Bleaching experiment**. The *Remote control* bar and the *Log* are shown below both tabs.

---

## 3. Cameras tab

### 3.1 Connecting

1. Click **Scan for cameras**. The log lists every camera found (model + serial number).
2. In each camera panel, choose a camera from the drop-down and click **Connect**. The live view starts.

Each panel also has:

- **File label**: added to the file name of this camera's recordings (`<name>_<label>.twv`). Default `cam1` / `cam2`. **Leave it empty** to save under exactly the name that was sent (as FlyCapture2Natan.exe did).
- **Record this camera**: untick to leave this camera out of recordings (it keeps showing live video).

### 3.2 Live view

- Under the image: measured frame rate, image size, data type and maximum pixel value.
- **SATURATED x %** (red, top right) shows the fraction of saturated pixels.
- **● REC** shows while this camera is recording.

Display options (top bar of the tab; they only change what you see, never the recorded data):

| Option | Meaning |
|---|---|
| Colormap | Grayscale, Inferno, Viridis, Jet, Hot |
| Auto contrast | stretch min to max of each frame. Off (default) = fixed 0 to full scale, like FlyCap |
| Saturated pixels | **white** (default), **red**, or *colormap* (no highlighting) |

A pixel counts as saturated at ≥ 98 % of full scale (≥ 250 in 8-bit, ≥ 64 224 in 16-bit). Spinnaker puts 10/12-bit sensor data in the top bits of Mono16, so a saturated 12-bit pixel reads 65 520, not 65 535.

#### Zoom and move around

Zooming only changes the display; the camera always records the full frame.

| Action | Result |
|---|---|
| **Mouse wheel** over the image | zoom in/out around the point under the cursor (up to 64× the fitted view) |
| **Left-drag** | move around the zoomed image (in *Measure* mode: draw a line) |
| **Right- or middle-drag** | move around, also in *Measure* mode |
| **Double-click** or **Fit** | reset: whole frame fits the view (double-click does nothing in *Measure* mode) |
| **1:1** | one screen pixel per camera pixel |
| **+ / −** | zoom in/out ×2 around the centre |

Next to the buttons:
- the zoom level, e.g. `6.0x (4.5:1)` = 6× the fitted view, one camera pixel drawn as 4.5 × 4.5 screen pixels
- the **pixel under the cursor**: `x 400  y 200  value 107`, where value is the raw camera value (0–255 or 0–65535)

#### Bigger live views

- **Maximise the window**: all live views (Cameras tab and the experiment-tab previews) grow with the window; the two camera panels always share the width equally.
- **Hide camera settings (bigger live view)** (top bar): hides the sliders / pixel-format / record-as block of both panels, so the images get most of the window height. Untick to show them again.
- **⧉ Pop out** (right of the zoom buttons): opens that camera in a **separate window** that you can resize freely or move to a second monitor.
  - it has its own zoom/pan (wheel, drag, double-click, Fit, 1:1, +, −), pixel readout and fps/max display
  - **F11** or *Full screen*: full screen; **Esc**: back to a window
  - closing it has no effect on the camera; it also closes automatically when the camera is disconnected
  - the small view in the panel keeps working; clicking *Pop out* again brings the window to the front

The display refresh adapts automatically: if large views take longer to draw, it refreshes a little less often so the buttons and sliders stay responsive. This affects only the display; recording always gets every frame.

When zoomed in, pixels are drawn sharp (nearest neighbour), so single pixels can be inspected. With *Auto contrast* on, the contrast is stretched over the **visible part** of the image only. The zoom resets automatically when the image size changes (binning, ROI). The live previews in the *Bleaching experiment* tab can be zoomed the same way.

#### 3.2.1 Measuring distances (new in v6)

Below the zoom buttons of each camera (and in its pop-out window):

**Measure** ☐ · **Scale bar** ☐ · **Calibrate...** · `1 px = 0.345 µm (10x objective)`

**Measuring**
1. Tick **Measure**. The cursor becomes a cross.
2. **Left-drag** over the image to draw a line. Its length is shown next to it: `152.3 µm (441.2 px, 12.0°)`. Without a calibration, only pixels are shown.
   - Hold **Shift** to keep the line exactly horizontal or vertical.
   - Drag either **end** of the line to adjust it. Zoom in for precision; the line stays on the sample when you zoom or move.
   - A **click** without dragging removes the line.
   - **Right-drag** (or middle-drag) still moves the view.
3. Untick *Measure* to get the normal left-drag panning back. The line stays visible until you click it away.

The angle is measured counter-clockwise from the horizontal (0° = to the right, 90° = up).

**Scale bar** shows a bar of a round length (1, 2 or 5 × 10ⁿ µm) in the bottom-right corner, about 1/5 of the view wide. It adapts to the zoom. It needs a calibration.

**Calibrating a camera (Calibrate...)**

Each camera is calibrated separately, because each has its own optics. The calibration is stored by the camera's **serial number** in `calibrations.json` next to the program. It is still there after reconnecting or restarting, and it does not matter which panel the camera is connected in.

Two ways, like ImageJ:

1. **From a calibration slide** (stage micrometer):
   1. Focus on the slide, tick *Measure*, zoom in, and draw a line along a known distance, e.g. 10 divisions = 100 µm. Shift helps to keep it straight; drag the ends onto the marks precisely.
   2. Open **Calibrate...**: it shows the line length in pixels. Enter the known distance and unit (nm / µm / mm), click **Calibrate from line**.
   - Use a line as long as possible: the error of placing the ends (≈ 1 px) is then a small fraction.
2. **Typing the pixel size** (as in ImageJ *Set Scale*): enter `1 pixel = 0.345 µm` and click **Set pixel size**. This is the pixel size of the image **as it is now** (with the current binning). For example: sensor pixel size / total magnification.

*Note* (e.g. `10x objective`) is shown next to the pixel size and saved in the recordings.

*Remove calibration* deletes the calibration of this camera; lengths are then shown in pixels again.

**Saving and loading calibrations (files)**

The camera keeps only its *current* calibration: calibrating again replaces it. To keep calibrations for later, for example one per objective:

- **Save to file...** writes the current calibration of this camera to its own `.json` file. The default folder is `calibrations\` next to the program, and the default name is `<model>_<serial>_<note>.json`, e.g. `Grasshopper3_19343613_10x_objective.json`. So fill in the *Note* first.
- **Load from file...** makes a saved file the current calibration of this camera again: the same pixel size, unit and note. The dialog then shows *Loaded from ...*.
  - If the file was made with a **different camera**, you are asked first. Use it only if that camera has the same sensor pixel size and sits behind the same optics.
  - Binning is handled as usual: the file stores the size of one sensor pixel.

Typical use: calibrate each objective once with the slide, *Save to file...* each one (with notes `10x`, `40x`...), and later just *Load from file...* the one that matches the objective in use.

The saved files are small and readable. Besides the calibration they contain `pixel_size_um_at_binning` (1×1, 2×2, 4×4) for reading by eye. They can be committed to the repo to share them; `calibrations.json` (the *current* calibrations of this PC) is not committed.

**Binning and decimation** are taken into account automatically: the calibration is stored per sensor pixel, so after switching to 2×2 binning one image pixel is twice as large and lengths stay correct. **After changing the objective or other optics, calibrate again**: the program cannot detect that. One calibration is stored per camera.

**In recordings**: the `.json` of each recording gets a `pixel_size` entry (see [7](#7-output-files)).

### 3.3 Camera settings: sliders

Each panel has three FlyCap-style rows: **Frame rate**, **Exposure** and **Gain**. Each row has:

- a **slider** (exposure uses a logarithmic scale, so both short and long exposures are easy to set)
- a **value box**: type a value and press **Enter**
- an **Auto** checkbox:
  - Exposure/Gain Auto means the camera adjusts it continuously (`ExposureAuto` / `GainAuto = Continuous`)
  - Frame rate Auto means frame-rate control is off: the camera runs as fast as the exposure allows (`AcquisitionFrameRateEnable = False`)

The slider ranges come live from the camera and change when related settings change. Twice a second the sliders re-read the camera, so changes made by Auto modes or in *All parameters…* show up.

#### Exposure is capped by the frame rate

With **"Cap exposure to 1/FPS"** ticked (default), the exposure slider **stops at the frame period** (1/FPS). An orange note shows the limit:

```
max 33,233 µs = limited by frame rate (30.00 fps); lower the FPS for longer exposure
```

Lower the frame rate and the exposure range grows immediately.

#### Frame rate has priority (like FlyCap)

If you set a frame rate that the current exposure does not allow, the exposure is **shortened automatically** to fit the new frame period. The note under the frame-rate slider shows how fast the camera can go at the current exposure.

### 3.4 Pixel format

The **Pixel format** list shows only the formats this camera supports (e.g. `Mono8`, `Mono16`, `Mono12p`, `BayerRG8`…). Changing it pauses the stream briefly and is not possible while recording.

For the TWV format use **Mono8 or Mono16** (or Bayer 8/16). Packed formats such as `Mono12p` cannot be stored in TWV.

### 3.5 All parameters… (FlyCap/SpinView-style browser)

Opens a window with **every camera parameter** (GenICam nodes) in a tree:

- **Node map**: *Camera* (normal settings), *TL device*, *TL stream* (buffers)
- **Visibility**: Beginner / Expert / Guru
- **Search** box, **Refresh**, and **Live values** (visible rows update every second)
- Click a feature to see its description, range and access (RW / RO), and to edit it:
  - enumerations: pick from a list, then **Set**
  - numbers / text: type, then **Set** or Enter
  - booleans: tick box
  - commands: **Execute** (asks for confirmation)

Settings that can only change while the camera is not acquiring (binning, Width/Height, OffsetX/Y, PixelFormat…) are handled automatically: the stream is paused, the value set, and the stream restarted. This is refused while recording.

Useful things you can do here: binning, ROI (Width/Height/OffsetX/OffsetY), black level, gamma, ADC bit depth, trigger mode / source (hardware sync), user sets (save/load settings to the camera).

### 3.6 Record as (format per camera)

Each camera panel has its own **Record as** choice:

| Format | Files | Notes |
|---|---|---|
| **TWV** (default) | `.twv` | Same layout as FlyCapture2Natan.exe. Lossless. Mono/Bayer 8 or 16 bit only |
| Raw | `.bin` + `.json` | Lossless, any pixel format, fastest to write |
| TIFF stack | `.tif` (BigTIFF) | Lossless, opens in ImageJ/Fiji. Needs `tifffile` |
| AVI | `.avi` | 8-bit, **for previews only** (16-bit data is reduced to 8 bit) |

If a camera is set to TWV but its pixel format cannot be stored in TWV, that recording falls back to raw `.bin` and the log says so.

---

## 4. Recording

The **Recording (both cameras)** section (Cameras tab):

| Field | Meaning |
|---|---|
| Folder | where files are saved. Also set by `SETFOLDER` from scripts |
| Name | base file name. Empty = `rec_YYYYMMDD_HHMMSS` |
| TWV: stamp last command text into first pixels | reproduces a FlyCapture2Natan.exe quirk (see [9](#9-twv-file-format-specification)); untick to keep all pixels clean |

- *Save timestamps* and *Save .json* are set in each camera panel (see [7](#7-output-files)).
- **● Start recording / ■ Stop recording** start and stop **all cameras that have "Record this camera" ticked**, at the same moment.
- **Snapshot** saves the current frame of each camera (PNG by default, full bit depth).
- Existing files are **never overwritten**: `_2`, `_3`… is added instead.
- While recording, each panel shows `REC n frames written, queue m`. If *queue* keeps growing, the disk is too slow: lower the frame rate, use binning or a smaller ROI, or write to a faster disk (SSD).
- When stopping, the program finishes writing all queued frames; the status shows *Finishing writes…* until done.

### About synchronisation of the two cameras

Both cameras start and stop recording within a few milliseconds of each other, but each runs on its **own clock**, so their frames are not simultaneous. To align the two videos afterwards use `host_time_s` in the `_timestamps.csv` files (PC time of each frame). For true frame-by-frame sync, connect the strobe output of one camera to the trigger input of the other and set `TriggerMode`, `TriggerSource` and `LineMode` in *All parameters…*.

---

## 5. Bleaching experiment tab

This tab does the same as `bleachingtemperature.py` from inside the program, with a live view of both cameras on the right.

### 5.1 Beam blocker

The beam blocker is controlled through **your own `beamblocker.py`**. The program loads it and calls its functions (`Beamblocker(port=…)`, `block()`, `release()`, `move_to()`, `bleach()`, `off()`), so the servo angles and serial protocol stay in that one file.

| Channel | Meaning (from `beamblocker.py`) | block | release |
|---|---|---|---|
| 1 | camera shutter | 92° | 60° |
| 2 | bleaching laser | 85° | 120° |

1. `beamblocker.py` is found automatically if it is next to the program; otherwise select it with **…**.
2. Choose the **Port** (the list shows available COM ports; default `COM8`).
3. Click **Connect**.

**Simulated (dry run, no Arduino)**: tick before connecting to test the whole sequence without hardware. The commands are only written to the log.

Manual buttons: **Block/Release camera (1)**, **Block/Release laser (2)**, **off()** (laser blocked, camera open), and **move_to ch / angle** for any angle.

### 5.2 Parameters

| Field | Meaning |
|---|---|
| t bleach | how long the laser beam is released [s] |
| t observe | how long to keep recording after bleaching [s] |
| Power | laser power [mW] (set on the laser by hand; used only for the file name/log) |
| Temperature | used only for the file name/log |
| Spot # | spot number; with **Spot +1 after each run** it counts up automatically |
| Decimal point as p | on by default: every decimal point in a filled-in value is written as `p` in the file name (`0.5` → `0p5`, `-1.5` → `-1p5`). The log CSV keeps normal numbers |
| Baseline before | recording time **before** bleaching starts [s] (0 = as in bleachingtemperature.py) |
| Folder | save folder of this tab, default `..\test` (next to the program folder, here `C:\programi\Wrapper\Anej\test`); created if missing. It is independent of the Cameras tab folder: it is used only while a measurement runs, then the Cameras tab folder is restored. **Default** sets it back |
| Naming | **Temperature** (bleaching at a temperature) or **Waveform (Vmin/Vmax/f)** (bleaching with a voltage waveform applied) |
| Waveform | only in *Waveform* mode: type (Square, Ramp, Sine, Triangle, Sawtooth, DC, or type your own), **Vmin**, **Vmax** [V] and frequency **f** in Hz or mHz. Used only for the file name/log |
| File name | template; each naming mode has its own (edits are kept when you switch back and forth). **Default** sets the template of the current naming mode back to its default |

Default templates:

| Naming | Template | Example |
|---|---|---|
| Temperature | `BleachTime{tbleach:.2f}sPower{power}mW_spot{spot}_T{temperature}degC` | `BleachTime0p50sPower10mW_spot111_T56degC` |
| Waveform | `BleachTime{tbleach:.2f}sPower{power}mW_spot{spot}_{waveform}_Vmin{vmin}V_Vmax{vmax}V_f{freq}` | `BleachTime0p50sPower10mW_spot111_Square_Vmin0V_Vmax5V_f500mHz` |

Available fields in the template: `{tbleach}` `{power}` `{tobserve}` `{temperature}` `{spot}` `{pre}` `{run}` `{date}` `{time}`, plus `{waveform}` `{vmin}` `{vmax}` `{freq}` (value and unit together, e.g. `500mHz`), `{freq_value}` and `{freq_unit}`. Python format specs work, e.g. `{tbleach:.2f}`. The blue line shows the resulting name and the approximate duration per run.

Each camera still adds its **File label** and uses its own **Record as** format, e.g.
`BleachTime0p50sPower10mW_spot111_T56degC_cam1.twv`.

### 5.3 Series

| Field | Meaning |
|---|---|
| t bleach list | e.g. `0.1, 0.2, 0.5, 1`. One run per value. Empty = single run with *t bleach* |
| Repeats | how many times each value is measured |
| Wait between runs | pause between runs [s] (e.g. to let the sample relax or to move to a new spot) |

The spot number increases by 1 for every run when *Spot +1* is ticked.

### 5.4 The sequence

Default sequence of one run (identical to `bleachingtemperature.py` + `beamblocker.bleach()`):

```
[prepare]   block(2)            laser blocked          (option, before recording)
            release(1)          camera open
1.          RECORD START        both cameras
2.          wait baseline       (if > 0)
3.          block(1)            camera shutter closes          ┐
4.          wait 1 s            ("camera block -> laser on")   │ = blocker.bleach(tb)
5.          release(2)          laser ON   = bleach start      │
6.          wait t bleach                                      │
7.          block(2)            laser OFF  = bleach end        ┘
8.          release(1)          camera open  (option)
9.          wait t observe
10.         RECORD STOP
```

Options:

| Option | Default | Meaning |
|---|---|---|
| Before recording: block laser, release camera | on | puts the beams into a defined state before each run |
| After bleaching: release camera | on | step 8 (`blocker.release(1)` in the script) |
| Call blocker.bleach(tb) directly | off | calls `bleach()` from your file instead of steps 3–7. Use this if you change `bleach()` and want exactly your version; this cannot be aborted mid-bleach |
| Camera block → laser on delay | 1 s | the `time.sleep(1)` inside `bleach()` |
| Save timestamps | Camera 1 and 2 on | which cameras write a `_timestamps.csv` |
| Save .json | Camera 1 and 2 on | which cameras write a `.json` |

*Save timestamps* and *Save .json* are the same settings as in each camera panel, so they also apply to recordings started from the Cameras tab or by a script (`camera.py`, `bleachingtemperature.py`). They reset to on when the program starts.

Note on timing: `move_to()` in `beamblocker.py` waits 0.2 s after every command, so the laser is actually open for about **t bleach + 0.2 s** (the same as with the original script).

### 5.5 Running

- **▶ Run measurement** starts the run(s). The status shows the current run and step with a countdown; the progress bar counts runs.
- **■ Abort** stops at once. The **laser is always blocked** and the recording is stopped (also on errors and when the program is closed).
- The manual beam-blocker buttons are refused while a measurement runs.
- Requirements: beam blocker connected, at least one camera connected with *Record this camera* ticked.

### 5.6 Files written by the experiment tab

For each run, in addition to the video files:

**`<name>_events.csv`**: every beam-blocker action, timed relative to the recording start (negative = before recording):

```
t_rel_s,host_time_s,event
-0.4035,1790271484.978350,block laser (ch2) (command sent)
...
0.0000,1790271485.381889,RECORD START
0.5002,1790271485.882020,block camera (ch1) (command sent)
1.7006,1790271487.082495,release laser (ch2)  = BLEACH START (command sent)
2.2010,1790271487.582887,block laser (ch2)  = BLEACH END (command sent)
2.4013,1790271487.783128,release camera (ch1) (command sent)
4.8021,1790271490.183994,RECORD STOP
```

`host_time_s` is on the same clock as `host_time_s` in the `_timestamps.csv` files, so you can find exactly which video frames were recorded during bleaching.

**`experiment_log.csv`** (one per folder, one line per run):

```
datetime,name,tbleach_s,power_mW,tobserve_s,temperature,spot,baseline_s,status
2026-09-24T19:37:40,BleachTime0.30sPower10mW_spot111_T56degC,0.3,10,2.0,56,111,0.5,ok
```

`status` is `ok`, `aborted` or `error: …`.

Runs in **Waveform** naming mode are logged to **`experiment_log_waveform.csv`** instead, with five extra columns:

```
datetime,name,tbleach_s,power_mW,tobserve_s,temperature,spot,baseline_s,waveform,vmin_V,vmax_V,freq,freq_unit,status
2026-12-21T14:02:11,BleachTime0p50sPower10mW_spot111_Square_Vmin0V_Vmax5V_f500mHz,0.5,10,15.0,56,111,0.0,Square,0,5,500,mHz,ok
```

---

## 6. Remote control from scripts (TCP)

The program listens on **127.0.0.1:5000** (change in the *Remote control* bar or with `--port`) and understands the **same commands as FlyCapture2Natan.exe**. It answers every message with `OK\r\n`.

| Command | Action |
|---|---|
| `SETFOLDER <folder>` | set the save folder (created if missing; spaces allowed) |
| `RECORDSTART <name>` | start recording on all selected cameras. An extension such as `.twv` is ignored; each camera uses its own format |
| `RECORDSTOP` | stop recording |
| `SNAPSHOT <name.png>` | save the current frame of each camera |
| `SNAPSHOT16 <name.tif>` | save as 16-bit TIFF |
| `SET_FRAMERATE <fps>` | set the frame rate of all connected cameras |
| `START_TRACKING`, `STOP_TRACKING`, `STOP_AND_SAVE_TRACKING` | accepted but ignored (tracking not implemented) |

Your existing scripts work without changes:

```python
import camera
cam = camera.Camera(fold)          # -> SETFOLDER
cam.recordstart(name_video)        # -> both cameras start
...
cam.recordstop()
```

If you want to run FlyCapture2Natan.exe at the same time (on another camera), give this program another port (e.g. 5001) and use `camera.Camera(fold, PORT=5001)`.

---

## 7. Output files

Per camera and recording (`<label>` = File label):

| File | Content |
|---|---|
| `<name>_<label>.twv` / `.bin` / `.tif` / `.avi` | the video |
| `<name>_<label>_timestamps.csv` | `frame, frame_id, camera_timestamp_ns, host_time_s` for every frame |
| `<name>_<label>.json` | camera model/serial, pixel format, size, exposure, gain, frame rate, number of frames, measured fps, dropped frames… |
| `<name>_events.csv` | beam-blocker events (experiment tab only) |
| `experiment_log.csv` | one line per experiment run (experiment tab only) |
| `experiment_log_waveform.csv` | the same for runs in *Waveform* naming mode |

Each camera has its own *Save timestamps* and *Save .json* checkbox, and the two work independently. A raw `.bin` always gets its `.json`, because it cannot be read without it. `load_recording` also needs the `.json` to read `.tif` and `.avi` recordings.

If timestamps are off, the `.json` shows `timestamps_saved: false`.

**Pixel size (v6)**: if the camera is calibrated, the `.json` contains

```json
"pixel_size": {"x_um": 0.345, "y_um": 0.345, "binning": [1, 1], "um_per_sensor_px": 0.345,
               "display_unit": "µm", "note": "10x objective",
               "method": "line: 100 µm = 289.86 px", "calibrated": "2026-12-18T14:03:12"}
```

`x_um` / `y_um` is the size of one pixel of **this recording** in µm, with binning already included. Without a calibration: `"pixel_size": null`.

**Dropped frames**: the camera numbers its frames (`frame_id`). Gaps are counted, written to the `.json` (`dropped_frames_by_frame_id`) and reported in the log.

---

## 8. Reading the data in Python

Import the helper functions from the program file:

```python
from dual_flir_recorder import read_twv, load_recording

# TWV (also works for files from FlyCapture2Natan.exe)
frames, numbers, times, header = read_twv(r"C:\meritev\...\name_cam1.twv")
frames.shape          # (n_frames, height, width), uint8 or uint16
times                 # seconds since the first frame (camera clock)
header["Exposure"], header["FrameRate"], header["Gain"]

# any format + metadata + timestamps
frames, meta, ts = load_recording(r"C:\meritev\...\name_cam1.twv")   # or .bin / .tif / .json
ts["host_time_s"]     # PC time of every frame (for aligning the two cameras)
```

By default, `frames` is a **memory map**: the video is not loaded into RAM, only the frames you index are read from disk. Use `read_twv(path, mmap=False)` to load everything.

Aligning the bleach with the video:

```python
import numpy as np
ev = np.genfromtxt("name_events.csv", delimiter=",", names=True, dtype=None, encoding=None)
t_on  = ev["host_time_s"][np.char.find(ev["event"].astype(str), "BLEACH START") >= 0][0]
t_off = ev["host_time_s"][np.char.find(ev["event"].astype(str), "BLEACH END") >= 0][0]
during = (ts["host_time_s"] >= t_on) & (ts["host_time_s"] <= t_off)   # frames during bleaching
```

Without a `_timestamps.csv`, `ts` is `None`. For a `.twv` with its `.json`, approximate PC times can still be calculated (the offset is the time of the first frame, the spacing comes from the camera clock):

```python
host_time_s = meta["first_frame_host_time"] + meta["twv_frame_times_s"]
```

`.bin`, `.tif` and `.avi` recordings have no per-frame times without the `_timestamps.csv`.

---

## 9. TWV file format specification

The TWV layout was read from the decompiled `FlyCapture2Natan.exe` (classes `TWVWriter`, `TArVideoHeader`, `TArFrameHeader`). All structures are **packed (no padding), little-endian**.

### File header: `TArVideoHeader`, 58 bytes

| Offset | Type | Field | Value |
|---|---|---|---|
| 0 | u16 | VideoID | 6743 |
| 2 | u16 | VideoVersion | 20 |
| 4 | u16 | VideoLicence | 0 |
| 6 | u32 | VideoHeaderSize | 58 |
| 10 | u32 | RecordedFrames | number of frames (written when recording stops) |
| 14 | u16 | FrameData.HeaderSize | 60 (size of each frame header) |
| 16 | u16 | FrameData.FrameDataIncl | 0 |
| 18 | u16 ×4 | FrameData.ROI Left, Top, Width, Height | 0, 0, width, height |
| 26 | u16 | FrameData.BytesPerPixel | 1 (8-bit) or 2 (>8-bit) |
| 28 | f64 | FrameData.FrameRate | fps * |
| 36 | f64 | FrameData.Exposure | exposure [µs] * |
| 44 | f64 | FrameData.Gain | gain [dB] * |
| 52 | u16 | FrameData.RecTrapDataNo | 0 |
| 54 | f32 | CalibrationData.ImageToSampleScale | 1.0 |

\* FlyCapture2Natan.exe stored the camera's *embedded shutter* register in `FrameRate`, the embedded exposure register in `Exposure`, and 0 in `Gain`. This program stores the real values instead; all other fields are identical.

### Per frame

| Offset in frame | Type | Field |
|---|---|---|
| 0 | u32 | FrameNumber (0, 1, 2, …) |
| 4 | f32 | FrameTime: seconds since the first recorded frame (camera clock) |
| 8 | f32 | LaserPower (0) |
| 12 | 4 × (3 × f32) | TrapData0…3 (PositionX, PositionY, Intensity), all 0 |
| 60 | Width × Height × BytesPerPixel bytes | image, row by row; 16-bit values little-endian |

File size = 58 + N × (60 + W·H·BytesPerPixel).

### Command text in the first pixels

FlyCapture2Natan.exe writes the text of the **last TCP message it received** as ASCII into the **first bytes of every frame**, followed by the bytes `00 FF 00 FF`. For example, frames recorded after `RECORDSTART name.twv` start with `RECORDSTART name.twv\x00\xff\x00\xff`. This overwrites a few dozen pixels in the top-left corner of the first image row. It is initially the text `FMF`.

This program does the same when **"TWV: stamp last command text into first pixels"** is ticked. In **v6 it is off by default**, so every frame is pure image data. Tick it only if an old analysis script reads that text, or the files must be byte-identical to FlyCapture2Natan.exe recordings. (v5 had it on by default.)

---

## 10. Troubleshooting

| Problem | Cause / solution |
|---|---|
| `PySpin is not installed` | install the PySpin wheel that matches your Spinnaker **and** Python version (e.g. Python 3.10 → `cp310`) |
| Camera missing after *Scan* | close SpinView / FlyCap / FlyCapture2Natan.exe; replug USB; check it appears in SpinView |
| `Connection failed` for one camera | it is open in another program, or it is already connected in the other panel |
| `TCP server could not start` | port 5000 is used by FlyCapture2Natan.exe or another instance. Close it or choose another port |
| Script's `recordstart` does nothing | check that the log shows `TCP <- RECORDSTART …`; same port in script and program; *Record this camera* ticked |
| *queue* grows while recording | disk too slow for both cameras: lower fps, binning/ROI, SSD, or 8-bit instead of 16-bit |
| `frame(s) missing by frame ID` | USB bandwidth: use separate USB3 controllers for the two cameras, reduce fps/ROI; the stream uses 30 buffers (`STREAM_BUFFERS`) |
| Exposure slider cannot go higher | it is capped by the frame rate (see the orange note): lower the fps or untick *Cap exposure to 1/FPS* |
| Frame rate slider stops early | the current exposure is too long for that fps; typing a higher fps shortens the exposure automatically |
| TWV recording saved as `.bin` | pixel format cannot be stored in TWV (packed 12-bit, colour); switch to Mono8/Mono16 |
| Beam blocker: `could not connect` | wrong COM port; Arduino IDE serial monitor still open; `pyserial` not installed |
| Test without hardware | tick *Simulated (dry run, no Arduino)* before connecting the beam blocker |

### Constants you may want to change (top of `dual_flir_recorder_v6.py`)

| Constant | Default | Meaning |
|---|---|---|
| `N_SLOTS` | 2 | number of camera panels |
| `VIEW_W, VIEW_H` | 480, 360 | size of the live view |
| `DEFAULT_PORT` | 5000 | TCP port |
| `STREAM_BUFFERS` | 30 | Spinnaker frame buffers per camera |
| `DEFAULT_NAME_TEMPLATE` | `BleachTime{tbleach:.2f}s…` | default file-name template in the experiment tab |
