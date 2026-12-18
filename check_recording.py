"""Quick check of a test recording from dual_flir_recorder_v6.py.

Usage:
    uv run check_recording.py                       # pick file(s) in a dialog
    uv run check_recording.py path\to\name_cam1.twv  [more files ...]

Works with any recording format (.twv / .bin / .tif / .avi, or its .json).
Prints bit depth, value range, effective ADC bits, saturation, frame rate and
dropped frames.
"""
import sys

import numpy as np

from dual_flir_recorder_v6 import load_recording

N_SAMPLE = 50   # frames sampled for the pixel statistics (keeps big files fast)


def find_key(d, key):
    """Find a key anywhere in nested dicts (the .json layout may nest settings)."""
    if isinstance(d, dict):
        if key in d:
            return d[key]
        for v in d.values():
            r = find_key(v, key)
            if r is not None:
                return r
    return None


def check(path):
    print("=" * 70)
    print(path)
    frames, meta, ts = load_recording(path)
    n = len(frames)
    print(f"frames            : {n}   shape {frames.shape[1:]}   dtype {frames.dtype}")
    hdr = meta.get("twv_header")
    if hdr:
        print(f"TWV BytesPerPixel : {hdr['BytesPerPixel']}  ({8 * hdr['BytesPerPixel']}-bit file)")
    for key in ("pixel_format", "adc_bit_depth", "exposure_us", "frame_rate"):
        v = find_key(meta, key)
        if v is not None:
            print(f"{key:<18}: {v}")
    ps = meta.get("pixel_size")
    if ps:
        note = f"  ({ps['note']})" if ps.get("note") else ""
        print(f"pixel size        : {ps['x_um']:.4g} x {ps['y_um']:.4g} µm{note}")
    elif "pixel_size" in meta:
        print("pixel size        : not calibrated")
    if n == 0:
        print("!! no frames")
        return

    # Pixel statistics on a sample of frames; skip row 0, which may hold the
    # stamped command text.
    idx = np.unique(np.linspace(0, n - 1, min(n, N_SAMPLE)).astype(int))
    sample = np.asarray(frames[idx])[:, 1:]
    lo, hi = int(sample.min()), int(sample.max())
    print(f"value range       : {lo} .. {hi}   (mean {sample.mean():.1f})")

    if frames.dtype == np.uint16:
        vals = np.unique(sample)
        vals = vals[vals > 0]
        step = int(np.gcd.reduce(vals)) if len(vals) else 0
        if step:
            bits = 16 - int(np.log2(step)) if step & (step - 1) == 0 else None
            note = f"-> {bits}-bit data in a 16-bit container" if bits else ""
            print(f"value step        : {step}  {note}")
        if hi <= 255:
            print("!! 16-bit file but all values <= 255: looks like 8-bit data")
    full = 65535 if frames.dtype == np.uint16 else 255
    sat = (sample >= int(full * 0.98)).mean() * 100
    print(f"saturated pixels  : {sat:.3f} %" + ("   !! overexposed" if sat > 0.1 else ""))

    # Timing and dropped frames.
    if ts is not None and len(np.atleast_1d(ts)) > 1:
        ts = np.atleast_1d(ts)
        t = (ts["camera_timestamp_ns"] - ts["camera_timestamp_ns"][0]) * 1e-9
        gaps = np.diff(ts["frame_id"])
        dropped = int((gaps[gaps > 1] - 1).sum())
        source = "camera clock"
    else:
        t = meta.get("twv_frame_times_s")
        dropped = find_key(meta, "dropped_frames_by_frame_id")
        source = "TWV frame times"
    if t is not None and len(t) > 1:
        dt = np.diff(np.asarray(t, dtype=float))
        print(f"duration          : {t[-1] - t[0]:.3f} s  ({source})")
        print(f"frame rate        : {1 / dt.mean():.2f} fps   "
              f"interval min/max {dt.min() * 1e3:.2f} / {dt.max() * 1e3:.2f} ms")
    if dropped is not None:
        print(f"dropped frames    : {dropped}" + ("   !! frames lost" if dropped else ""))


def main():
    paths = sys.argv[1:]
    if not paths:
        import tkinter as tk
        from tkinter import filedialog
        tk.Tk().withdraw()
        paths = filedialog.askopenfilenames(
            title="Recordings to check",
            filetypes=[("Recordings", "*.twv *.json *.bin *.tif *.avi"), ("All", "*.*")])
    for p in paths:
        try:
            check(p)
        except Exception as e:
            print(f"!! {p}: {e}")


if __name__ == "__main__":
    main()
