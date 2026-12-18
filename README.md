# Dual FLIR Recorder

Records video from **two FLIR / Point Grey cameras at the same time** (Tkinter GUI, Spinnaker/PySpin).
It replaces `FlyCapture2Natan.exe`: same TCP port (5000) and commands, so existing scripts such as
`bleachingtemperature.py` / `camera.py` work unchanged. It also has a bleaching-experiment tab that drives the beam blocker.

Full manual (all GUI functions, file formats, TCP commands): [README_dual_flir_recorder_v6.md](README_dual_flir_recorder_v6.md). It is also shown inside the program in the **Help** tab (**F1**).

New in v6: **distance measurement** (pixel-size calibration per camera from a calibration slide or a typed pixel size, saved/loaded as files; measuring lines in µm; scale bar; pixel size saved in each recording), a **Help tab** (F1), colour-coded record/save options and **dark mode**.

Windows x64 only.

---

## Setup (once per PC)

### 1. Spinnaker SDK (camera drivers)

Download and install **Spinnaker SDK 4.4.0.246** for Windows x64 from Teledyne FLIR
(`SpinnakerSDK_FULL_4.4.0.246_x64.exe`). It provides the USB3/GigE camera drivers.
The version must match the PySpin wheel below.

### 2. PySpin wheel

PySpin is not on PyPI and is not included in this repo. From the same Teledyne FLIR download page get
`spinnaker_python-4.4.0.246-cp310-cp310-win_amd64.zip`, unzip it and copy the `.whl` file into the `wheels\` folder:

```
wheels\spinnaker_python-4.4.0.246-cp310-cp310-win_amd64.whl
```

### 3. uv

[uv](https://docs.astral.sh/uv/) installs Python 3.10 and all packages for you; no Python install or manual venv needed.
In PowerShell:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Then **restart VS Code / the terminal** so `uv` is found (check with `uv --version`).

### 4. Get the code and install

```powershell
git clone https://github.com/anej5terle/dual-flir-recorder.git
cd dual-flir-recorder
# copy the PySpin .whl into wheels\ now (step 2)
uv sync
```

`uv sync` creates a `.venv` folder with exactly the package versions in `uv.lock`.

---

## Running

Close SpinView / FlyCap / FlyCapture2Natan.exe first: only one program can use the cameras and port 5000.

- Double-click **`run_recorder.bat`** (no console window), or
- **`run_recorder_console.bat`** to see errors and log output, or
- from a terminal in the project folder:

```powershell
uv run dual_flir_recorder_v6.py
uv run dual_flir_recorder_v6.py --port 5000 --host 0.0.0.0   # accept commands from other PCs
```

Other scripts run the same way, e.g. `uv run bleachingtemperature.py`.

In VS Code: `Ctrl+Shift+P` → *Python: Select Interpreter* → `.\.venv\Scripts\python.exe`, then the Run button works too.

---

## Updating

```powershell
git pull
uv sync
```

Adding a package: `uv add <package>` (updates `pyproject.toml` and `uv.lock`; commit both).

New Spinnaker version: install the new SDK, put the new wheel in `wheels\`, change the version and file name in
`pyproject.toml`, run `uv sync`.

---

## Without uv (plain pip)

Needs Python 3.10 x64 installed. In the project folder, with the wheel in `wheels\`:

```powershell
py -3.10 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python dual_flir_recorder_v6.py
```

The `.bat` launchers also use this `.venv`.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `uv` is not recognized | Restart VS Code / terminal after installing uv. |
| `Distribution not found at: ...wheels/spinnaker_python-...whl` | The PySpin wheel is missing from `wheels\` (setup step 2). |
| No cameras found | Spinnaker SDK not installed, or SpinView / FlyCap still has the camera open. |
| `Address already in use` / port 5000 | FlyCapture2Natan.exe or another recorder is still running. |
| Warning `VIRTUAL_ENV=... does not match` | An old venv is active in the terminal; run `deactivate`. |

---

## Files

| File | What |
|---|---|
| `dual_flir_recorder_v6.py` | the recorder program |
| `README_dual_flir_recorder_v6.md` | full manual (also the Help tab in the program) |
| `calibrations.json` | current pixel-size calibration of each camera (created by v6; not committed, because it depends on the microscope) |
| `dual_flir_recorder_settings.json` | remembers dark mode (created by v6; not committed) |
| `calibrations/` | calibrations saved with *Save to file...* (one `.json` each, e.g. per objective); load them with *Load from file...* |
| `check_recording.py` | quick check of a recording: bit depth, value range, saturation, fps, dropped frames (`uv run check_recording.py [file]`) |
| `beamblocker.py` | beam blocker driver, loaded automatically by the experiment tab |
| `camera.py`, `talker.py` | client for scripts: send SETFOLDER / RECORDSTART / RECORDSTOP over TCP |
| `bleachingtemperature.py`, `elliptec.py`, `piezo.py` | experiment script and its device drivers |
| `pyproject.toml`, `uv.lock`, `.python-version` | dependencies for uv |
| `requirements.txt` | same dependencies for plain pip |
| `wheels/` | put the PySpin wheel here (not committed) |
