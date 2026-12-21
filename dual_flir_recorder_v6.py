#!/usr/bin/env python3
"""
Dual FLIR Recorder v6
=====================
Live view + simultaneous recording from two FLIR / Point Grey cameras
(Spinnaker SDK / PySpin), with:

  * NEW in v6: distance measurement in the live views. Per camera
    pixel-size calibration ("Calibrate..." - from a line drawn on a calibration
    slide, or by typing the pixel size like ImageJ's Set Scale), saved per
    camera serial in calibrations.json and corrected for binning; "Measure"
    mode draws a line and shows its length in µm; optional scale bar; the
    pixel size is written into each recording's .json ("pixel_size").

  * quick controls per camera (FPS, exposure, gain, pixel format)
  * an "All parameters..." window per camera - a FlyCap/SpinView-style
    browser of every GenICam feature (Beginner/Expert/Guru), editable in place
    (trigger, binning, ROI/offsets, black level, gamma, user sets, ...)
  * synchronous start/stop of recording on both cameras
  * recording formats:
      - .twv  (default) - identical layout to FlyCapture2Natan.exe, so existing
                          TWV readers / analysis scripts work unchanged
      - raw .bin + .json, BigTIFF stack, or 8-bit AVI (preview only)
    optionally with a per-frame _timestamps.csv (camera time + PC time +
    frame ID) and .json settings file next to each video, for aligning the
    two cameras and spotting dropped frames ("Save timestamps" and "Save .json"
    are set per camera, e.g. timestamps from only one camera in a bleaching
    experiment; they apply to GUI, experiment tab and TCP recordings alike)
  * a "Bleaching experiment" tab that runs the bleachingtemperature.py
    sequence (record -> block camera -> laser on for t_bleach -> laser off ->
    camera open -> observe -> stop) with your beamblocker.py, including
    series over t_bleach, an events CSV per run and an experiment_log.csv
  * a TCP command server that is a drop-in replacement for
    FlyCapture2Natan.exe: same port (5000), same commands (SETFOLDER,
    RECORDSTART, RECORDSTOP, SNAPSHOT, SNAPSHOT16, SET_FRAMERATE), same
    "OK" reply - so bleachingtemperature.py / camera.py need no changes.

Using it from a script (unchanged):

    import camera
    cam = camera.Camera(fold)          # SETFOLDER
    cam.recordstart(name_video)        # -> both FLIR cameras start recording
    ...
    cam.recordstop()                   # -> both stop

Files written per camera ("File label" field in the GUI, default cam1/cam2;
leave it empty to get exactly the name that was sent):
    <name>_<label>.twv
    <name>_<label>_timestamps.csv   frame, frame_id, camera_timestamp_ns, host_time_s
    <name>_<label>.json             camera settings, frame count, measured fps ...
Read a .twv with     frames, numbers, times, header = read_twv("....twv")
or any recording with   frames, meta, ts = load_recording("....twv")

Requirements:
    Spinnaker SDK + matching PySpin wheel (from Teledyne FLIR)
    pip install numpy opencv-python pillow
    optional: pip install tifffile   (for the TIFF-stack format)

Full documentation: README_dual_flir_recorder_v6.md

Run:  uv run dual_flir_recorder_v6.py [--port 5000] [--host 127.0.0.1]
"""

import argparse
import contextlib
import sys
import datetime
import json
import os
import queue
import re
import socket
import string
import struct
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import webbrowser
from tkinter import ttk, messagebox, filedialog

import numpy as np
import cv2
from PIL import Image, ImageTk

try:
    import PySpin
except ImportError:
    PySpin = None

try:
    import tifffile
except ImportError:
    tifffile = None


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
N_SLOTS = 2
VIEW_W, VIEW_H = 480, 360
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5000   # same port as FlyCapture2Natan.exe / camera.py default
GUI_PERIOD_MS = 50
STREAM_BUFFERS = 30

FMT_TWV = "TWV (.twv, FlyCapture2Natan format)"
FMT_RAW = "Raw (.bin + .json)"
FMT_TIFF = "TIFF stack (.tif)"
FMT_AVI = "AVI 8-bit (.avi, preview only)"
RECORD_FORMATS = [FMT_TWV, FMT_RAW, FMT_TIFF, FMT_AVI]

# extensions that a RECORDSTART/SNAPSHOT name may carry and that we strip
KNOWN_EXTS = {".twv", ".avi", ".bin", ".raw", ".tif", ".tiff", ".png",
              ".npy", ".json", ".mp4"}

COLORMAPS = {
    "Grayscale": None,
    "Inferno": cv2.COLORMAP_INFERNO,
    "Viridis": cv2.COLORMAP_VIRIDIS,
    "Jet": cv2.COLORMAP_JET,
    "Hot": cv2.COLORMAP_HOT,
}

VIS_LEVELS = {"Beginner": 0, "Expert": 1, "Guru": 2}


# ---------------------------------------------------------------------------
# Thread-safe logging (the GUI drains this queue; Tk must only be touched
# from the main thread)
# ---------------------------------------------------------------------------
LOG_QUEUE = queue.Queue()


def log(msg):
    LOG_QUEUE.put(time.strftime("%H:%M:%S  ") + str(msg))


def sanitize(name):
    return re.sub(r'[<>:"/\\|?*\s]+', "_", str(name)).strip("_")


def strip_known_ext(name):
    root, ext = os.path.splitext(name)
    return root if ext.lower() in KNOWN_EXTS else name


def unique_base(base):
    """Never overwrite data: append _2, _3, ... if files already exist."""
    suffixes = (".json", ".bin", ".tif", ".avi", ".twv", "_timestamps.csv")
    candidate, k = base, 2
    while any(os.path.exists(candidate + s) for s in suffixes):
        candidate = f"{base}_{k}"
        k += 1
    return candidate


def _is_timeout(exc):
    code = getattr(exc, "errorcode", None)
    text = str(exc).lower()
    return code == -1011 or "-1011" in text or "timeout" in text or "timed out" in text


# ---------------------------------------------------------------------------
# Spinnaker system (one instance shared by all cameras)
# ---------------------------------------------------------------------------
def _read_str(nodemap, name):
    try:
        node = PySpin.CStringPtr(nodemap.GetNode(name))
        if PySpin.IsAvailable(node) and PySpin.IsReadable(node):
            return node.GetValue()
    except Exception:
        pass
    return None


class SpinSystem:
    def __init__(self):
        self.system = None
        self.cam_list = None

    def scan(self):
        """Return a list of dicts {serial, model, index} for attached cameras."""
        if PySpin is None:
            raise RuntimeError("PySpin is not installed - install the Spinnaker SDK "
                               "and the matching PySpin wheel from Teledyne FLIR.")
        if self.system is None:
            self.system = PySpin.System.GetInstance()
        if self.cam_list is not None:
            self.cam_list.Clear()   # connected cameras keep their own references
        self.cam_list = self.system.GetCameras()
        found = []
        for i in range(self.cam_list.GetSize()):
            cam = self.cam_list.GetByIndex(i)
            tl = cam.GetTLDeviceNodeMap()
            found.append({
                "serial": _read_str(tl, "DeviceSerialNumber") or "",
                "model": _read_str(tl, "DeviceModelName") or "Unknown camera",
                "index": i,
            })
            del cam
        return found

    def get_camera(self, info):
        if info["serial"]:
            try:
                return self.cam_list.GetBySerial(info["serial"])
            except Exception:
                pass
        return self.cam_list.GetByIndex(info["index"])

    def release(self):
        try:
            if self.cam_list is not None:
                self.cam_list.Clear()
        except Exception:
            pass
        self.cam_list = None
        try:
            if self.system is not None:
                self.system.ReleaseInstance()
        except Exception:
            pass
        self.system = None


# ---------------------------------------------------------------------------
# One FLIR camera
# ---------------------------------------------------------------------------
class FlirCamera:
    def __init__(self, cam_ptr, serial, model):
        self.cam = cam_ptr
        self.serial = serial
        self.model = model
        self.cam.Init()
        self.nodemap = self.cam.GetNodeMap()
        self.tl_nodemap = self.cam.GetTLDeviceNodeMap()
        self.stream_nodemap = self.cam.GetTLStreamNodeMap()
        self.acq_lock = threading.RLock()
        self.pause_req = threading.Event()
        self.streaming = False

        self.set_enum("AcquisitionMode", "Continuous")
        # Recording must not lose frames: hand them out oldest-first from a
        # reasonably deep buffer (the default "NewestOnly" silently drops).
        nm = self.stream_nodemap
        self.set_enum("StreamBufferHandlingMode", "OldestFirst", nm)
        self.set_enum("StreamBufferCountMode", "Manual", nm)
        if not self.set_int("StreamBufferCountManual", STREAM_BUFFERS, nm):
            self.set_int("StreamDefaultBufferCount", STREAM_BUFFERS, nm)

    # -- generic node helpers ------------------------------------------------
    def _nm(self, nm):
        return self.nodemap if nm is None else nm

    def set_enum(self, name, entry, nm=None):
        try:
            node = PySpin.CEnumerationPtr(self._nm(nm).GetNode(name))
            if not (PySpin.IsAvailable(node) and PySpin.IsWritable(node)):
                return False
            e = node.GetEntryByName(entry)
            if not (PySpin.IsAvailable(e) and PySpin.IsReadable(e)):
                return False
            node.SetIntValue(e.GetValue())
            return True
        except Exception:
            return False

    def get_enum(self, name, nm=None):
        try:
            node = PySpin.CEnumerationPtr(self._nm(nm).GetNode(name))
            if PySpin.IsAvailable(node) and PySpin.IsReadable(node):
                return node.GetCurrentEntry().GetSymbolic()
        except Exception:
            pass
        return None

    def list_enum(self, name, nm=None):
        try:
            node = PySpin.CEnumerationPtr(self._nm(nm).GetNode(name))
            if not (PySpin.IsAvailable(node) and PySpin.IsReadable(node)):
                return []
            out = []
            for en in node.GetEntries():
                e = PySpin.CEnumEntryPtr(en)
                if PySpin.IsAvailable(e) and PySpin.IsReadable(e):
                    out.append(e.GetSymbolic())
            return out
        except Exception:
            return []

    def get_float(self, name, default=None, nm=None):
        try:
            node = PySpin.CFloatPtr(self._nm(nm).GetNode(name))
            if PySpin.IsAvailable(node) and PySpin.IsReadable(node):
                return node.GetValue()
        except Exception:
            pass
        return default

    def set_float(self, name, value, nm=None):
        """Set (clamped to the node's range). Returns the value actually set, or None."""
        try:
            node = PySpin.CFloatPtr(self._nm(nm).GetNode(name))
            if PySpin.IsAvailable(node) and PySpin.IsWritable(node):
                v = max(node.GetMin(), min(node.GetMax(), float(value)))
                node.SetValue(v)
                return node.GetValue()
        except Exception as e:
            log(f"[{self.serial}] could not set {name}: {e}")
        return None

    def get_int(self, name, default=None, nm=None):
        try:
            node = PySpin.CIntegerPtr(self._nm(nm).GetNode(name))
            if PySpin.IsAvailable(node) and PySpin.IsReadable(node):
                return node.GetValue()
        except Exception:
            pass
        return default

    def set_int(self, name, value, nm=None):
        try:
            node = PySpin.CIntegerPtr(self._nm(nm).GetNode(name))
            if PySpin.IsAvailable(node) and PySpin.IsWritable(node):
                lo, hi = node.GetMin(), node.GetMax()
                v = max(lo, min(hi, int(value)))
                inc = node.GetInc()
                if inc and inc > 1:
                    v = lo + round((v - lo) / inc) * inc
                node.SetValue(int(v))
                return True
        except Exception:
            pass
        return False

    def set_bool(self, name, value, nm=None):
        try:
            node = PySpin.CBooleanPtr(self._nm(nm).GetNode(name))
            if PySpin.IsAvailable(node) and PySpin.IsWritable(node):
                node.SetValue(bool(value))
                return True
        except Exception:
            pass
        return False

    def float_range(self, name, nm=None):
        """(min, max) of a float node right now, or None."""
        try:
            node = PySpin.CFloatPtr(self._nm(nm).GetNode(name))
            if PySpin.IsAvailable(node) and PySpin.IsReadable(node):
                return node.GetMin(), node.GetMax()
        except Exception:
            pass
        return None

    def is_writable(self, name, nm=None):
        try:
            node = self._nm(nm).GetNode(name)
            return node is not None and PySpin.IsAvailable(node) and PySpin.IsWritable(node)
        except Exception:
            return False

    def get_bool(self, name, default=None, nm=None):
        try:
            node = PySpin.CBooleanPtr(self._nm(nm).GetNode(name))
            if PySpin.IsAvailable(node) and PySpin.IsReadable(node):
                return node.GetValue()
        except Exception:
            pass
        return default

    # -- auto modes / frame-rate enable (FlyCap-style "Auto" checkboxes) ----
    def get_auto(self, which):
        """which: 'exposure' | 'gain' | 'fps'. True = camera controls it."""
        if which == "exposure":
            v = self.get_enum("ExposureAuto")
            return v is not None and v != "Off"
        if which == "gain":
            v = self.get_enum("GainAuto")
            return v is not None and v != "Off"
        en = self.get_bool("AcquisitionFrameRateEnable")
        if en is None:
            en = self.get_bool("AcquisitionFrameRateEnabled")
        if en is None:      # some older firmware: AcquisitionFrameRateAuto enum instead
            v = self.get_enum("AcquisitionFrameRateAuto")
            return v is not None and v != "Off"
        return not en       # frame rate not fixed -> runs as fast as exposure allows

    def set_auto(self, which, on):
        if which == "exposure":
            return self.set_enum("ExposureAuto", "Continuous" if on else "Off")
        if which == "gain":
            return self.set_enum("GainAuto", "Continuous" if on else "Off")
        ok = self.set_bool("AcquisitionFrameRateEnable", not on)
        ok = self.set_bool("AcquisitionFrameRateEnabled", not on) or ok
        ok = self.set_enum("AcquisitionFrameRateAuto", "Continuous" if on else "Off") or ok
        return ok

    def current_fps(self):
        """Frame rate the camera will actually run at."""
        return self.get_float("AcquisitionResultingFrameRate") or \
            self.get_float("AcquisitionFrameRate")

    def probe_fps_max(self):
        """Highest frame rate the sensor can do with the current pixel format/ROI/
        binning (reached with the shortest exposure). Changes nothing permanently.
        Used as the FPS slider range, like FlyCap."""
        rng = self.float_range("AcquisitionFrameRate")
        best = rng[1] if rng else None
        exp_rng = self.float_range("ExposureTime")
        exp = self.get_float("ExposureTime")
        if exp_rng is None or exp is None or not self.is_writable("ExposureTime"):
            return best
        try:
            self.set_float("ExposureTime", exp_rng[0])
            r = self.float_range("AcquisitionFrameRate")
            if r:
                best = max(best or 0, r[1])
        finally:
            self.set_float("ExposureTime", exp)
        return best

    # -- quick settings ------------------------------------------------------
    def set_fps(self, fps):
        self.set_enum("AcquisitionFrameRateAuto", "Off")
        self.set_bool("AcquisitionFrameRateEnable", True)    # newer firmware
        self.set_bool("AcquisitionFrameRateEnabled", True)   # older firmware
        return self.set_float("AcquisitionFrameRate", fps)

    def set_exposure(self, exposure_us):
        self.set_enum("ExposureAuto", "Off")
        return self.set_float("ExposureTime", exposure_us)

    def set_gain(self, gain_db):
        self.set_enum("GainAuto", "Off")
        return self.set_float("Gain", gain_db)

    def set_pixel_format(self, name):
        with self.paused():
            return self.set_enum("PixelFormat", name)

    def summary(self):
        """Settings stored in each recording's .json."""
        return {
            "camera_model": self.model,
            "camera_serial": self.serial,
            "pixel_format": self.get_enum("PixelFormat"),
            "adc_bit_depth": self.get_enum("AdcBitDepth"),
            "width": self.get_int("Width"),
            "height": self.get_int("Height"),
            "offset_x": self.get_int("OffsetX"),
            "offset_y": self.get_int("OffsetY"),
            "binning_h": self.get_int("BinningHorizontal"),
            "binning_v": self.get_int("BinningVertical"),
            "exposure_us": self.get_float("ExposureTime"),
            "exposure_auto": self.get_enum("ExposureAuto"),
            "gain_db": self.get_float("Gain"),
            "gain_auto": self.get_enum("GainAuto"),
            "gamma": self.get_float("Gamma"),
            "black_level": self.get_float("BlackLevel"),
            "frame_rate_setting": self.get_float("AcquisitionFrameRate"),
            "frame_rate_resulting": self.get_float("AcquisitionResultingFrameRate"),
            "trigger_mode": self.get_enum("TriggerMode"),
            "trigger_source": self.get_enum("TriggerSource"),
            "device_temperature_C": self.get_float("DeviceTemperature"),
        }

    # -- acquisition ---------------------------------------------------------
    def start_stream(self):
        with self.acq_lock:
            if not self.streaming:
                self.cam.BeginAcquisition()
                self.streaming = True

    def stop_stream(self):
        with self.acq_lock:
            if self.streaming:
                try:
                    self.cam.EndAcquisition()
                except Exception:
                    pass
                self.streaming = False

    @contextlib.contextmanager
    def paused(self):
        """Temporarily stop acquisition (needed to change locked features such
        as PixelFormat, binning, Width/Height)."""
        self.pause_req.set()
        try:
            with self.acq_lock:
                was = self.streaming
                if was:
                    self.stop_stream()
                try:
                    yield
                finally:
                    if was:
                        self.start_stream()
        finally:
            self.pause_req.clear()

    def grab(self, timeout_ms=100):
        """Return (array, frame_id, camera_timestamp_ns, incomplete) or None on timeout."""
        with self.acq_lock:
            if not self.streaming:
                return None
            try:
                img = self.cam.GetNextImage(timeout_ms)
            except Exception as e:
                if _is_timeout(e):
                    return None
                raise
            try:
                if img.IsIncomplete():
                    return (None, 0, 0, True)
                arr = img.GetNDArray().copy()
                return (arr, img.GetFrameID(), img.GetTimeStamp(), False)
            finally:
                img.Release()

    def close(self):
        self.stop_stream()
        try:
            self.cam.DeInit()
        except Exception:
            pass
        self.nodemap = self.tl_nodemap = self.stream_nodemap = None
        self.cam = None


# ---------------------------------------------------------------------------
# TWV format - byte-for-byte the layout written by FlyCapture2Natan.exe
# (TWVWriter / TArVideoHeader / TArFrameHeader, all structs Pack=1, little endian)
#
#   file header  TArVideoHeader, 58 bytes:
#       u16 VideoID = 6743, u16 VideoVersion = 20, u16 VideoLicence = 0,
#       u32 VideoHeaderSize = 58, u32 RecordedFrames (patched in on close),
#       TArFrameData (40 bytes):
#           u16 HeaderSize = 60 (frame header size), u16 FrameDataIncl = 0,
#           u16 ROI.Left, u16 ROI.Top, u16 ROI.Width, u16 ROI.Height,
#           u16 BytesPerPixel (1 for 8-bit, 2 for >8-bit),
#           f64 FrameRate, f64 Exposure, f64 Gain, u16 RecTrapDataNo = 0
#       f32 CalibrationData.ImageToSampleScale = 1.0
#   then per frame:
#       TArFrameHeader, 60 bytes: u32 FrameNumber (0,1,2...), f32 FrameTime
#       (s since first recorded frame, camera clock), f32 LaserPower = 0,
#       4 x TrapData (3 x f32 each) = 0
#       Width*Height*BytesPerPixel bytes of raw image data (row-major)
#
# FlyCapture2Natan also writes the text of the last TCP command it received
# (e.g. "RECORDSTART C:\...\name.twv") followed by bytes 00 FF 00 FF into
# the first bytes of every frame. That is reproduced when "embed command
# string" is enabled (the default), so the files match the old ones exactly.
# Note: FlyCapture2Natan stored an embedded-shutter register value in
# FrameRate and zero Gain; here the real FPS, exposure (us) and gain (dB)
# are stored instead - no other fields change.
# ---------------------------------------------------------------------------
TWV_VIDEO_ID = 6743
TWV_VERSION = 20
TWV_VIDEO_HEADER = struct.Struct("<HHHII" "HH" "HHHH" "H" "ddd" "H" "f")   # 58 bytes
TWV_FRAME_HEADER = struct.Struct("<Iff12f")                               # 60 bytes
TWV_INFO_TERMINATOR = bytes([0, 255, 0, 255])
assert TWV_VIDEO_HEADER.size == 58 and TWV_FRAME_HEADER.size == 60


def _twv_header_bytes(n_frames, width, height, bpp, fps, exposure, gain):
    return TWV_VIDEO_HEADER.pack(
        TWV_VIDEO_ID, TWV_VERSION, 0, TWV_VIDEO_HEADER.size, int(n_frames),
        TWV_FRAME_HEADER.size, 0,
        0, 0, int(width), int(height),
        int(bpp),
        float(fps or 0.0), float(exposure or 0.0), float(gain or 0.0),
        0,
        1.0)


class TWVFile:
    """Writes a .twv video identical in layout to FlyCapture2Natan.exe."""

    def __init__(self, path, first_frame, fps=0.0, exposure=0.0, gain=0.0):
        a = first_frame
        if a.ndim != 2:
            raise ValueError("TWV holds single-channel (mono/Bayer) frames only - "
                             "choose a Mono or Bayer pixel format")
        if a.dtype not in (np.uint8, np.uint16):
            raise ValueError(f"TWV supports 8/16-bit data, got {a.dtype}")
        self.h, self.w = a.shape
        if self.w > 65535 or self.h > 65535:
            raise ValueError("frame too large for TWV (16-bit width/height)")
        self.dtype = a.dtype
        self.bpp = a.dtype.itemsize
        self.params = (fps, exposure, gain)
        self.n = 0
        self.t0_ns = None
        self.f = open(path, "w+b")
        self.f.write(_twv_header_bytes(0, self.w, self.h, self.bpp, *self.params))

    def write(self, arr, cam_ts_ns, info=None):
        if arr.shape != (self.h, self.w) or arr.dtype != self.dtype:
            raise ValueError(f"frame {arr.shape}/{arr.dtype} does not match the video "
                             f"({self.h}x{self.w}/{self.dtype})")
        if self.t0_ns is None:
            self.t0_ns = cam_ts_ns
        t = (cam_ts_ns - self.t0_ns) * 1e-9
        self.f.write(TWV_FRAME_HEADER.pack(self.n, t, 0.0, *([0.0] * 12)))
        data = np.ascontiguousarray(arr, dtype=self.dtype.newbyteorder("<"))
        if info:
            buf = bytearray(data.tobytes())
            stamp = info.encode("ascii", "replace") + TWV_INFO_TERMINATOR
            stamp = stamp[:len(buf)]
            buf[:len(stamp)] = stamp
            self.f.write(buf)
        else:
            data.tofile(self.f)
        self.n += 1

    def close(self):
        self.f.seek(0)
        self.f.write(_twv_header_bytes(self.n, self.w, self.h, self.bpp, *self.params))
        self.f.close()


def read_twv(path, mmap=True):
    """Read a .twv file (from this program or FlyCapture2Natan.exe).

    Returns (frames, frame_numbers, frame_times_s, header_dict).
    frames is an (n, height, width) uint8/uint16 array (a read-only memmap
    by default, so large videos are not loaded into RAM).
    """
    with open(path, "rb") as f:
        raw = f.read(TWV_VIDEO_HEADER.size)
    v = TWV_VIDEO_HEADER.unpack(raw)
    hdr = dict(VideoID=v[0], VideoVersion=v[1], VideoLicence=v[2], VideoHeaderSize=v[3],
               RecordedFrames=v[4], FrameHeaderSize=v[5], FrameDataIncl=v[6],
               Left=v[7], Top=v[8], Width=v[9], Height=v[10], BytesPerPixel=v[11],
               FrameRate=v[12], Exposure=v[13], Gain=v[14], RecTrapDataNo=v[15],
               ImageToSampleScale=v[16])
    if hdr["VideoID"] != TWV_VIDEO_ID:
        raise ValueError(f"{path}: not a TWV file (VideoID {hdr['VideoID']})")
    h, w, bpp = hdr["Height"], hdr["Width"], hdr["BytesPerPixel"]
    fh = hdr["FrameHeaderSize"]
    frame_bytes = h * w * bpp
    rec = np.dtype([("hdr", np.uint8, fh), ("img", np.uint8, frame_bytes)])
    n_file = (os.path.getsize(path) - hdr["VideoHeaderSize"]) // rec.itemsize
    n = hdr["RecordedFrames"] or n_file      # 0 if the recording was not closed
    n = min(n, n_file)
    if mmap:
        data = np.memmap(path, dtype=rec, mode="r", offset=hdr["VideoHeaderSize"], shape=(n,))
    else:
        with open(path, "rb") as f:
            f.seek(hdr["VideoHeaderSize"])
            data = np.fromfile(f, dtype=rec, count=n)
    pix = np.dtype("<u2") if bpp == 2 else np.dtype(np.uint8)
    frames = data["img"].view(pix).reshape(n, h, w)
    fhdr = data["hdr"][:, :8].copy().view(np.dtype([("num", "<u4"), ("time", "<f4")])).ravel()
    return frames, fhdr["num"].astype(np.int64), fhdr["time"].astype(np.float64), hdr


# ---------------------------------------------------------------------------
# Disk writer (one thread per camera per recording)
# ---------------------------------------------------------------------------
class FrameWriter(threading.Thread):
    def __init__(self, base_path, fmt, meta, timestamps=True, save_json=True,
                 info_getter=None):
        super().__init__(daemon=True, name=f"writer-{os.path.basename(base_path)}")
        self.base = base_path
        self.fmt = fmt
        self.meta = dict(meta)
        # the raw .bin can't be read back without its .json
        self.save_json = save_json or fmt == FMT_RAW
        self.timestamps = timestamps
        self.meta["timestamps_saved"] = self.timestamps
        self.info_getter = info_getter
        self.q = queue.Queue()
        self.n = 0
        self.dropped = 0
        self.failed = False
        self._first_cts = None
        self._last_cts = None
        self._first_host = None
        self._last_host = None
        self._last_fid = None

    @property
    def backlog(self):
        return self.q.qsize()

    def put(self, arr, frame_id, cam_ts, host_ts):
        if not self.failed:
            info = self.info_getter() if self.info_getter is not None else None
            self.q.put((arr, frame_id, cam_ts, host_ts, info))

    def finish(self):
        self.q.put(None)

    # -- format backends -------------------------------------------------
    def _open(self, arr):
        self.meta["frame_shape"] = list(arr.shape)
        self.meta["dtype"] = str(arr.dtype)
        if self.fmt == FMT_TWV:
            path = self.base + ".twv"
            self.meta["data_file"] = os.path.basename(path)
            m = self.meta
            return TWVFile(path, arr,
                           fps=m.get("frame_rate_resulting") or m.get("frame_rate_setting"),
                           exposure=m.get("exposure_us"), gain=m.get("gain_db"))
        if self.fmt == FMT_TIFF:
            path = self.base + ".tif"
            self.meta["data_file"] = os.path.basename(path)
            return tifffile.TiffWriter(path, bigtiff=True)
        if self.fmt == FMT_AVI:
            path = self.base + ".avi"
            self.meta["data_file"] = os.path.basename(path)
            fps = self.meta.get("frame_rate_resulting") or self.meta.get("frame_rate_setting") or 30
            h, w = arr.shape[:2]
            color = arr.ndim == 3
            for code in ("FFV1", "MJPG"):
                vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*code), float(fps), (w, h), color)
                if vw.isOpened():
                    self.meta["avi_codec"] = code
                    return vw
            raise RuntimeError("OpenCV could not open an AVI writer")
        path = self.base + ".bin"
        self.meta["data_file"] = os.path.basename(path)
        return open(path, "wb")

    def _write(self, writer, arr, cts=0, info=None):
        if self.fmt == FMT_TWV:
            writer.write(arr, cts, info)
        elif self.fmt == FMT_TIFF:
            if hasattr(writer, "write"):
                writer.write(arr, contiguous=True)
            else:
                writer.save(arr, contiguous=True)
        elif self.fmt == FMT_AVI:
            if arr.dtype == np.uint16:
                arr = (arr >> 8).astype(np.uint8)
            elif arr.dtype != np.uint8:
                arr = cv2.normalize(arr, None, 0, 255, cv2.NORM_MINMAX, dtype=cv2.CV_8U)
            writer.write(arr)
        else:
            np.ascontiguousarray(arr).tofile(writer)

    def _close(self, writer):
        if writer is None:
            return
        if self.fmt == FMT_AVI:
            writer.release()
        else:
            writer.close()

    def _write_json(self, complete):
        if not self.save_json:
            return
        m = dict(self.meta)
        m["n_frames"] = self.n
        m["dropped_frames_by_frame_id"] = self.dropped
        m["complete"] = complete
        if self._first_cts is not None and self.n > 1:
            dur = (self._last_cts - self._first_cts) * 1e-9
            m["duration_s_camera_clock"] = dur
            m["mean_fps_camera_clock"] = (self.n - 1) / dur if dur > 0 else None
            m["duration_s_host_clock"] = self._last_host - self._first_host
        if self._first_host is not None:
            m["first_frame_host_time"] = self._first_host
            m["first_frame_host_time_iso"] = datetime.datetime.fromtimestamp(
                self._first_host).isoformat(timespec="milliseconds")
        with open(self.base + ".json", "w") as f:
            json.dump(m, f, indent=2)

    def run(self):
        writer = None
        ts_file = None
        try:
            if self.timestamps:
                ts_file = open(self.base + "_timestamps.csv", "w")
                ts_file.write("frame,frame_id,camera_timestamp_ns,host_time_s\n")
            self._write_json(complete=False)
            while True:
                item = self.q.get()
                if item is None:
                    break
                arr, fid, cts, host, info = item
                if writer is None:
                    writer = self._open(arr)
                self._write(writer, arr, cts, info)
                if ts_file is not None:
                    ts_file.write(f"{self.n},{fid},{cts},{host:.6f}\n")
                if self._last_fid is not None and fid > self._last_fid + 1:
                    self.dropped += fid - self._last_fid - 1
                self._last_fid = fid
                if self._first_cts is None:
                    self._first_cts, self._first_host = cts, host
                self._last_cts, self._last_host = cts, host
                self.n += 1
        except Exception as e:
            self.failed = True
            log(f"WRITE ERROR ({os.path.basename(self.base)}): {e}")
            # discard whatever is still queued so memory doesn't grow
            with contextlib.suppress(queue.Empty):
                while True:
                    self.q.get_nowait()
        finally:
            with contextlib.suppress(Exception):
                self._close(writer)
            if ts_file is not None:
                ts_file.close()
            with contextlib.suppress(Exception):
                self._write_json(complete=not self.failed)
            name = self.meta.get("data_file") or os.path.basename(self.base)
            msg = f"Saved {self.n} frames -> {name}"
            if self.dropped:
                msg += f"  (WARNING: {self.dropped} frame(s) missing by frame ID)"
            log(msg)


def load_recording(path, mmap=True):
    """Load a recording made by this program.

    path: any of the files (.twv / .bin / .json / .tif / _timestamps.csv).
    Returns (frames, meta, timestamps) where frames is (n, h, w[, c]) and
    timestamps is a structured array with fields frame, frame_id,
    camera_timestamp_ns, host_time_s (None if no _timestamps.csv was saved; for
    a .twv the per-frame times are then in meta["twv_frame_times_s"]).
    """
    if path.lower().endswith(".twv"):
        frames, nums, times, hdr = read_twv(path, mmap=mmap)
        base = path[:-4]
        meta = {}
        if os.path.exists(base + ".json"):
            with open(base + ".json") as f:
                meta = json.load(f)
        meta.update(twv_header=hdr, twv_frame_numbers=nums, twv_frame_times_s=times)
        ts = None
        if os.path.exists(base + "_timestamps.csv"):
            ts = np.genfromtxt(base + "_timestamps.csv", delimiter=",", names=True,
                               dtype=None, encoding=None)
        return frames, meta, ts
    base = path
    for suf in ("_timestamps.csv", ".json", ".bin", ".tif", ".tiff", ".avi", ".twv"):
        if base.endswith(suf):
            base = base[: -len(suf)]
            break
    with open(base + ".json") as f:
        meta = json.load(f)
    if meta.get("data_file", "").endswith(".twv"):
        return load_recording(base + ".twv", mmap)
    ts = None
    if os.path.exists(base + "_timestamps.csv"):
        ts = np.genfromtxt(base + "_timestamps.csv", delimiter=",", names=True,
                           dtype=None, encoding=None)
    data_path = os.path.join(os.path.dirname(base), meta.get("data_file", ""))
    n, shape, dtype = meta["n_frames"], tuple(meta.get("frame_shape", ())), meta.get("dtype")
    if data_path.endswith(".bin"):
        if mmap:
            frames = np.memmap(data_path, dtype=dtype, mode="r", shape=(n,) + shape)
        else:
            frames = np.fromfile(data_path, dtype=dtype).reshape((n,) + shape)
    elif data_path.endswith(".tif"):
        frames = tifffile.imread(data_path)
    else:
        cap = cv2.VideoCapture(data_path)
        out = []
        while True:
            ok, fr = cap.read()
            if not ok:
                break
            out.append(fr)
        frames = np.array(out)
    return frames, meta, ts


# ---------------------------------------------------------------------------
# A camera "slot": camera + capture thread + current writer
# ---------------------------------------------------------------------------
class CameraSlot:
    def __init__(self, index):
        self.index = index
        self.label = f"cam{index + 1}"
        self.fmt = FMT_TWV          # recording format for this camera
        self.include = True
        self.timestamps = True      # write _timestamps.csv for this camera
        self.save_json = True       # write .json for this camera (raw .bin always does)
        self.cam = None
        self.scale_info = None      # callable -> dict with the pixel size (set by the GUI)
        self.latest = None
        self.fps = 0.0
        self.n_incomplete = 0
        self.writer = None
        self.writer_lock = threading.Lock()
        self.stop_evt = threading.Event()
        self.thread = None

    @property
    def tag(self):
        return self.label or f"cam{self.index + 1}"

    @property
    def connected(self):
        return self.cam is not None

    @property
    def recording(self):
        return self.writer is not None

    def connect(self, flir_cam):
        self.cam = flir_cam
        self.latest = None
        self.n_incomplete = 0
        self.cam.start_stream()
        self.stop_evt.clear()
        self.thread = threading.Thread(target=self._loop, daemon=True,
                                       name=f"capture-{self.label}")
        self.thread.start()

    def disconnect(self):
        self.detach_writer()
        self.stop_evt.set()
        if self.thread is not None:
            self.thread.join(timeout=2)
        self.thread = None
        if self.cam is not None:
            self.cam.close()
        self.cam = None
        self.latest = None
        self.fps = 0.0

    def attach_writer(self, writer):
        with self.writer_lock:
            self.writer = writer

    def detach_writer(self):
        with self.writer_lock:
            w, self.writer = self.writer, None
        if w is not None:
            w.finish()
        return w

    def _loop(self):
        cam = self.cam
        t0, count, last_err = time.perf_counter(), 0, 0.0
        while not self.stop_evt.is_set():
            if cam.pause_req.is_set() or not cam.streaming:
                time.sleep(0.005)
                continue
            try:
                res = cam.grab(timeout_ms=100)
            except Exception as e:
                if time.time() - last_err > 2:
                    log(f"[{self.tag}] capture error: {e}")
                    last_err = time.time()
                time.sleep(0.02)
                continue
            if res is None:
                continue
            arr, fid, cts, incomplete = res
            host = time.time()
            if incomplete:
                self.n_incomplete += 1
                continue
            self.latest = arr
            with self.writer_lock:
                if self.writer is not None:
                    self.writer.put(arr, fid, cts, host)
            count += 1
            now = time.perf_counter()
            if now - t0 >= 1.0:
                self.fps = count / (now - t0)
                t0, count = now, 0

    def save_snapshot(self, path, force16=False):
        arr = self.latest
        if arr is None:
            return False
        if force16 and arr.dtype == np.uint8:
            arr = arr.astype(np.uint16) << 8
        ext = os.path.splitext(path)[1].lower()
        if ext == ".npy":
            np.save(path, arr)
        elif ext in (".tif", ".tiff") and tifffile is not None:
            tifffile.imwrite(path, arr)
        else:
            cv2.imwrite(path, arr)  # PNG/TIFF keep 16-bit mono data
        return True


# ---------------------------------------------------------------------------
# Recording controller - used by both the GUI and the TCP server
# ---------------------------------------------------------------------------
class RecordController:
    def __init__(self, slots):
        self.slots = slots
        self.lock = threading.RLock()
        self.folder = os.getcwd()
        self.folder_version = 0
        self.embed_info = False       # FlyCapture2Natan-style command text in first pixels (off in v6)
        self.info_string = "FMF"      # FlyCapture2Natan's initial value
        self.recording = False
        self.rec_name = None
        self.rec_t0 = None
        self.writers = []

    def set_folder(self, folder):
        folder = folder.strip().strip('"').strip("'")
        if not folder:
            return
        with self.lock:
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError as e:
                log(f"Cannot create folder {folder}: {e}")
                return
            if folder != self.folder:
                self.folder = folder
                self.folder_version += 1
                log(f"Folder: {folder}")

    def start(self, name):
        with self.lock:
            if self.recording:
                log("RECORDSTART while recording - stopping the previous recording first")
                self.stop()
            name = sanitize(strip_known_ext(name.strip())) or \
                datetime.datetime.now().strftime("rec_%Y%m%d_%H%M%S")
            active = [s for s in self.slots if s.connected and s.include]
            if not active:
                log("Record: no connected camera is selected for recording")
                return False
            os.makedirs(self.folder, exist_ok=True)

            # prepare everything first, then attach the writers back to back
            prepared = []
            for s in active:
                fmt = s.fmt   # each camera has its own recording format
                if fmt == FMT_TWV and s.latest is not None and (
                        s.latest.ndim != 2 or s.latest.dtype not in (np.uint8, np.uint16)):
                    log(f"[{s.tag}] TWV needs a Mono/Bayer pixel format (8 or 16 bit) - "
                        "recording raw .bin instead")
                    fmt = FMT_RAW
                if fmt == FMT_TIFF and tifffile is None:
                    log(f"[{s.tag}] tifffile not installed - recording raw .bin instead")
                    fmt = FMT_RAW
                info_getter = (lambda: self.info_string) \
                    if (fmt == FMT_TWV and self.embed_info) else None
                label = sanitize(s.label)
                fname = f"{name}_{label}" if label else name
                base = unique_base(os.path.join(self.folder, fname))
                meta = s.cam.summary()
                meta.update(recording_name=name, camera_label=s.label, format=fmt,
                            created_by="dual_flir_recorder_v6.py")
                try:
                    meta["pixel_size"] = s.scale_info() if s.scale_info else None
                except Exception as e:
                    log(f"[{s.tag}] could not read the pixel size calibration: {e}")
                w = FrameWriter(base, fmt, meta, timestamps=s.timestamps,
                                save_json=s.save_json, info_getter=info_getter)
                w.start()
                prepared.append((s, w))
            for s, w in prepared:
                s.attach_writer(w)
            self.writers = [w for w in self.writers if w.is_alive()] + [w for _, w in prepared]
            self.recording = True
            self.rec_name = name
            self.rec_t0 = time.time()
            log(f"RECORD START  '{name}'  on " +
                ", ".join(f"{s.tag} ({w.fmt.split(' ')[0]})" for s, w in prepared))
            return True

    def stop(self):
        with self.lock:
            if not self.recording:
                return
            for s in self.slots:
                s.detach_writer()
            dur = time.time() - self.rec_t0
            self.recording = False
            log(f"RECORD STOP   '{self.rec_name}'  after {dur:.1f} s")

    def snapshot(self, name, force16=False):
        name = os.path.basename(name.strip()) or \
            datetime.datetime.now().strftime("snap_%Y%m%d_%H%M%S")
        root, ext = os.path.splitext(name)
        if ext.lower() not in KNOWN_EXTS | {".jpg", ".jpeg", ".bmp"}:
            root, ext = name, ".png"
        if ext.lower() in (".twv", ".avi", ".bin", ".raw", ".json", ".mp4"):
            ext = ".png"
        if force16:
            ext = ".tif"
        os.makedirs(self.folder, exist_ok=True)
        for s in self.slots:
            if s.connected and s.include:
                label = sanitize(s.label)
                base = os.path.join(self.folder, f"{sanitize(root)}_{label}" if label
                                    else sanitize(root))
                path, k = base + ext, 2
                while os.path.exists(path):
                    path, k = f"{base}_{k}{ext}", k + 1
                if s.save_snapshot(path, force16=force16):
                    log(f"Snapshot -> {os.path.basename(path)}")

    def backlog(self):
        return sum(w.backlog for w in self.writers if w.is_alive())

    def wait_writers(self, timeout=None):
        for w in self.writers:
            w.join(timeout)

    def set_framerate(self, fps):
        for s in self.slots:
            if s.connected:
                v = s.cam.set_fps(fps)
                log(f"[{s.tag}] frame rate -> {v}")

    def handle_command(self, text):
        # like FlyCapture2Natan: the last received message is what gets stamped
        # into the first pixels of each recorded frame
        msg = text.replace("\r", "").replace("\n", " ").strip()
        for line in text.replace("\r", "").split("\n"):
            line = line.strip()
            if not line:
                continue
            parts = line.split(maxsplit=1)
            cmd, arg = parts[0].upper(), (parts[1].strip() if len(parts) > 1 else "")
            log(f"TCP <- {line}")
            try:
                if cmd == "SETFOLDER":
                    self.set_folder(arg)
                elif cmd == "RECORDSTART":
                    self.start(arg)
                elif cmd == "RECORDSTOP":
                    self.stop()
                elif cmd == "SNAPSHOT":
                    self.snapshot(arg)
                elif cmd == "SNAPSHOT16":
                    self.snapshot(arg, force16=True)
                elif cmd == "SET_FRAMERATE":
                    self.set_framerate(float(arg))
                elif cmd in ("START_TRACKING", "STOP_TRACKING", "STOP_AND_SAVE_TRACKING"):
                    log(f"{cmd}: tracking is not implemented here - ignored")
                else:
                    log(f"Unknown command: {cmd}")
            except Exception as e:
                log(f"Command '{line}' failed: {e}")
        if msg:
            self.info_string = msg


# ---------------------------------------------------------------------------
# TCP server compatible with talker.py / camera.py
# ---------------------------------------------------------------------------
class CommandServer(threading.Thread):
    def __init__(self, controller, host, port):
        super().__init__(daemon=True, name="tcp-server")
        self.controller = controller
        self.stop_evt = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != "nt":  # on Windows SO_REUSEADDR would allow double binding
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))   # raises here if the port is busy
        self.sock.listen(5)
        self.sock.settimeout(0.5)

    def run(self):
        while not self.stop_evt.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                chunks = []
                try:
                    conn.settimeout(2.0)
                    data = conn.recv(8192)
                    conn.settimeout(0.05)       # collect anything still in flight
                    while data:
                        chunks.append(data)
                        data = conn.recv(8192)
                except (socket.timeout, OSError):
                    pass
                with contextlib.suppress(OSError):
                    conn.sendall(b"OK\r\n")    # same reply as FlyCapture2Natan
            text = b"".join(chunks).decode("utf-8", errors="replace")
            if text.strip():
                self.controller.handle_command(text)

    def stop(self):
        self.stop_evt.set()
        with contextlib.suppress(Exception):
            self.sock.close()


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------
SAT_WHITE = np.array([255, 255, 255], np.uint8)
SAT_RED = np.array([255, 0, 0], np.uint8)


def full_scale(arr):
    if arr.dtype == np.uint8:
        return 255
    if arr.dtype == np.uint16:
        return 65535
    return None


def saturation_level(arr):
    """Pixel value counted as saturated. Spinnaker puts 10/12-bit ADC data in
    the top bits of Mono16 (max 65472 / 65520), hence the 2 % margin."""
    fs = full_scale(arr)
    return None if fs is None else int(fs * 0.98)


def render_frame(arr, cmap_name, auto_contrast, sat_mode="white"):
    """Raw frame -> RGB uint8 for display.

    Fixed scaling (default) maps 0..full scale of the pixel format to black..
    white, like FlyCap. Auto contrast stretches min..max, but falls back to
    fixed scaling when the image is (nearly) uniform - a fully saturated frame
    used to come out black because max == min.
    Saturated pixels are painted pure white (or red with sat_mode="red"),
    whatever the colormap.
    """
    if arr.ndim == 3:   # native colour format (BGR)
        img = arr if arr.dtype == np.uint8 else cv2.normalize(
            arr, None, 0, 255, cv2.NORM_MINMAX, dtype=cv2.CV_8U)
        return cv2.cvtColor(img, cv2.COLOR_BGR2RGB)

    fs = full_scale(arr)
    lo, hi = 0.0, float(fs if fs is not None else max(1, arr.max()))
    if auto_contrast:
        mn, mx = float(arr.min()), float(arr.max())
        if mx - mn >= max(1.0, 0.01 * hi):
            lo, hi = mn, mx
    if arr.dtype == np.uint8 and lo == 0 and hi == 255:
        a8 = arr
    else:
        scale = 255.0 / max(hi - lo, 1e-9)
        a8 = cv2.convertScaleAbs(arr, alpha=scale, beta=-lo * scale)  # saturates to 0..255

    cmap = COLORMAPS.get(cmap_name)
    if cmap is None:
        rgb = cv2.cvtColor(a8, cv2.COLOR_GRAY2RGB)
    else:
        rgb = cv2.cvtColor(cv2.applyColorMap(a8, cmap), cv2.COLOR_BGR2RGB)

    sat = saturation_level(arr)
    if sat is not None and sat_mode in ("white", "red"):
        mask = arr >= sat
        if mask.any():
            rgb[mask] = SAT_RED if sat_mode == "red" else SAT_WHITE
    return rgb


def fit_to_view(rgb, w_max, h_max):
    h, w = rgb.shape[:2]
    s = min(w_max / w, h_max / h)
    size = (max(1, int(w * s)), max(1, int(h * s)))
    return cv2.resize(rgb, size, interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_NEAREST)


def pixel_readout(zv, arr):
    pos = zv.canvas_to_frame(*zv.mouse) if zv.mouse else None
    if pos is None or arr is None:
        return ""
    fx, fy = pos
    if fy >= arr.shape[0] or fx >= arr.shape[1]:
        return ""
    v = arr[fy, fx]
    return f"x {fx}  y {fy}  value {v if np.ndim(v) == 0 else tuple(int(t) for t in v)}"


class ZoomView:
    """Zoom / pan for a live-view canvas (display only - recording is unaffected).

    Mouse wheel  : zoom in/out around the cursor
    Left drag    : move around (in Measure mode: draw a line, see MeasureTool)
    Right/middle drag : move around (always)
    Double-click : fit whole frame (reset; not in Measure mode)
    Also: fit(), one_to_one(), zoom_by().
    """
    MAX_ZOOM = 64.0
    STEP = 1.25

    def __init__(self, canvas, width, height, on_change=None):
        self.c = canvas
        self.W, self.H = width, height
        self.on_change = on_change
        self.zoom = 1.0              # 1 = whole frame fits the view
        self.cx = self.cy = None     # view centre in frame pixels (None = frame centre)
        self.shape = None            # (h, w) of the last frame
        self.mouse = None            # last cursor position on the canvas
        self._drag = None
        self.tool = None             # MeasureTool; gets the left button while tool.active
        self.item = canvas.create_image(0, 0, anchor="nw")
        canvas.tag_lower(self.item)
        self.hint = canvas.create_text(4, height - 3, anchor="sw", fill="#909090",
                                       font=("TkDefaultFont", 7),
                                       text="wheel: zoom · drag: move · double-click: fit")
        canvas.configure(cursor="fleur")
        canvas.bind("<MouseWheel>", self._on_wheel)                          # Windows / macOS
        canvas.bind("<Button-4>", lambda e: self._wheel_at(e.x, e.y, +1))    # Linux
        canvas.bind("<Button-5>", lambda e: self._wheel_at(e.x, e.y, -1))
        canvas.bind("<ButtonPress-1>", self._on_press)
        canvas.bind("<B1-Motion>", self._on_drag)
        canvas.bind("<ButtonRelease-1>", self._on_release)
        canvas.bind("<Double-Button-1>", self._on_double)
        for b in (2, 3):             # middle / right button always pans
            canvas.bind(f"<ButtonPress-{b}>", self._pan_start)
            canvas.bind(f"<B{b}-Motion>", self._pan_move)
            canvas.bind(f"<ButtonRelease-{b}>", lambda e: setattr(self, "_drag", None))
        canvas.bind("<Motion>", lambda e: setattr(self, "mouse", (e.x, e.y)))
        canvas.bind("<Leave>", lambda e: setattr(self, "mouse", None))
        canvas.bind("<Configure>", self._on_configure, add="+")
        self.on_resize = []          # extra callbacks(w, h), e.g. to move overlay texts

    def _on_configure(self, e):
        w, h = max(80, int(e.width)), max(60, int(e.height))
        if (w, h) == (self.W, self.H):
            return
        self.W, self.H = w, h
        self.c.coords(self.hint, 4, h - 3)
        for cb in self.on_resize:
            cb(w, h)

    # -- geometry ----------------------------------------------------------------
    def _base_scale(self):
        h, w = self.shape
        return min(self.W / w, self.H / h)

    @property
    def scale(self):
        """Screen pixels per camera pixel."""
        return self._base_scale() * self.zoom if self.shape else 1.0

    def _origin(self):
        """Top-left of the view in frame coordinates (may be negative = centred)."""
        h, w = self.shape
        sc = self.scale
        vw, vh = self.W / sc, self.H / sc
        cx = w / 2 if self.cx is None else self.cx
        cy = h / 2 if self.cy is None else self.cy
        x0 = (w - vw) / 2 if vw >= w else min(max(cx - vw / 2, 0.0), w - vw)
        y0 = (h - vh) / 2 if vh >= h else min(max(cy - vh / 2, 0.0), h - vh)
        return x0, y0

    def _set_origin(self, x0, y0):
        sc = self.scale
        self.cx = x0 + self.W / sc / 2
        self.cy = y0 + self.H / sc / 2
        # clamp through _origin so the centre never runs off the frame
        x0c, y0c = self._origin()
        self.cx = x0c + self.W / sc / 2
        self.cy = y0c + self.H / sc / 2

    def canvas_to_frame(self, x, y):
        if not self.shape:
            return None
        x0, y0 = self._origin()
        sc = self.scale
        fx = int(np.floor(x0 + (x + 0.5) / sc))     # screen pixel centre -> frame pixel
        fy = int(np.floor(y0 + (y + 0.5) / sc))
        h, w = self.shape
        if 0 <= fx < w and 0 <= fy < h:
            return fx, fy
        return None

    def canvas_to_frame_f(self, x, y):
        """Canvas point -> frame coordinates as floats (pixel i spans i..i+1),
        clamped to the frame. None before the first frame."""
        if not self.shape:
            return None
        x0, y0 = self._origin()
        sc = self.scale
        h, w = self.shape
        return (min(max(x0 + (x + 0.5) / sc, 0.0), float(w)),
                min(max(y0 + (y + 0.5) / sc, 0.0), float(h)))

    def frame_to_canvas(self, fx, fy):
        x0, y0 = self._origin()
        sc = self.scale
        return (fx - x0) * sc - 0.5, (fy - y0) * sc - 0.5

    # -- actions -----------------------------------------------------------------
    def fit(self):
        self.zoom, self.cx, self.cy = 1.0, None, None
        self._changed()

    def one_to_one(self):
        """One screen pixel per camera pixel, keeping the current centre."""
        if not self.shape:
            return
        self._zoom_to(1.0 / self._base_scale(), self.W / 2, self.H / 2)

    def zoom_by(self, factor):
        self._zoom_to(self.zoom * factor, self.W / 2, self.H / 2)

    def _zoom_to(self, new_zoom, mx, my):
        if not self.shape:
            return
        new_zoom = min(max(new_zoom, 1.0), self.MAX_ZOOM)
        x0, y0 = self._origin()
        sc = self.scale
        px, py = x0 + mx / sc, y0 + my / sc           # frame point under the cursor
        self.zoom = new_zoom
        sc2 = self.scale
        if new_zoom == 1.0:
            self.cx = self.cy = None
        else:
            self._set_origin(px - mx / sc2, py - my / sc2)   # keep it under the cursor
        self._changed()

    def _on_wheel(self, e):
        self._wheel_at(e.x, e.y, 1 if e.delta > 0 else -1)

    def _wheel_at(self, x, y, direction):
        self._zoom_to(self.zoom * (self.STEP if direction > 0 else 1 / self.STEP), x, y)

    def _measuring(self):
        return self.tool is not None and self.tool.active

    def _on_press(self, e):
        if self._measuring():
            self.c.focus_set()
            self.tool.press(e)
            return
        self._pan_start(e)

    def _on_drag(self, e):
        if self._measuring():
            self.mouse = (e.x, e.y)
            self.tool.drag(e)
            return
        self._pan_move(e)

    def _on_release(self, e):
        self._drag = None
        if self._measuring():
            self.tool.release(e)

    def _on_double(self, _e):
        if not self._measuring():
            self.fit()

    def _pan_start(self, e):
        self.c.focus_set()
        if self.shape:
            self._drag = (e.x, e.y) + self._origin()

    def _pan_move(self, e):
        self.mouse = (e.x, e.y)
        if self._drag is None or self.zoom <= 1.0:
            return
        x, y, x0, y0 = self._drag
        sc = self.scale
        self._set_origin(x0 - (e.x - x) / sc, y0 - (e.y - y) / sc)
        self._changed()

    def _changed(self):
        if self.on_change is not None:
            self.on_change()

    # -- drawing -------------------------------------------------------------------
    def compose(self, arr, render):
        """Crop the visible part of the raw frame, render it (render(crop) -> RGB)
        and scale it into a W x H image. Returns the RGB image."""
        if self.shape != arr.shape[:2]:
            if self.shape is not None:       # resolution changed (binning / ROI)
                self.zoom, self.cx, self.cy = 1.0, None, None
            self.shape = arr.shape[:2]
        h, w = self.shape
        sc = self.scale
        x0, y0 = self._origin()
        if sc >= 1.0:
            # zoomed in: exact nearest-pixel sampling, so the image and the pixel
            # readout (canvas_to_frame) always agree
            cols = np.floor(x0 + (np.arange(self.W) + 0.5) / sc).astype(np.int64)
            rows = np.floor(y0 + (np.arange(self.H) + 0.5) / sc).astype(np.int64)
            # rows/cols are monotonic, so the visible part is one contiguous block
            ca, cb = np.searchsorted(cols, 0), np.searchsorted(cols, w)
            ra, rb = np.searchsorted(rows, 0), np.searchsorted(rows, h)
            out = np.zeros((self.H, self.W, 3), np.uint8)
            if cb > ca and rb > ra:
                c0, c1 = cols[ca], cols[cb - 1] + 1
                r0, r1 = rows[ra], rows[rb - 1] + 1
                rgb = render(arr[r0:r1, c0:c1])
                out[ra:rb, ca:cb] = rgb.take(rows[ra:rb] - r0, axis=0).take(cols[ca:cb] - c0,
                                                                            axis=1)
            return out
        vw, vh = self.W / sc, self.H / sc
        ix0, iy0 = max(0, int(np.floor(x0))), max(0, int(np.floor(y0)))
        ix1, iy1 = min(w, int(np.ceil(x0 + vw)) + 1), min(h, int(np.ceil(y0 + vh)) + 1)
        rgb = render(arr[iy0:iy1, ix0:ix1])
        cw, ch = max(1, int(round((ix1 - ix0) * sc))), max(1, int(round((iy1 - iy0) * sc)))
        interp = cv2.INTER_NEAREST if sc >= 1 else cv2.INTER_AREA   # sharp pixels when zoomed
        rgb = cv2.resize(rgb, (cw, ch), interpolation=interp)
        out = np.zeros((self.H, self.W, 3), np.uint8)
        ox, oy = int(round((ix0 - x0) * sc)), int(round((iy0 - y0) * sc))
        sx0, sy0 = max(0, -ox), max(0, -oy)
        dx0, dy0 = max(0, ox), max(0, oy)
        wd = min(cw - sx0, self.W - dx0)
        hd = min(ch - sy0, self.H - dy0)
        if wd > 0 and hd > 0:
            out[dy0:dy0 + hd, dx0:dx0 + wd] = rgb[sy0:sy0 + hd, sx0:sx0 + wd]
        return out

    def show(self, rgb):
        img = Image.fromarray(rgb)
        ph = getattr(self, "_photo", None)
        if ph is not None and (ph.width(), ph.height()) == img.size:
            ph.paste(img)                       # reuse: ~2-3x faster than a new PhotoImage
        else:
            self._photo = ImageTk.PhotoImage(img)
            self.c.itemconfigure(self.item, image=self._photo)

    def clear(self):
        self.c.itemconfigure(self.item, image="")
        self._photo = None

    def describe(self):
        return "fit" if self.zoom <= 1.0 else f"{self.zoom:.1f}x  ({self.scale:.2g}:1)"


# ---------------------------------------------------------------------------
# Distance measurement: per-camera pixel-size calibration, line tool, scale bar
# ---------------------------------------------------------------------------
CALIB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibrations.json")
CALIB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibrations")  # saved files
CALIB_FILE_TYPE = "dual_flir_recorder calibration"
LENGTH_UNITS = {"nm": 1e-3, "µm": 1.0, "mm": 1e3}     # unit -> µm


def fmt_length(um, unit):
    return f"{um / LENGTH_UNITS.get(unit, 1.0):.4g} {unit}"


def binning_factor(cam):
    """(x, y) size of one image pixel in sensor pixels (binning x decimation)."""
    fx = (cam.get_int("BinningHorizontal", 1) or 1) * (cam.get_int("DecimationHorizontal", 1) or 1)
    fy = (cam.get_int("BinningVertical", 1) or 1) * (cam.get_int("DecimationVertical", 1) or 1)
    return int(fx), int(fy)


class Calibrations:
    """Pixel size per camera serial, kept in calibrations.json next to the program.

    Stored as the size of one *sensor* pixel (binning 1x1) in µm, so changing the
    binning later keeps lengths correct. One entry per camera = one microscope /
    objective; re-calibrate after changing the objective or the optics.
    """

    def __init__(self, path=CALIB_FILE):
        self.path = path
        self.data = {}
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except FileNotFoundError:
            pass
        except Exception as e:
            log(f"could not read {path}: {e}")

    def get(self, serial):
        return self.data.get(str(serial))

    def set(self, serial, um_per_sensor_px, unit, note, method, binning, model=""):
        self.data[str(serial)] = dict(
            um_per_sensor_px=float(um_per_sensor_px), unit=unit, note=note, method=method,
            binning_when_calibrated=list(binning), model=model,
            date=datetime.datetime.now().isoformat(timespec="seconds"))
        self.save()

    def put(self, serial, entry):
        self.data[str(serial)] = dict(entry)
        self.save()

    def set_note(self, serial, note):
        e = self.get(serial)
        if e is not None and e.get("note") != note:
            e["note"] = note
            self.save()

    def clear(self, serial):
        if self.data.pop(str(serial), None) is not None:
            self.save()

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)


class MeasureTool:
    """Line measurement and scale bar drawn over a ZoomView's canvas.

    While `active` (the "Measure" tick box) the left mouse button draws a line;
    dragging near an end moves that end, Shift keeps the line horizontal or
    vertical, a click without dragging removes the line. The line is kept in
    frame coordinates, so it stays on the sample while zooming / panning.
    get_scale() -> (x_um, y_um, unit) per image pixel, or None if not calibrated.
    """
    GRAB = 9          # screen px: how close to an end counts as grabbing it
    COLOR = "#ffd400"

    def __init__(self, zv, get_scale):
        self.zv, self.c = zv, zv.c
        self.get_scale = get_scale
        self.active = False
        self.show_bar = False
        self.p0 = self.p1 = None          # line ends, frame coordinates (float)
        self._moving = None               # 0 / 1 = end being dragged
        self._new = False
        c = self.c
        self._shadow = c.create_line(0, 0, 0, 0, fill="black", width=4, state="hidden")
        self._line = c.create_line(0, 0, 0, 0, fill=self.COLOR, width=2, state="hidden")
        self._ends = [c.create_oval(0, 0, 0, 0, outline="black", fill=self.COLOR,
                                    state="hidden") for _ in range(2)]
        self._lbl_bg = c.create_rectangle(0, 0, 0, 0, fill="black", outline="",
                                          state="hidden")
        self._lbl = c.create_text(0, 0, fill=self.COLOR, font=("TkDefaultFont", 10, "bold"),
                                  state="hidden")
        self._bar_bg = c.create_rectangle(0, 0, 0, 0, fill="black", outline="",
                                          state="hidden")
        self._bar = c.create_rectangle(0, 0, 0, 0, fill="white", outline="black",
                                       state="hidden")
        self._bar_txt = c.create_text(0, 0, fill="white", anchor="s",
                                      font=("TkDefaultFont", 10, "bold"), state="hidden")
        zv.tool = self

    # -- state -----------------------------------------------------------------
    def set_active(self, on):
        self.active = bool(on)
        self.c.configure(cursor="crosshair" if self.active else "fleur")
        self.zv.c.itemconfigure(self.zv.hint, text=(
            "drag: measure · Shift: straight · right-drag: move · click: clear"
            if self.active else "wheel: zoom · drag: move · double-click: fit"))

    def clear(self):
        self.p0 = self.p1 = None
        self.update()

    @property
    def has_line(self):
        return self.p0 is not None and self.p1 is not None

    def delta_px(self):
        """(dx, dy) of the line in image pixels, or None."""
        if not self.has_line:
            return None
        return self.p1[0] - self.p0[0], self.p1[1] - self.p0[1]

    def readout(self):
        """Text with length (calibrated if possible), pixel length and angle."""
        d = self.delta_px()
        if d is None:
            return ""
        dx, dy = d
        px = float(np.hypot(dx, dy))
        ang = float(np.degrees(np.arctan2(-dy, dx))) + 0.0   # no "-0.0"
        sc = self.get_scale()
        if sc is None:
            return f"{px:.1f} px  {ang:.1f}°"
        sx, sy, unit = sc
        return f"{fmt_length(float(np.hypot(dx * sx, dy * sy)), unit)}  ({px:.1f} px, {ang:.1f}°)"

    # -- mouse (called by ZoomView while active) --------------------------------
    def _pt(self, e, other=None):
        p = self.zv.canvas_to_frame_f(e.x, e.y)
        if p is not None and other is not None and (e.state & 0x0001):     # Shift
            if abs(p[0] - other[0]) >= abs(p[1] - other[1]):
                p = (p[0], other[1])
            else:
                p = (other[0], p[1])
        return p

    def press(self, e):
        if not self.zv.shape:
            return
        self._new = False
        if self.has_line:
            for i, p in enumerate((self.p0, self.p1)):
                x, y = self.zv.frame_to_canvas(*p)
                if np.hypot(x - e.x, y - e.y) <= self.GRAB:
                    self._moving = i
                    return
        p = self._pt(e)
        self.p0 = self.p1 = p
        self._moving, self._new = 1, True
        self.update()

    def drag(self, e):
        if self._moving is None:
            return
        other = self.p0 if self._moving == 1 else self.p1
        p = self._pt(e, other)
        if p is None:
            return
        if self._moving == 1:
            self.p1 = p
        else:
            self.p0 = p
        self.update()

    def release(self, e):
        if self._moving is not None and self._new and self.has_line:
            x0, y0 = self.zv.frame_to_canvas(*self.p0)
            x1, y1 = self.zv.frame_to_canvas(*self.p1)
            if np.hypot(x1 - x0, y1 - y0) < 3:      # plain click: remove the line
                self.p0 = self.p1 = None
        self._moving = None
        self._new = False
        self.update()

    # -- drawing ------------------------------------------------------------------
    def _hide(self, *items):
        for it in items:
            self.c.itemconfigure(it, state="hidden")

    def update(self):
        """Redraw line and scale bar for the current zoom/pan (call every refresh)."""
        c = self.c
        line_items = (self._shadow, self._line, *self._ends, self._lbl_bg, self._lbl)
        if not self.zv.shape or not self.has_line:
            self._hide(*line_items)
        else:
            x0, y0 = self.zv.frame_to_canvas(*self.p0)
            x1, y1 = self.zv.frame_to_canvas(*self.p1)
            c.coords(self._shadow, x0, y0, x1, y1)
            c.coords(self._line, x0, y0, x1, y1)
            for it, (x, y) in zip(self._ends, ((x0, y0), (x1, y1))):
                c.coords(it, x - 3, y - 3, x + 3, y + 3)
            # label beside the middle of the line, on the upper side
            mx, my = (x0 + x1) / 2, (y0 + y1) / 2
            L = max(np.hypot(x1 - x0, y1 - y0), 1e-6)
            nx, ny = (y1 - y0) / L, -(x1 - x0) / L
            if ny > 0:
                nx, ny = -nx, -ny
            c.coords(self._lbl, mx + nx * 16, my + ny * 16)
            c.itemconfigure(self._lbl, text=self.readout())
            for it in line_items:
                c.itemconfigure(it, state="normal")
            bb = c.bbox(self._lbl)
            if bb:
                c.coords(self._lbl_bg, bb[0] - 3, bb[1] - 1, bb[2] + 3, bb[3] + 1)
            for it in line_items:
                c.tag_raise(it)
            c.tag_raise(self._lbl_bg)
            c.tag_raise(self._lbl)
        self._update_bar()

    def _update_bar(self):
        c = self.c
        items = (self._bar_bg, self._bar, self._bar_txt)
        sc = self.get_scale() if (self.show_bar and self.zv.shape) else None
        if sc is None:
            self._hide(*items)
            return
        sx, _sy, unit = sc
        f = LENGTH_UNITS.get(unit, 1.0)
        screen_per_um = self.zv.scale / sx
        target = (self.zv.W / 5) / screen_per_um / f       # ~1/5 of the view, in unit
        mag = 10 ** np.floor(np.log10(target))
        nice = max(m * mag for m in (1, 2, 5) if m * mag <= target)
        bar_px = nice * f * screen_per_um
        x1, y = self.zv.W - 14, self.zv.H - 14
        x0 = x1 - bar_px
        c.coords(self._bar, x0, y - 5, x1, y)
        c.coords(self._bar_txt, (x0 + x1) / 2, y - 8)
        c.itemconfigure(self._bar_txt, text=f"{nice:g} {unit}")
        for it in items:
            c.itemconfigure(it, state="normal")
        bb = c.bbox(self._bar_txt)
        top = bb[1] if bb else y - 24
        c.coords(self._bar_bg, min(x0, bb[0] if bb else x0) - 6, top - 3, x1 + 6, y + 5)
        for it in items:
            c.tag_raise(it)


class CalibrationDialog(tk.Toplevel):
    """Set the pixel size of one camera: from a line drawn over a calibration
    slide, or typed in directly (like ImageJ's Analyze > Set Scale)."""

    def __init__(self, panel, tool):
        super().__init__(panel)
        self.panel, self.tool = panel, tool
        cam = panel.slot.cam
        self.serial, self.model = cam.serial, cam.model
        self.cal = panel.app.calibrations
        self.title(f"Pixel size - Camera {panel.slot.index + 1}: {cam.model} ({cam.serial})")
        self.resizable(False, False)
        self.transient(panel.winfo_toplevel())
        e = self.cal.get(self.serial) or {}
        unit = e.get("unit", "µm")
        pad = dict(padx=6, pady=3)

        self.cur_var = tk.StringVar()
        ttk.Label(self, textvariable=self.cur_var, foreground="#0050a0", wraplength=470,
                  justify="left").grid(row=0, column=0, sticky="w", padx=10, pady=(10, 4))

        a = ttk.LabelFrame(self, text="1) From a line on a calibration slide")
        a.grid(row=1, column=0, sticky="ew", padx=10, pady=4)
        ttk.Label(a, wraplength=450, justify="left",
                  text="Tick 'Measure' in the live view and draw a line along a known distance "
                       "of the slide (zoom in for precision; drag the line ends to adjust, "
                       "hold Shift for a horizontal/vertical line). Then enter the real "
                       "distance:").grid(row=0, column=0, columnspan=4, sticky="w", **pad)
        ttk.Label(a, text="Line length:").grid(row=1, column=0, sticky="w", **pad)
        self.line_var = tk.StringVar()
        ttk.Label(a, textvariable=self.line_var).grid(row=1, column=1, columnspan=3,
                                                      sticky="w", **pad)
        ttk.Label(a, text="Known distance:").grid(row=2, column=0, sticky="w", **pad)
        self.known_var = tk.StringVar(value="100")
        ttk.Entry(a, textvariable=self.known_var, width=10).grid(row=2, column=1, sticky="w",
                                                                 **pad)
        self.known_unit = tk.StringVar(value=unit)
        ttk.Combobox(a, textvariable=self.known_unit, values=list(LENGTH_UNITS),
                     state="readonly", width=5).grid(row=2, column=2, sticky="w", **pad)
        self.line_btn = ttk.Button(a, text="Calibrate from line", command=self.from_line)
        self.line_btn.grid(row=2, column=3, sticky="e", **pad)

        b = ttk.LabelFrame(self, text="2) Or type the pixel size (as in ImageJ 'Set Scale')")
        b.grid(row=2, column=0, sticky="ew", padx=10, pady=4)
        ttk.Label(b, text="1 pixel =").grid(row=0, column=0, sticky="w", **pad)
        self.px_var = tk.StringVar()
        ttk.Entry(b, textvariable=self.px_var, width=10).grid(row=0, column=1, sticky="w", **pad)
        self.px_unit = tk.StringVar(value=unit)
        ttk.Combobox(b, textvariable=self.px_unit, values=list(LENGTH_UNITS),
                     state="readonly", width=5).grid(row=0, column=2, sticky="w", **pad)
        ttk.Button(b, text="Set pixel size", command=self.from_pixel_size).grid(
            row=0, column=3, sticky="e", **pad)
        self.bin_var = tk.StringVar()
        ttk.Label(b, textvariable=self.bin_var, foreground="#606060", wraplength=450,
                  justify="left").grid(row=1, column=0, columnspan=4, sticky="w", **pad)

        n = ttk.Frame(self)
        n.grid(row=3, column=0, sticky="ew", padx=10, pady=4)
        ttk.Label(n, text="Note (objective, setup):").pack(side="left")
        self.note_var = tk.StringVar(value=e.get("note", ""))
        ttk.Entry(n, textvariable=self.note_var, width=30).pack(side="left", padx=6)

        btns = ttk.Frame(self)
        btns.grid(row=4, column=0, sticky="ew", padx=10, pady=(6, 10))
        ttk.Button(btns, text="Save to file...", command=self.save_file).pack(side="left")
        ttk.Button(btns, text="Load from file...", command=self.load_file).pack(side="left",
                                                                               padx=6)
        ttk.Button(btns, text="Remove calibration", command=self.remove).pack(side="left")
        ttk.Button(btns, text="Close", command=self.close).pack(side="right")
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<F1>", self._help)
        self._fill_pixel_size()
        self._poll()

    def _help(self, _e=None):
        show = getattr(self.panel.app, "show_help", None)
        if show:
            show("Measuring distances")
        return "break"

    def _binning(self):
        return self.panel.binning() or (1, 1)

    def _fill_pixel_size(self):
        sc = self.panel.pixel_scale()
        if sc is not None:
            sx, _sy, unit = sc
            self.px_var.set(f"{sx / LENGTH_UNITS[unit]:.6g}")
            self.px_unit.set(unit)

    def _poll(self):
        if not self.winfo_exists():
            return
        if self.panel.slot.cam is None or self.panel.slot.cam.serial != self.serial:
            self.close()            # camera disconnected / swapped
            return
        e = self.cal.get(self.serial)
        bx, by = self._binning()
        sc = self.panel.pixel_scale()
        if e and sc:
            sx, sy, unit = sc
            txt = f"Current: 1 pixel = {fmt_length(sx, unit)}"
            if abs(sx - sy) > 1e-12:
                txt += f" x {fmt_length(sy, unit)}"
            txt += f"  (binning {bx}x{by})"
            if e.get("note"):
                txt += f"  ·  {e['note']}"
            txt += f"\nSet {e.get('date', '?').replace('T', ' ')} - {e.get('method', '')}"
            if e.get("loaded_from"):
                txt += f"\nLoaded from {os.path.basename(e['loaded_from'])}"
        else:
            txt = "Not calibrated - lengths are shown in pixels."
        self.cur_var.set(txt)
        d = self.tool.delta_px()
        if d is None:
            self.line_var.set("no line drawn yet")
            self.line_btn.configure(state="disabled")
        else:
            self.line_var.set(f"{np.hypot(*d):.2f} px   (Δx {d[0]:.1f}, Δy {d[1]:.1f})")
            self.line_btn.configure(state="normal")
        self.bin_var.set(f"Pixel size of the current image (binning {bx}x{by}); "
                         "it is adjusted automatically if the binning changes later.")
        self._after = self.after(250, self._poll)

    def _number(self, var, what):
        try:
            v = float(var.get().replace(",", "."))
            if v > 0:
                return v
        except ValueError:
            pass
        messagebox.showerror("Calibration", f"Enter a positive number for the {what}.",
                             parent=self)
        return None

    def _store(self, um_per_sensor_px, unit, method):
        bx, by = self._binning()
        self.cal.set(self.serial, um_per_sensor_px, unit, self.note_var.get().strip(), method,
                     (bx, by), self.model)
        log(f"[{self.panel.slot.tag}] calibration: 1 pixel = "
            f"{fmt_length(um_per_sensor_px * bx, unit)} (binning {bx}x{by}; {method})")
        self._fill_pixel_size()

    def from_line(self):
        d = self.tool.delta_px()
        known = self._number(self.known_var, "known distance")
        if d is None or known is None:
            return
        bx, by = self._binning()
        sensor_px = float(np.hypot(d[0] * bx, d[1] * by))     # length in sensor pixels
        if sensor_px < 2:
            messagebox.showerror("Calibration", "The line is too short.", parent=self)
            return
        unit = self.known_unit.get()
        self._store(known * LENGTH_UNITS[unit] / sensor_px, unit,
                    f"line: {known:g} {unit} = {np.hypot(*d):.2f} px")

    def from_pixel_size(self):
        v = self._number(self.px_var, "pixel size")
        if v is None:
            return
        unit = self.px_unit.get()
        bx, _by = self._binning()
        self._store(v * LENGTH_UNITS[unit] / bx, unit, f"typed: 1 px = {v:g} {unit}")

    def save_file(self):
        """Write the current calibration of this camera to its own .json file."""
        self.cal.set_note(self.serial, self.note_var.get().strip())
        e = self.cal.get(self.serial)
        if not e:
            messagebox.showinfo("Calibration", "This camera is not calibrated yet - "
                                "nothing to save.", parent=self)
            return
        os.makedirs(CALIB_DIR, exist_ok=True)
        name = sanitize(f"{self.model.split()[0]}_{self.serial}_"
                        f"{e.get('note') or e.get('date', '')[:10]}")
        path = filedialog.asksaveasfilename(
            parent=self, title="Save calibration", initialdir=CALIB_DIR,
            initialfile=name + ".json", defaultextension=".json",
            filetypes=[("Calibration", "*.json"), ("All files", "*.*")])
        if not path:
            return
        out = dict(type=CALIB_FILE_TYPE, version=1, camera_serial=str(self.serial),
                   camera_model=self.model,
                   saved=datetime.datetime.now().isoformat(timespec="seconds"))
        out.update({k: v for k, v in e.items() if k not in ("model", "loaded_from")})
        out["pixel_size_um_at_binning"] = {
            f"{b}x{b}": e["um_per_sensor_px"] * b for b in (1, 2, 4)}   # for reading by eye
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, ensure_ascii=False)
        log(f"[{self.panel.slot.tag}] calibration saved to {path}")

    def load_file(self):
        """Use a calibration saved with 'Save to file...' for this camera."""
        path = filedialog.askopenfilename(
            parent=self, title="Load calibration",
            initialdir=CALIB_DIR if os.path.isdir(CALIB_DIR) else None,
            filetypes=[("Calibration", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            u = float(d["um_per_sensor_px"])
            if d.get("type") != CALIB_FILE_TYPE or not u > 0:
                raise ValueError("not a calibration file of this program")
        except Exception as ex:
            messagebox.showerror("Calibration", f"Could not load {os.path.basename(path)}:\n{ex}",
                                 parent=self)
            return
        src = str(d.get("camera_serial", ""))
        if src and src != str(self.serial) and not messagebox.askyesno(
                "Other camera",
                f"This calibration was made with camera {d.get('camera_model', '?')} "
                f"({src}), not with this one ({self.model}, {self.serial}).\n\n"
                "It is only correct if this camera has the same sensor pixel size and sits "
                "behind the same optics. Use it anyway?", parent=self):
            return
        entry = dict(um_per_sensor_px=u, unit=d.get("unit", "µm"), note=d.get("note", ""),
                     method=d.get("method", ""),
                     binning_when_calibrated=d.get("binning_when_calibrated", [1, 1]),
                     model=self.model, date=d.get("date", ""), loaded_from=path)
        if entry["unit"] not in LENGTH_UNITS:
            entry["unit"] = "µm"
        self.cal.put(self.serial, entry)
        self.note_var.set(entry["note"])
        self._fill_pixel_size()
        bx, _by = self._binning()
        log(f"[{self.panel.slot.tag}] calibration loaded from {os.path.basename(path)}: "
            f"1 pixel = {fmt_length(u * bx, entry['unit'])} (binning {bx}x{bx})")

    def remove(self):
        if self.cal.get(self.serial) and messagebox.askyesno(
                "Calibration", "Remove the calibration of this camera?", parent=self):
            self.cal.clear(self.serial)
            log(f"[{self.panel.slot.tag}] calibration removed")

    def close(self):
        with contextlib.suppress(Exception):
            self.cal.set_note(self.serial, self.note_var.get().strip())
        self.panel.calib_dialog = None
        with contextlib.suppress(tk.TclError):
            if getattr(self, "_after", None):
                self.after_cancel(self._after)
            self.destroy()


def describe_node(node):
    """(value_text, access_text) for the parameter tree."""
    try:
        readable, writable = PySpin.IsReadable(node), PySpin.IsWritable(node)
    except Exception:
        return "", "NA"
    access = "RW" if readable and writable else "RO" if readable else "WO" if writable else "NA"
    t = node.GetPrincipalInterfaceType()
    if t == PySpin.intfICommand:
        return "[command]", access
    if not readable:
        return "-", access
    try:
        if t == PySpin.intfIEnumeration:
            return PySpin.CEnumerationPtr(node).GetCurrentEntry().GetSymbolic(), access
        if t == PySpin.intfIFloat:
            p = PySpin.CFloatPtr(node)
            unit = p.GetUnit()
            return f"{p.GetValue():.6g}" + (f" {unit}" if unit else ""), access
        if t == PySpin.intfIInteger:
            return str(PySpin.CIntegerPtr(node).GetValue()), access
        if t == PySpin.intfIBoolean:
            return str(PySpin.CBooleanPtr(node).GetValue()), access
        if t == PySpin.intfIString:
            return PySpin.CStringPtr(node).GetValue(), access
        if t == PySpin.intfIRegister:
            return "[register]", access
        return PySpin.CValuePtr(node).ToString(), access
    except Exception as e:
        return f"<{e}>", access


# ---------------------------------------------------------------------------
# FlyCap/SpinView-style parameter browser
# ---------------------------------------------------------------------------
class NodeBrowser(tk.Toplevel):
    NODEMAPS = ["Camera", "TL device", "TL stream"]

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.slot = panel.slot
        cam = self.slot.cam
        self.title(f"All parameters - {self.slot.label}: {cam.model} ({cam.serial})")
        self.geometry("760x700")
        self.item_node = {}
        self.cat_items = {}
        self.open_cats = set()
        self._search_job = None
        self._alive = True

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Label(bar, text="Node map:").pack(side="left")
        self.nm_var = tk.StringVar(value="Camera")
        cb = ttk.Combobox(bar, textvariable=self.nm_var, values=self.NODEMAPS,
                          state="readonly", width=10)
        cb.pack(side="left", padx=(2, 10))
        cb.bind("<<ComboboxSelected>>", lambda e: self.populate())
        ttk.Label(bar, text="Visibility:").pack(side="left")
        self.vis_var = tk.StringVar(value="Expert")
        cb2 = ttk.Combobox(bar, textvariable=self.vis_var, values=list(VIS_LEVELS),
                           state="readonly", width=9)
        cb2.pack(side="left", padx=(2, 10))
        cb2.bind("<<ComboboxSelected>>", lambda e: self.populate())
        ttk.Label(bar, text="Search:").pack(side="left")
        self.search_var = tk.StringVar()
        ttk.Entry(bar, textvariable=self.search_var, width=18).pack(side="left", padx=(2, 10))
        self.search_var.trace_add("write", self._on_search)
        ttk.Button(bar, text="Refresh", command=self.populate).pack(side="left")
        self.live_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Live values", variable=self.live_var).pack(side="left", padx=8)

        tf = ttk.Frame(self)
        tf.pack(fill="both", expand=True, padx=6)
        self.tree = ttk.Treeview(tf, columns=("value", "access"), show="tree headings",
                                 selectmode="browse")
        self.tree.heading("#0", text="Feature")
        self.tree.heading("value", text="Value")
        self.tree.heading("access", text="Access")
        self.tree.column("#0", width=330)
        self.tree.column("value", width=300)
        self.tree.column("access", width=60, anchor="center")
        self.tree.tag_configure("ro", foreground="#888888")
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        info = ttk.LabelFrame(self, text="Selected feature")
        info.pack(fill="x", padx=6, pady=6)
        self.info_var = tk.StringVar(value="Select a feature to see its description and edit it.")
        ttk.Label(info, textvariable=self.info_var, wraplength=720,
                  justify="left").pack(anchor="w", padx=5, pady=(4, 2))
        self.edit_frame = ttk.Frame(info)
        self.edit_frame.pack(fill="x", padx=5, pady=(2, 6))

        self.protocol("WM_DELETE_WINDOW", self.close)
        self.populate()
        self.after(1000, self._live_tick)

    # -- tree building --------------------------------------------------
    def _nm(self):
        cam = self.slot.cam
        return {"Camera": cam.nodemap, "TL device": cam.tl_nodemap,
                "TL stream": cam.stream_nodemap}[self.nm_var.get()]

    def _on_search(self, *_):
        if self._search_job is not None:
            self.after_cancel(self._search_job)
        self._search_job = self.after(300, self.populate)

    def populate(self):
        self._search_job = None
        if self.slot.cam is None:
            self.close()
            return
        for iid, name in self.cat_items.items():
            with contextlib.suppress(tk.TclError):
                if self.tree.item(iid, "open"):
                    self.open_cats.add(name)
                else:
                    self.open_cats.discard(name)
        sel = self.tree.selection()
        sel_name = self.item_node.get(sel[0]) if sel else None

        self.tree.delete(*self.tree.get_children())
        self.item_node.clear()
        self.cat_items.clear()
        self._search = self.search_var.get().strip().lower()
        self._vis = VIS_LEVELS[self.vis_var.get()]
        try:
            root = self._nm().GetNode("Root")
        except Exception:
            root = None
        if root is not None:
            self._add_children("", root, 0)

        if sel_name:
            for iid, name in self.item_node.items():
                if name == sel_name:
                    self.tree.selection_set(iid)
                    self.tree.see(iid)
                    break

    def _add_children(self, parent, cat_node, depth):
        if depth > 20:
            return
        try:
            feats = PySpin.CCategoryPtr(cat_node).GetFeatures()
        except Exception:
            return
        for f in feats:
            try:
                if not PySpin.IsAvailable(f) or int(f.GetVisibility()) > self._vis:
                    continue
                name = f.GetName()
                disp = f.GetDisplayName() or name
                if f.GetPrincipalInterfaceType() == PySpin.intfICategory:
                    iid = self.tree.insert(parent, "end", text=disp,
                                           open=bool(self._search) or name in self.open_cats)
                    self.cat_items[iid] = name
                    self._add_children(iid, f, depth + 1)
                    if not self.tree.get_children(iid):
                        self.tree.delete(iid)
                        del self.cat_items[iid]
                else:
                    if self._search and self._search not in name.lower() \
                            and self._search not in disp.lower():
                        continue
                    val, acc = describe_node(f)
                    iid = self.tree.insert(parent, "end", text=disp, values=(val, acc),
                                           tags=("ro",) if acc != "RW" else ())
                    self.item_node[iid] = name
            except Exception:
                continue

    def _live_tick(self):
        if not self._alive:
            return
        if self.slot.cam is None:
            self.close()
            return
        if self.live_var.get():
            nm = self._nm()
            for iid, name in list(self.item_node.items()):
                try:
                    if not self.tree.bbox(iid):     # only rows on screen
                        continue
                    val, acc = describe_node(nm.GetNode(name))
                    self.tree.item(iid, values=(val, acc))
                except Exception:
                    pass
        self.after(1000, self._live_tick)

    # -- editing --------------------------------------------------------
    def _on_select(self, _event=None):
        for w in self.edit_frame.winfo_children():
            w.destroy()
        sel = self.tree.selection()
        if not sel:
            return
        name = self.item_node.get(sel[0])
        if name is None:
            self.info_var.set(self.tree.item(sel[0], "text"))
            return
        node = self._nm().GetNode(name)
        t = node.GetPrincipalInterfaceType()
        type_names = {PySpin.intfIInteger: "Integer", PySpin.intfIFloat: "Float",
                      PySpin.intfIBoolean: "Boolean", PySpin.intfIEnumeration: "Enumeration",
                      PySpin.intfIString: "String", PySpin.intfICommand: "Command",
                      PySpin.intfIRegister: "Register"}
        lines = [f"{node.GetDisplayName()}   [{name}]   {type_names.get(t, '?')}"]
        desc = node.GetDescription() or node.GetToolTip()
        if desc:
            lines.append(desc)
        readable = PySpin.IsReadable(node)
        try:
            if t == PySpin.intfIFloat and readable:
                p = PySpin.CFloatPtr(node)
                lines.append(f"Range: {p.GetMin():.6g} ... {p.GetMax():.6g} {p.GetUnit()}")
            elif t == PySpin.intfIInteger and readable:
                p = PySpin.CIntegerPtr(node)
                lines.append(f"Range: {p.GetMin()} ... {p.GetMax()}   step {p.GetInc()}")
        except Exception:
            pass
        if not PySpin.IsWritable(node) and self.slot.cam.streaming:
            lines.append("(Locked while acquiring - setting it will briefly pause the stream.)")
        self.info_var.set("\n".join(lines))

        ef = self.edit_frame
        if t == PySpin.intfICommand:
            ttk.Button(ef, text=f"Execute {name}",
                       command=lambda: self._execute(name)).pack(side="left")
            return
        current = describe_node(node)[0] if readable else ""
        if t == PySpin.intfIEnumeration:
            entries = self.slot.cam.list_enum(name, self._nm())
            var = tk.StringVar(value=current)
            ttk.Combobox(ef, textvariable=var, values=entries, state="readonly",
                         width=30).pack(side="left")
            ttk.Button(ef, text="Set", command=lambda: self._set_value(name, var.get())
                       ).pack(side="left", padx=6)
        elif t == PySpin.intfIBoolean:
            var = tk.BooleanVar(value=(current == "True"))
            ttk.Checkbutton(ef, text=name, variable=var,
                            command=lambda: self._set_value(name, var.get())).pack(side="left")
        elif t in (PySpin.intfIInteger, PySpin.intfIFloat, PySpin.intfIString):
            if t == PySpin.intfIFloat and readable:
                current = repr(PySpin.CFloatPtr(node).GetValue())
            var = tk.StringVar(value=current)
            ent = ttk.Entry(ef, textvariable=var, width=32)
            ent.pack(side="left")
            ent.bind("<Return>", lambda e: self._set_value(name, var.get()))
            ttk.Button(ef, text="Set", command=lambda: self._set_value(name, var.get())
                       ).pack(side="left", padx=6)
        else:
            ttk.Label(ef, text="(not editable here)").pack(side="left")

    def _set_value(self, name, value):
        def do(node):
            t = node.GetPrincipalInterfaceType()
            if t == PySpin.intfIEnumeration:
                p = PySpin.CEnumerationPtr(node)
                e = p.GetEntryByName(str(value))
                if e is None or not PySpin.IsAvailable(e):
                    raise ValueError(f"'{value}' is not a valid entry")
                p.SetIntValue(e.GetValue())
            elif t == PySpin.intfIBoolean:
                PySpin.CBooleanPtr(node).SetValue(bool(value))
            elif t == PySpin.intfIInteger:
                PySpin.CIntegerPtr(node).SetValue(int(float(value)))
            elif t == PySpin.intfIFloat:
                PySpin.CFloatPtr(node).SetValue(float(value))
            elif t == PySpin.intfIString:
                PySpin.CStringPtr(node).SetValue(str(value))
            else:
                PySpin.CValuePtr(node).FromString(str(value))
        self._write(name, do, f"{name} = {value}")

    def _execute(self, name):
        if name in ("AcquisitionStart", "AcquisitionStop"):
            messagebox.showinfo("Managed by the recorder",
                                "Acquisition is started/stopped by this program.", parent=self)
            return
        if not messagebox.askyesno("Execute command", f"Execute '{name}' on the camera?",
                                   parent=self):
            return
        self._write(name, lambda n: PySpin.CCommandPtr(n).Execute(), f"executed {name}")

    def _write(self, name, fn, desc):
        cam = self.slot.cam
        nm = self._nm()
        try:
            node = nm.GetNode(name)
            if PySpin.IsWritable(node):
                fn(node)
            elif cam.streaming:
                if self.slot.recording:
                    raise RuntimeError(f"{name} can only be changed while the camera is not "
                                       "acquiring. Stop the recording first.")
                with cam.paused():
                    node = nm.GetNode(name)
                    if not PySpin.IsWritable(node):
                        raise RuntimeError(f"{name} is not writable, even with acquisition "
                                           "stopped (it may depend on another setting, "
                                           "e.g. an Auto mode or a selector).")
                    fn(node)
            else:
                raise RuntimeError(f"{name} is not writable right now.")
            log(f"[{self.slot.tag}] {desc}")
        except Exception as e:
            messagebox.showerror("Could not set value", str(e), parent=self)
        self.populate()
        self.panel.load_settings()

    def close(self):
        self._alive = False
        self.panel.browser = None
        with contextlib.suppress(tk.TclError):
            self.destroy()


# ---------------------------------------------------------------------------
# GUI panel for one camera
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# FlyCap-style slider row:  Name [Auto] ====o======= [value] unit
# ---------------------------------------------------------------------------
class ParamSlider:
    STEPS = 1000

    def __init__(self, parent, row, name, unit, on_set, on_auto=None, log_scale=False,
                 fmt="{:.4g}"):
        self.on_set = on_set
        self.on_auto = on_auto
        self.log_scale = log_scale
        self.fmt = fmt
        self.lo, self.hi = 0.0, 1.0
        self.value = None
        self.dragging = False
        self._guard = False
        self._shown_pos = None   # slider position we set ourselves (not a user move)
        self._job = None
        self._pending = None
        self._enabled = False
        self._auto = False
        self._parent = parent

        ttk.Label(parent, text=name, width=9).grid(row=row, column=0, sticky="w")
        self.auto_var = tk.BooleanVar(value=False)
        self.auto_cb = ttk.Checkbutton(parent, text="Auto", variable=self.auto_var,
                                       command=self._on_auto)
        if on_auto is not None:
            self.auto_cb.grid(row=row, column=1, sticky="w", padx=(0, 4))
        self.scale = tk.Scale(parent, from_=0, to=self.STEPS, orient="horizontal",
                              showvalue=False, length=250, resolution=1,
                              command=self._on_scale, highlightthickness=0,
                              sliderlength=14, width=12)
        self.scale.grid(row=row, column=2, sticky="ew", padx=2)
        self.scale.bind("<ButtonPress-1>", lambda e: setattr(self, "dragging", True))
        self.scale.bind("<ButtonRelease-1>", self._on_release)
        self.entry_var = tk.StringVar()
        self.entry = ttk.Entry(parent, textvariable=self.entry_var, width=10, justify="right")
        self.entry.grid(row=row, column=3, padx=2)
        self.entry.bind("<Return>", self._on_entry)
        self.entry.bind("<FocusOut>", lambda e: self._show(self.value))
        ttk.Label(parent, text=unit, width=4).grid(row=row, column=4, sticky="w")
        self.note_var = tk.StringVar()
        self.note = ttk.Label(parent, textvariable=self.note_var, foreground="#d06000",
                              font=("TkDefaultFont", 8))
        self.note.grid(row=row + 1, column=2, columnspan=3, sticky="w", padx=2)

    # -- mapping ---------------------------------------------------------
    def _pos_to_val(self, pos):
        f = float(pos) / self.STEPS
        if self.log_scale and self.lo > 0:
            return self.lo * (self.hi / self.lo) ** f
        return self.lo + f * (self.hi - self.lo)

    def _val_to_pos(self, v):
        if v is None or self.hi <= self.lo:
            return 0
        v = min(max(v, self.lo), self.hi)
        if self.log_scale and self.lo > 0:
            import math
            f = math.log(v / self.lo) / math.log(self.hi / self.lo)
        else:
            f = (v - self.lo) / (self.hi - self.lo)
        return int(round(f * self.STEPS))

    # -- public ------------------------------------------------------------
    @property
    def busy(self):
        """True while the user is interacting - don't overwrite from the camera."""
        return self.dragging or self._job is not None or \
            self._parent.focus_get() is self.entry

    def set_range(self, lo, hi):
        if lo is None or hi is None:
            return
        if self.log_scale:
            lo = max(lo, 1e-3)
        if hi <= lo:
            hi = lo * 1.0001 + 1e-9
        self.lo, self.hi = float(lo), float(hi)
        self._show(self.value)

    def set_value(self, v):
        self.value = v
        self._show(v)

    def set_auto(self, auto):
        self._auto = bool(auto)
        self.auto_var.set(self._auto)
        self._update_state()

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        self._update_state()

    # -- internals -----------------------------------------------------------
    def _update_state(self):
        on = self._enabled and not self._auto
        if DARK["on"]:
            trough = "#3d5a80" if on else "#353535"
        else:
            trough = "#c8d8f0" if on else "#e0e0e0"
        self.scale.configure(state="normal" if on else "disabled", troughcolor=trough)
        self.entry.configure(state="normal" if on else "disabled")
        self.auto_cb.configure(state="normal" if self._enabled else "disabled")

    def _show(self, v):
        pos = self._val_to_pos(v)
        self._shown_pos = pos
        self._guard = True
        try:
            self.scale.set(pos)
        finally:
            self._guard = False
        self.entry_var.set("" if v is None else self.fmt.format(v))

    def _on_scale(self, pos):
        # Tk calls this from the idle loop, also after scale.set() done by the
        # program - ignore those, otherwise a rounded slider position would be
        # written back to the camera
        if self._guard or int(float(pos)) == self._shown_pos:
            return
        self._shown_pos = None
        v = self._pos_to_val(pos)
        self.entry_var.set(self.fmt.format(v))
        self._pending = v
        if self._job is None:       # throttle: at most ~20 camera writes / s
            self._job = self.scale.after(50, self._apply)

    def _apply(self):
        self._job = None
        v, self._pending = self._pending, None
        if v is None:
            return
        actual = self.on_set(v)
        if actual is not None:
            self.value = actual
            if not self.dragging:
                self._show(actual)

    def _on_release(self, _e=None):
        self.dragging = False
        if self._job is not None:
            self.scale.after_cancel(self._job)
            self._job = None
            self._apply()
        self._show(self.value)

    def _on_entry(self, _e=None):
        try:
            v = float(self.entry_var.get().replace(",", "."))
        except ValueError:
            self._show(self.value)
            return
        actual = self.on_set(v)
        if actual is not None:
            self.set_value(actual)
        self._parent.focus_set()

    def _on_auto(self):
        if self.on_auto is not None:
            self.on_auto(bool(self.auto_var.get()))


class LiveWindow(tk.Toplevel):
    """Separate, freely resizable live-view window for one camera.
    Own zoom/pan; F11 = full screen, Esc = leave full screen."""

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.slot = panel.slot
        cam = self.slot.cam
        name = f"{cam.model} ({cam.serial})" if cam is not None else ""
        self.title(f"Camera {self.slot.index + 1} ({self.slot.tag}) - {name} - live view")
        self._fullscreen = False

        # initial size: ~70 % of the screen, frame aspect ratio
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        arr = self.slot.latest
        aspect = (arr.shape[1] / arr.shape[0]) if arr is not None else 4 / 3
        h = int(sh * 0.7)
        w = int(min(sw * 0.8, h * aspect))
        h = int(w / aspect)
        self.geometry(f"{w}x{h + 90}")
        self.minsize(320, 260)

        self.canvas = tk.Canvas(self, width=w, height=h, bg="black", highlightthickness=0)
        self.canvas.pack(side="top", fill="both", expand=True)
        self.zv = ZoomView(self.canvas, w, h)
        self.tool = MeasureTool(self.zv, panel.pixel_scale)
        self._rec = self.canvas.create_text(10, 10, anchor="nw", text="", fill="#ff3030",
                                            font=("TkDefaultFont", 14, "bold"))
        self._sat = self.canvas.create_text(w - 10, 10, anchor="ne", text="", fill="#ff3030",
                                            font=("TkDefaultFont", 12, "bold"))
        self.zv.on_resize.append(lambda cw, ch: self.canvas.coords(self._sat, cw - 10, 10))

        bar = ttk.Frame(self)
        bar.pack(side="bottom", fill="x", padx=4, pady=3)
        ttk.Button(bar, text="Fit", width=4, command=self.zv.fit).pack(side="left")
        ttk.Button(bar, text="1:1", width=4, command=self.zv.one_to_one).pack(side="left", padx=2)
        ttk.Button(bar, text="+", width=2, command=lambda: self.zv.zoom_by(2)).pack(side="left")
        ttk.Button(bar, text="−", width=2, command=lambda: self.zv.zoom_by(0.5)).pack(side="left",
                                                                                       padx=2)
        self.zoom_var = tk.StringVar(value="fit")
        ttk.Label(bar, textvariable=self.zoom_var, width=14).pack(side="left", padx=4)
        self.pix_var = tk.StringVar()
        ttk.Label(bar, textvariable=self.pix_var, foreground="#0050a0", width=34).pack(side="left")
        self.stats_var = tk.StringVar()
        ttk.Label(bar, textvariable=self.stats_var).pack(side="left", padx=6)
        self.fs_btn = ttk.Button(bar, text="Full screen (F11)", command=self.toggle_fullscreen)
        self.fs_btn.pack(side="right")
        mbar = ttk.Frame(self)
        mbar.pack(side="bottom", fill="x", padx=4, pady=(3, 0))
        self.measure_var, self.bar_var, self.calib_var = panel.add_measure_controls(
            mbar, self.tool)

        self.bind("<F11>", lambda e: self.toggle_fullscreen())
        self.bind("<Escape>", lambda e: self.toggle_fullscreen(False))
        self.protocol("WM_DELETE_WINDOW", self.close)

    def toggle_fullscreen(self, on=None):
        self._fullscreen = (not self._fullscreen) if on is None else bool(on)
        self.attributes("-fullscreen", self._fullscreen)
        self.fs_btn.configure(text="Exit full screen (Esc)" if self._fullscreen
                              else "Full screen (F11)")

    def refresh(self, arr):
        slot = self.slot
        self.canvas.itemconfigure(self._rec, text="● REC" if slot.recording else "")
        if arr is None:
            self.stats_var.set("waiting for frames...")
            return
        app = self.panel.app
        cm, ac, sm = app.cmap_var.get(), app.auto_var.get(), app.sat_var.get()
        self.zv.show(self.zv.compose(arr, lambda a: render_frame(a, cm, ac, sm)))
        self.tool.update()
        self.calib_var.set(self.panel.calib_text())
        self.zoom_var.set(self.zv.describe())
        self.pix_var.set(pixel_readout(self.zv, arr))
        mx = int(arr.max())
        lvl = saturation_level(arr)
        n_sat = int(np.count_nonzero(arr >= lvl)) if lvl is not None and mx >= lvl else 0
        self.canvas.itemconfigure(self._sat, text=f"SATURATED {100.0 * n_sat / arr.size:.2g}%"
                                  if n_sat else "")
        self.stats_var.set(f"{slot.fps:5.1f} fps | {arr.shape[1]}x{arr.shape[0]} | max {mx}")

    def close(self):
        self.panel.popout = None
        d = self.panel.calib_dialog
        if d is not None and d.tool is self.tool:
            d.close()
        with contextlib.suppress(tk.TclError):
            self.destroy()


class SlotPanel(ttk.LabelFrame):
    def __init__(self, master, app, slot):
        super().__init__(master, text=f"Camera {slot.index + 1}", style="Bold.TLabelframe")
        self.app = app
        self.slot = slot
        self.browser = None
        self._photo = None

        top = ttk.Frame(self)
        top.grid(row=0, column=0, sticky="ew", padx=5, pady=(5, 2))
        self.cam_var = tk.StringVar()
        self.cam_combo = ttk.Combobox(top, textvariable=self.cam_var, state="readonly", width=34)
        self.cam_combo.grid(row=0, column=0)
        self.connect_btn = ttk.Button(top, text="Connect", command=self.toggle_connect)
        self.connect_btn.grid(row=0, column=1, padx=5)
        self.status_var = tk.StringVar(value="Disconnected")
        self.status_lbl = ttk.Label(top, textvariable=self.status_var, foreground="red")
        self.status_lbl.grid(row=0, column=2, padx=5)

        row = ttk.Frame(self)
        row.grid(row=1, column=0, sticky="ew", padx=5, pady=2)
        ttk.Label(row, text="File label:").grid(row=0, column=0)
        self.label_var = tk.StringVar(value=slot.label)
        ttk.Entry(row, textvariable=self.label_var, width=12).grid(row=0, column=1, padx=(2, 12))
        self.label_var.trace_add("write", self._on_label)
        self.include_var = tk.BooleanVar(value=True)
        self.include_cb = ttk.Checkbutton(row, text="● Record this camera",
                                          variable=self.include_var, style="Record.TCheckbutton",
                                          command=self._on_include)
        self.include_cb.grid(row=0, column=2)
        # same variables as the checkboxes in the Bleaching experiment tab
        self.ts_var = tk.BooleanVar(value=slot.timestamps)
        ttk.Checkbutton(row, text="Save timestamps", variable=self.ts_var, style="Side.TCheckbutton",
                        command=self._on_sidefiles).grid(row=0, column=3, padx=(12, 0))
        self.json_var = tk.BooleanVar(value=slot.save_json)
        ttk.Checkbutton(row, text="Save .json", variable=self.json_var, style="Side.TCheckbutton",
                        command=self._on_sidefiles).grid(row=0, column=4, padx=(12, 0))

        self.canvas = tk.Canvas(self, width=VIEW_W, height=VIEW_H, bg="black",
                                highlightthickness=0)
        self.canvas.grid(row=2, column=0, padx=5, pady=4, sticky="nsew")
        self.rowconfigure(2, weight=1)          # live view grows with the window
        self.columnconfigure(0, weight=1)
        self.zv = ZoomView(self.canvas, VIEW_W, VIEW_H)
        self.tool = MeasureTool(self.zv, self.pixel_scale)
        self.calib_dialog = None
        self._bin_cache = None
        slot.scale_info = self.scale_info
        self.zv.on_resize.append(lambda w, h: self.canvas.coords(self._sat_item, w - 8, 8))
        self._rec_item = self.canvas.create_text(8, 8, anchor="nw", text="", fill="#ff3030",
                                                 font=("TkDefaultFont", 12, "bold"))
        self._sat_item = self.canvas.create_text(VIEW_W - 8, 8, anchor="ne", text="",
                                                 fill="#ff3030",
                                                 font=("TkDefaultFont", 10, "bold"))

        zc = ttk.Frame(self)
        zc.grid(row=3, column=0, sticky="ew", padx=5)
        zb = ttk.Frame(zc)
        zb.pack(side="top", fill="x")
        ttk.Button(zb, text="Fit", width=4, command=self.zv.fit).pack(side="left")
        ttk.Button(zb, text="1:1", width=4, command=self.zv.one_to_one).pack(side="left", padx=2)
        ttk.Button(zb, text="+", width=2, command=lambda: self.zv.zoom_by(2)).pack(side="left")
        ttk.Button(zb, text="−", width=2, command=lambda: self.zv.zoom_by(0.5)).pack(side="left",
                                                                                      padx=2)
        self.zoom_var = tk.StringVar(value="fit")
        ttk.Label(zb, textvariable=self.zoom_var, width=14).pack(side="left", padx=4)
        self.pix_var = tk.StringVar(value="")
        ttk.Label(zb, textvariable=self.pix_var, foreground="#0050a0").pack(side="left")
        self.popout = None
        self.popout_btn = ttk.Button(zb, text="⧉ Pop out", command=self.open_popout)
        self.popout_btn.pack(side="right")

        mb = ttk.Frame(zc)
        mb.pack(side="top", fill="x", pady=(2, 0))
        self.measure_var, self.bar_var, self.calib_var = self.add_measure_controls(mb, self.tool)

        self.stats_var = tk.StringVar(value="")
        ttk.Label(zc, textvariable=self.stats_var).pack(side="top", anchor="w", padx=1)

        # --- FlyCap-style sliders -------------------------------------------
        s = ttk.LabelFrame(self, text="Camera settings")
        s.grid(row=4, column=0, sticky="ew", padx=5, pady=(4, 2))
        s.columnconfigure(2, weight=1)
        self.fps_max_probe = None
        self.fps_sl = ParamSlider(s, 0, "Frame rate", "fps", self._set_fps,
                                  on_auto=lambda on: self._set_auto("fps", on), fmt="{:.3f}")
        self.exp_sl = ParamSlider(s, 2, "Exposure", "µs", self._set_exposure,
                                  on_auto=lambda on: self._set_auto("exposure", on),
                                  log_scale=True, fmt="{:.1f}")
        self.gain_sl = ParamSlider(s, 4, "Gain", "dB", self._set_gain,
                                   on_auto=lambda on: self._set_auto("gain", on), fmt="{:.2f}")
        self.sliders = (self.fps_sl, self.exp_sl, self.gain_sl)
        self.cap_var = tk.BooleanVar(value=True)
        self.cap_cb = ttk.Checkbutton(s, text="Cap exposure to 1/FPS (exposure slider stops "
                                             "at the frame period)", variable=self.cap_var,
                                      command=self.sync_controls)
        self.cap_cb.grid(row=6, column=0, columnspan=5, sticky="w", pady=(2, 2))

        o = ttk.Frame(self)
        o.grid(row=5, column=0, sticky="ew", padx=5, pady=(2, 6))
        self._settings_frames = (s, o)
        self.pixfmt_var = tk.StringVar()
        ttk.Label(o, text="Pixel format").grid(row=0, column=0, sticky="w")
        self.pixfmt_combo = ttk.Combobox(o, textvariable=self.pixfmt_var, state="readonly",
                                         width=14)
        self.pixfmt_combo.grid(row=0, column=1, sticky="w", padx=(4, 10))
        self.pixfmt_combo.bind("<<ComboboxSelected>>", self._on_pixfmt)
        self.params_btn = ttk.Button(o, text="All parameters...", command=self.open_browser)
        self.params_btn.grid(row=0, column=2, sticky="e")
        ttk.Label(o, text="Record as").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.recfmt_var = tk.StringVar(value=slot.fmt)
        self.recfmt_combo = ttk.Combobox(o, textvariable=self.recfmt_var, values=RECORD_FORMATS,
                                         state="readonly", width=32)
        self.recfmt_combo.grid(row=1, column=1, columnspan=2, sticky="w", padx=(4, 0),
                               pady=(4, 0))
        self.recfmt_combo.bind("<<ComboboxSelected>>", self._on_recfmt)

        self._controls = [self.params_btn, self.cap_cb] + self._calib_btns
        self._set_enabled(False)

    # -- distance measurement --------------------------------------------------
    def add_measure_controls(self, parent, tool):
        """Measure / Scale bar / Calibrate... controls for one live view
        (the panel's own or its pop-out window). Returns their variables."""
        mv = tk.BooleanVar(value=False)
        ttk.Checkbutton(parent, text="Measure", variable=mv, style="Measure.TCheckbutton",
                        command=lambda: tool.set_active(mv.get())).pack(side="left")
        bv = tk.BooleanVar(value=False)
        ttk.Checkbutton(parent, text="Scale bar", variable=bv,
                        command=lambda: setattr(tool, "show_bar", bv.get())).pack(
            side="left", padx=(8, 0))
        btn = ttk.Button(parent, text="Calibrate...", command=lambda: self.open_calibration(tool))
        btn.pack(side="left", padx=8)
        if self.slot.cam is None:
            btn.configure(state="disabled")
        if not hasattr(self, "_calib_btns"):
            self._calib_btns = []
        self._calib_btns.append(btn)
        cv = tk.StringVar(value=self.calib_text())
        ttk.Label(parent, textvariable=cv, foreground="#606060").pack(side="left")
        return mv, bv, cv

    def binning(self):
        """(x, y) binning x decimation of the camera, re-read at most every 2 s."""
        cam = self.slot.cam
        if cam is None:
            return None
        now = time.monotonic()
        c = self._bin_cache
        if c is None or c[0] is not cam or now - c[1] > 2.0:
            try:
                b = binning_factor(cam)
            except Exception:
                b = (1, 1)
            self._bin_cache = c = (cam, now, b)
        return c[2]

    def pixel_scale(self):
        """(x_um, y_um, unit) per pixel of the current image, or None."""
        cam = self.slot.cam
        e = self.app.calibrations.get(cam.serial) if cam is not None else None
        if not e:
            return None
        bx, by = self.binning()
        u = e["um_per_sensor_px"]
        return u * bx, u * by, e.get("unit", "µm")

    def calib_text(self):
        if self.slot.cam is None:
            return ""
        sc = self.pixel_scale()
        if sc is None:
            return "not calibrated (lengths in px)"
        note = (self.app.calibrations.get(self.slot.cam.serial) or {}).get("note", "")
        return f"1 px = {fmt_length(sc[0], sc[2])}" + (f"  ({note})" if note else "")

    def scale_info(self):
        """Pixel size for the recording's .json (also called from the TCP thread)."""
        cam = self.slot.cam
        e = self.app.calibrations.get(cam.serial) if cam is not None else None
        if not e:
            return None
        bx, by = binning_factor(cam)
        u = e["um_per_sensor_px"]
        return dict(x_um=u * bx, y_um=u * by, binning=[bx, by], um_per_sensor_px=u,
                    display_unit=e.get("unit", "µm"), note=e.get("note", ""),
                    method=e.get("method", ""), calibrated=e.get("date", ""))

    def open_calibration(self, tool=None):
        tool = tool or self.tool
        if self.slot.cam is None:
            return
        d = self.calib_dialog
        if d is not None:
            if d.tool is tool:
                d.deiconify()
                d.lift()
                return
            d.close()
        self.calib_dialog = CalibrationDialog(self, tool)

    # -- helpers -----------------------------------------------------------
    def _set_enabled(self, on):
        for w in self._controls:
            w.configure(state="normal" if on else "disabled")
        for sl in self.sliders:
            sl.set_enabled(on)
        self.pixfmt_combo.configure(state="readonly" if on else "disabled")
        self.cam_combo.configure(state="disabled" if on else "readonly")

    def _on_label(self, *_):
        self.slot.label = sanitize(self.label_var.get())   # empty = no suffix

    def _on_include(self):
        self.slot.include = bool(self.include_var.get())
        self.include_cb.configure(text="● Record this camera" if self.slot.include
                                  else "Record this camera (OFF - not recorded)")

    def _on_sidefiles(self):
        self.slot.timestamps = bool(self.ts_var.get())
        self.slot.save_json = bool(self.json_var.get())
        if self.slot.recording:
            log(f"[{self.slot.tag}] change applies from the next recording")

    def _on_recfmt(self, _e=None):
        self.slot.fmt = self.recfmt_var.get()
        if self.slot.recording:
            log(f"[{self.slot.tag}] format change applies from the next recording")

    def set_choices(self, cams):
        names = [f"{c['model']} ({c['serial']})" for c in cams]
        self.cam_combo["values"] = names
        if not self.slot.connected and names:
            self.cam_combo.current(min(self.slot.index, len(names) - 1))

    # -- connect -------------------------------------------------------------
    def toggle_connect(self):
        if self.slot.connected:
            if self.slot.recording:
                messagebox.showwarning("Recording", "Stop the recording first.")
                return
            if self.browser is not None:
                self.browser.close()
            if self.popout is not None:
                self.popout.close()
            if self.calib_dialog is not None:
                self.calib_dialog.close()
            self.slot.disconnect()
            log(f"[{self.slot.tag}] disconnected")
            self.status_var.set("Disconnected")
            self.status_lbl.configure(foreground=ui_color("red"))
            self.connect_btn.configure(text="Connect")
            self._set_enabled(False)
            self.zv.clear()
            self.tool.clear()
            self.calib_var.set("")
            self.stats_var.set("")
            return

        idx = self.cam_combo.current()
        if idx < 0 or idx >= len(self.app.available):
            messagebox.showwarning("No camera", "No camera selected - click 'Scan for cameras'.")
            return
        info = self.app.available[idx]
        for other in self.app.slots:
            if other is not self.slot and other.connected and other.cam.serial == info["serial"]:
                messagebox.showwarning("In use", "That camera is already connected in the "
                                                 "other panel.")
                return
        try:
            cam = FlirCamera(self.app.system.get_camera(info), info["serial"], info["model"])
            self.slot.connect(cam)
        except Exception as e:
            messagebox.showerror("Connection failed", str(e))
            return
        log(f"[{self.slot.tag}] connected {info['model']} ({info['serial']})")
        self.status_var.set("Connected")
        self.status_lbl.configure(foreground=ui_color("green"))
        self.connect_btn.configure(text="Disconnect")
        self._set_enabled(True)
        self.load_settings()

    def load_settings(self, probe=True):
        """Re-read everything from the camera (after connect, pixel format,
        binning/ROI changes...)."""
        cam = self.slot.cam
        if cam is None:
            return
        self.pixfmt_combo["values"] = cam.list_enum("PixelFormat")
        self.pixfmt_var.set(cam.get_enum("PixelFormat") or "")
        # probing briefly changes the exposure, so never while recording
        if probe and not self.slot.recording:
            try:
                self.fps_max_probe = cam.probe_fps_max()
            except Exception:
                self.fps_max_probe = None
        self.sync_controls()

    def sync_controls(self, force=False):
        """Pull value/range/auto state of the three sliders from the camera."""
        cam = self.slot.cam
        if cam is None:
            return
        fps_auto = cam.get_auto("fps")
        fps_set = cam.get_float("AcquisitionFrameRate")
        fps_now = cam.current_fps() or fps_set
        fps_rng = cam.float_range("AcquisitionFrameRate")

        # -- frame rate
        sl = self.fps_sl
        if force or not sl.busy:
            if fps_rng:
                hi = max(fps_rng[1], self.fps_max_probe or 0)
                sl.set_range(fps_rng[0], hi)
            sl.set_auto(fps_auto)
            sl.set_value(fps_now if fps_auto else fps_set)
            sl.set_enabled(cam.is_writable("AcquisitionFrameRate") or fps_auto or
                           cam.is_writable("AcquisitionFrameRateEnable"))
            if fps_rng and not fps_auto and self.fps_max_probe and \
                    fps_rng[1] < self.fps_max_probe * 0.99:
                sl.note_var.set(f"max {fps_rng[1]:.2f} fps at this exposure "
                                "(going higher shortens the exposure)")
            elif fps_auto:
                sl.note_var.set("Auto: as fast as the exposure allows")
            else:
                sl.note_var.set("")

        # -- exposure
        sl = self.exp_sl
        if force or not sl.busy:
            exp_rng = cam.float_range("ExposureTime")
            exp = cam.get_float("ExposureTime")
            sl.set_auto(cam.get_auto("exposure"))
            sl.set_enabled(cam.is_writable("ExposureTime") or cam.get_auto("exposure"))
            if exp_rng:
                lo, hi = exp_rng
                period = 1e6 / fps_now if fps_now else None
                capped = False
                if period and not fps_auto:
                    if self.cap_var.get() and period < hi:
                        hi = period
                    capped = hi <= period * 1.03
                sl.set_range(lo, hi)
                sl.note_var.set(f"max {hi:,.0f} µs = limited by frame rate ({fps_now:.2f} fps);"
                                " lower the FPS for longer exposure" if capped else "")
            sl.set_value(exp)

        # -- gain
        sl = self.gain_sl
        if force or not sl.busy:
            rng = cam.float_range("Gain")
            if rng:
                sl.set_range(*rng)
            sl.set_auto(cam.get_auto("gain"))
            sl.set_enabled(cam.is_writable("Gain") or cam.get_auto("gain"))
            sl.set_value(cam.get_float("Gain"))

    # -- slider callbacks (return the value the camera actually took) --------
    def _set_fps(self, fps):
        cam = self.slot.cam
        if cam is None:
            return None
        self.fps_sl.set_auto(False)
        rng = cam.float_range("AcquisitionFrameRate")
        exp = cam.get_float("ExposureTime")
        # FlyCap behaviour: frame rate has priority - if the current exposure
        # doesn't allow this FPS, shorten the exposure to the frame period
        if exp is not None and fps > 0 and (exp > 1e6 / fps or (rng and fps > rng[1])):
            if cam.get_auto("exposure"):
                cam.set_auto("exposure", False)
            cam.set_exposure(min(exp, 1e6 / fps * 0.97))
        v = cam.set_fps(fps)
        rng = cam.float_range("AcquisitionFrameRate")
        if rng and fps > rng[1] * 1.001 and exp is not None:
            # readout overhead: shave the exposure a bit more and retry once
            cam.set_exposure(min(cam.get_float("ExposureTime") or exp, 1e6 / fps * 0.85))
            v = cam.set_fps(fps)
        if self.cap_var.get():
            period = 1e6 / (cam.current_fps() or fps)
            e = cam.get_float("ExposureTime")
            if e is not None and e > period and not cam.get_auto("exposure"):
                cam.set_exposure(period)
        self.sync_controls(force=False)
        self.exp_sl.set_value(cam.get_float("ExposureTime"))
        return v

    def _set_exposure(self, exp):
        cam = self.slot.cam
        if cam is None:
            return None
        self.exp_sl.set_auto(False)
        if self.cap_var.get() and not cam.get_auto("fps"):
            fps = cam.current_fps()
            if fps:
                exp = min(exp, 1e6 / fps)
        v = cam.set_exposure(exp)
        self.fps_sl.set_value(cam.current_fps())
        return v

    def _set_gain(self, gain):
        cam = self.slot.cam
        if cam is None:
            return None
        self.gain_sl.set_auto(False)
        return cam.set_gain(gain)

    def _set_auto(self, which, on):
        cam = self.slot.cam
        if cam is None:
            return
        if not cam.set_auto(which, on):
            log(f"[{self.slot.tag}] this camera has no automatic {which} mode")
        else:
            log(f"[{self.slot.tag}] {which} auto {'ON' if on else 'OFF'}")
        self.sync_controls(force=True)

    def _on_pixfmt(self, _event=None):
        cam = self.slot.cam
        name = self.pixfmt_var.get()
        if cam is None or not name or name == cam.get_enum("PixelFormat"):
            return
        if self.slot.recording:
            messagebox.showwarning("Recording", "Can't change the pixel format while recording.")
            self.load_settings()
            return
        if cam.set_pixel_format(name):
            log(f"[{self.slot.tag}] pixel format -> {name}")
        else:
            log(f"[{self.slot.tag}] could not set pixel format {name}")
        self.load_settings()

    def set_compact(self, compact):
        """Hide the settings block so the live view gets the space."""
        for f in self._settings_frames:
            if compact:
                f.grid_remove()
            else:
                f.grid()

    def open_popout(self):
        if self.popout is not None:
            self.popout.deiconify()
            self.popout.lift()
            return
        self.popout = LiveWindow(self)

    def open_browser(self):
        if self.slot.cam is None:
            return
        if self.browser is not None:
            self.browser.lift()
            return
        self.browser = NodeBrowser(self)

    # -- periodic refresh ----------------------------------------------------
    def refresh(self):
        slot = self.slot
        if not slot.connected:
            return
        arr = slot.latest
        if self.popout is not None:
            self.popout.refresh(arr)
        if str(self.app.nb.select()) != str(self.app.cam_tab):
            return      # tab not visible - don't spend CPU on rendering
        if arr is not None:
            cm, ac, sm = self.app.cmap_var.get(), self.app.auto_var.get(), self.app.sat_var.get()
            self.zv.show(self.zv.compose(arr, lambda a: render_frame(a, cm, ac, sm)))
            self.tool.update()
            self.calib_var.set(self.calib_text())
            self.zoom_var.set(self.zv.describe())
            self.pix_var.set(pixel_readout(self.zv, arr))
            mx = int(arr.max())
            lvl = saturation_level(arr)
            n_sat = int(np.count_nonzero(arr >= lvl)) if lvl is not None and mx >= lvl else 0
            self.canvas.itemconfigure(
                self._sat_item,
                text=f"SATURATED {100.0 * n_sat / arr.size:.2g}%" if n_sat else "")
            shape = "x".join(str(v) for v in arr.shape[1::-1])
            text = f"{slot.fps:5.1f} fps | {shape} {arr.dtype} | max {mx}"
        else:
            text = f"{slot.fps:5.1f} fps | waiting for frames..."
        if slot.n_incomplete:
            text += f" | incomplete {slot.n_incomplete}"
        w = slot.writer
        if w is not None:
            text += f" | REC {w.n} frames written, queue {w.backlog}"
            self.canvas.itemconfigure(self._rec_item, text="● REC")
        else:
            self.canvas.itemconfigure(self._rec_item, text="")
        self.stats_var.set(text)


# ---------------------------------------------------------------------------
# Beam blocker (your beamblocker.py) + bleaching experiment
# ---------------------------------------------------------------------------
BLOCKER_CAMERA = 1   # channel 1 = shutter in front of the camera
BLOCKER_LASER = 2    # channel 2 = bleaching laser beam

# file-name templates of the two naming modes (Bleaching experiment tab -> "Naming")
NAME_TEMPLATES = {
    "temperature": "BleachTime{tbleach:.2f}sPower{power}mW_spot{spot}_T{temperature}degC",
    "waveform": "BleachTime{tbleach:.2f}sPower{power}mW_spot{spot}_{waveform}"
                "_Vmin{vmin}V_Vmax{vmax}V_f{freq}",
}
DEFAULT_NAME_TEMPLATE = NAME_TEMPLATES["temperature"]
# default save folder of the Bleaching experiment tab: ..\test next to this program's folder
DEFAULT_BLEACH_FOLDER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "test")
WAVEFORMS = ["Square", "Ramp", "Sine", "Triangle", "Sawtooth", "DC"]
FREQ_UNITS = ["Hz", "mHz"]


class _PointToP(string.Formatter):
    """str.format that writes the decimal point of every filled-in field as 'p'
    (0.5 -> 0p5, -1.5 -> -1p5); literal text of the template is left alone."""

    def format_field(self, value, format_spec):
        return super().format_field(value, format_spec).replace(".", "p")
NAME_FIELDS = {
    "temperature": "fields: {tbleach} {power} {tobserve} {temperature} {spot} {pre} "
                   "{run} {date} {time}",
    "waveform": "fields: {tbleach} {power} {tobserve} {spot} {pre} {run} {date} {time} "
                "{waveform} {vmin} {vmax} {freq} (= value+unit, e.g. 500mHz)",
}


class SimulatedBlocker:
    """Stand-in with the same methods as beamblocker.Beamblocker (for dry runs)."""

    def __init__(self, port="SIM"):
        self.port = port
        self.state = {1: "released", 2: "blocked"}

    def move_to(self, angle, ch=2):
        log(f"[sim blocker] SET {ch} {angle}")
        time.sleep(.2)

    def block(self, ch=2):
        self.state[ch] = "blocked"
        self.move_to(92 if ch == 1 else 85, ch=ch)

    def release(self, ch=2):
        self.state[ch] = "released"
        self.move_to(60 if ch == 1 else 120, ch=ch)

    def bleach(self, tb=10):
        self.block(1)
        time.sleep(1)
        self.release(2)
        time.sleep(tb)
        self.block(2)

    def off(self):
        self.block(2)
        time.sleep(.5)
        self.release(1)


def load_beamblocker_module(path):
    """Import the user's beamblocker.py from a file path."""
    import importlib.util
    import sys as _sys
    folder = os.path.dirname(os.path.abspath(path))
    if folder not in _sys.path:
        _sys.path.insert(0, folder)
    spec = importlib.util.spec_from_file_location("beamblocker", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    if not hasattr(mod, "Beamblocker"):
        raise RuntimeError(f"{path} has no class Beamblocker")
    return mod


def find_beamblocker_py():
    """Look for beamblocker.py next to this program and in the working dir."""
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (here, os.getcwd()):
        p = os.path.join(d, "beamblocker.py")
        if os.path.exists(p):
            return p
    return ""


def list_serial_ports():
    try:
        from serial.tools import list_ports
        return [p.device for p in list_ports.comports()]
    except Exception:
        return []


def close_blocker(b):
    for attr in ("close",):
        fn = getattr(b, attr, None)
        if callable(fn):
            with contextlib.suppress(Exception):
                fn()
            return
    for attr in ("arduino", "ser", "serial"):
        s = getattr(b, attr, None)
        if s is not None and hasattr(s, "close"):
            with contextlib.suppress(Exception):
                s.close()
            return


class Aborted(Exception):
    pass


class ExperimentRunner(threading.Thread):
    """Runs one bleaching measurement (or a series) - the same sequence as
    bleachingtemperature.py:

        cam.recordstart(name)
        [optional baseline wait]
        blocker.bleach(tb)       = block(1); sleep(1); release(2); sleep(tb); block(2)
        blocker.release(1)
        sleep(tobserve)
        cam.recordstop()

    Every beam-blocker action is time-stamped relative to the recording start
    and written to <name>_events.csv.
    """

    def __init__(self, app, blocker, runs, p):
        super().__init__(daemon=True, name="experiment")
        self.app = app
        self.ctrl = app.controller
        self.blocker = blocker
        self.runs = runs          # list of dicts with the per-run parameters + name
        self.p = p                # shared options
        self.abort_evt = threading.Event()
        self.lock = threading.Lock()
        self.status = "starting"
        self.phase = ""
        self.phase_end = None
        self.run_index = 0
        self.done = False
        self.t0 = None
        self.events = []

    # -- helpers ------------------------------------------------------------
    def _set(self, status=None, phase=None, duration=None):
        with self.lock:
            if status is not None:
                self.status = status
            if phase is not None:
                self.phase = phase
                self.phase_end = (time.time() + duration) if duration else None

    def _wait(self, seconds, phase):
        self._set(phase=phase, duration=seconds)
        if seconds > 0 and self.abort_evt.wait(seconds):
            raise Aborted()
        if self.abort_evt.is_set():
            raise Aborted()

    def _event(self, what):
        t = time.time()
        self.events.append((t, what))
        if self.t0:
            log(f"  t={t - self.t0:7.3f} s  {what}")
        else:
            log(f"  (before recording)  {what}")

    def _do(self, what, fn, *args, **kw):
        if self.abort_evt.is_set():
            raise Aborted()
        self._event(what + " (command sent)")
        fn(*args, **kw)
        self._event(what + " (done)")

    def abort(self):
        self.abort_evt.set()

    # -- main ---------------------------------------------------------------
    def run(self):
        b, p = self.blocker, self.p
        try:
            for i, r in enumerate(self.runs):
                self.run_index = i
                if i > 0 and p["between"] > 0:
                    self._set(status=f"waiting before run {i + 1}/{len(self.runs)}")
                    self._wait(p["between"], "pause between runs")
                self._one(r, i)
            self._set(status="finished", phase="")
        except Aborted:
            self._set(status="ABORTED", phase="")
            log("Experiment aborted")
        except Exception as e:
            self._set(status=f"ERROR: {e}", phase="")
            log(f"Experiment error: {e}")
        finally:
            # safety: laser beam blocked, recording stopped
            with contextlib.suppress(Exception):
                if self.ctrl.recording:
                    self.ctrl.stop()
            with contextlib.suppress(Exception):
                b.block(BLOCKER_LASER)
            self.done = True

    def _one(self, r, i):
        b, p = self.blocker, self.p
        n = len(self.runs)
        name = r["name"]
        self.events = []
        self.t0 = None
        status = "ok"
        self._set(status=f"run {i + 1}/{n}: {name}")
        wave = (f", {r['waveform']} {r['vmin']}..{r['vmax']} V @ {r['freq']}"
                if r.get("mode") == "waveform" else "")
        log(f"=== Experiment run {i + 1}/{n}: {name}  (tbleach {r['tbleach']} s, "
            f"tobserve {r['tobserve']} s{wave})")
        try:
            if p["prepare"]:
                self._set(phase="preparing beams (laser blocked, camera open)")
                self._do("block laser (ch2)", b.block, BLOCKER_LASER)
                self._do("release camera (ch1)", b.release, BLOCKER_CAMERA)

            if not self.ctrl.start(name):
                raise RuntimeError("recording did not start (no camera connected/selected?)")
            self.t0 = self.ctrl.rec_t0 or time.time()
            self._event("RECORD START")

            if r["pre"] > 0:
                self._wait(r["pre"], "baseline before bleaching")

            if p["use_bleach_fn"]:
                # exactly blocker.bleach(tb) from beamblocker.py (cannot be interrupted)
                self._set(phase=f"blocker.bleach(tb={r['tbleach']})",
                          duration=r["tbleach"] + 1.6)
                self._do(f"blocker.bleach(tb={r['tbleach']})", b.bleach, tb=r["tbleach"])
            else:
                # the same steps as blocker.bleach(), but abortable and time-stamped
                self._set(phase="blocking camera")
                self._do("block camera (ch1)", b.block, BLOCKER_CAMERA)
                self._wait(p["cam_delay"], "camera blocked, waiting")
                self._set(phase="laser ON")
                self._do("release laser (ch2)  = BLEACH START", b.release, BLOCKER_LASER)
                self._wait(r["tbleach"], "BLEACHING")
                self._do("block laser (ch2)  = BLEACH END", b.block, BLOCKER_LASER)

            if p["release_cam"]:
                self._do("release camera (ch1)", b.release, BLOCKER_CAMERA)

            self._wait(r["tobserve"], "observing")
        except Aborted:
            status = "aborted"
            raise
        except Exception as e:
            status = f"error: {e}"
            raise
        finally:
            with contextlib.suppress(Exception):
                b.block(BLOCKER_LASER)
            if self.ctrl.recording:
                self.ctrl.stop()
                self._event("RECORD STOP")
            self._write_files(r, status)

    def _write_files(self, r, status):
        folder = self.ctrl.folder
        name = r["name"]
        try:
            if self.events:
                path = unique_base(os.path.join(folder, name + "_events")) + ".csv"
                t0 = self.t0 or self.events[0][0]
                with open(path, "w") as f:
                    # t_rel_s: seconds relative to RECORD START (negative = before)
                    f.write("t_rel_s,host_time_s,event\n")
                    for t, what in self.events:
                        f.write(f"{t - t0:.4f},{t:.6f},{what}\n")
            wave = r.get("mode") == "waveform"
            # waveform runs get their own log, so the columns of experiment_log.csv
            # stay as they were
            logp = os.path.join(folder, "experiment_log_waveform.csv" if wave
                                else "experiment_log.csv")
            new = not os.path.exists(logp)
            with open(logp, "a") as f:
                if new:
                    f.write("datetime,name,tbleach_s,power_mW,tobserve_s,temperature,spot,"
                            "baseline_s,"
                            + ("waveform,vmin_V,vmax_V,freq,freq_unit," if wave else "")
                            + "status\n")
                extra = (f"{r['waveform']},{r['vmin']},{r['vmax']},{r['freq_value']},"
                         f"{r['freq_unit']}," if wave else "")
                f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')},{name},"
                        f"{r['tbleach']},{r['power']},{r['tobserve']},{r['temperature']},"
                        f"{r['spot']},{r['pre']},{extra}{status}\n")
        except Exception as e:
            log(f"could not write experiment log: {e}")


class ExperimentTab(ttk.Frame):
    PREVIEW_W, PREVIEW_H = 320, 240

    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.blocker = None
        self.runner = None
        self._photos = [None] * N_SLOTS

        left = ttk.Frame(self)
        left.grid(row=0, column=0, sticky="nw", padx=6, pady=6)
        self.rowconfigure(0, weight=1)
        self.columnconfigure(1, weight=1)
        right = ttk.Frame(self)
        right.grid(row=0, column=1, sticky="nsew", padx=6, pady=6)
        right.columnconfigure(0, weight=1)

        # --- beam blocker -----------------------------------------------------
        bb = ttk.LabelFrame(left, text="Beam blocker (Arduino) - uses your beamblocker.py")
        bb.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(bb, text="beamblocker.py:").grid(row=0, column=0, sticky="w", padx=4, pady=2)
        self.mod_var = tk.StringVar(value=find_beamblocker_py())
        ttk.Entry(bb, textvariable=self.mod_var, width=46).grid(row=0, column=1, columnspan=3,
                                                                 sticky="w", padx=2)
        ttk.Button(bb, text="...", width=3, command=self._browse_mod).grid(row=0, column=4)
        ttk.Label(bb, text="Port:").grid(row=1, column=0, sticky="w", padx=4, pady=2)
        self.port_var = tk.StringVar(value="COM8")
        self.port_combo = ttk.Combobox(bb, textvariable=self.port_var, width=10,
                                       values=list_serial_ports())
        self.port_combo.grid(row=1, column=1, sticky="w", padx=2)
        self.port_combo.bind("<Button-1>",
                             lambda e: self.port_combo.configure(values=list_serial_ports()))
        self.sim_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bb, text="Simulated (dry run, no Arduino)",
                        variable=self.sim_var).grid(row=1, column=2, sticky="w", padx=6)
        self.bb_btn = ttk.Button(bb, text="Connect", command=self.toggle_blocker)
        self.bb_btn.grid(row=1, column=3, columnspan=2, sticky="e", padx=4)
        self.bb_status = tk.StringVar(value="not connected")
        self.bb_status_lbl = ttk.Label(bb, textvariable=self.bb_status, foreground="red")
        self.bb_status_lbl.grid(row=2, column=0, columnspan=5, sticky="w", padx=4)

        man = ttk.Frame(bb)
        man.grid(row=3, column=0, columnspan=5, sticky="w", padx=4, pady=(2, 4))
        self.manual_btns = []
        for r_, (txt, fn) in enumerate([
                ("Block camera (1)", lambda: self._manual("block", BLOCKER_CAMERA)),
                ("Release camera (1)", lambda: self._manual("release", BLOCKER_CAMERA)),
                ("Block laser (2)", lambda: self._manual("block", BLOCKER_LASER)),
                ("Release laser (2)", lambda: self._manual("release", BLOCKER_LASER)),
                ("off()  (laser blocked, camera open)", lambda: self._manual("off")),
        ]):
            btn = ttk.Button(man, text=txt, command=fn)
            btn.grid(row=r_ // 2, column=r_ % 2, sticky="ew", padx=2, pady=1)
            self.manual_btns.append(btn)
        mv = ttk.Frame(man)
        mv.grid(row=3, column=0, columnspan=2, sticky="w", pady=(3, 0))
        ttk.Label(mv, text="move_to  ch").pack(side="left")
        self.mv_ch = tk.StringVar(value="2")
        ttk.Combobox(mv, textvariable=self.mv_ch, values=["1", "2"], width=3,
                     state="readonly").pack(side="left", padx=2)
        ttk.Label(mv, text="angle").pack(side="left")
        self.mv_angle = tk.StringVar(value="85")
        ttk.Entry(mv, textvariable=self.mv_angle, width=6).pack(side="left", padx=2)
        b = ttk.Button(mv, text="Move", command=lambda: self._manual("move"))
        b.pack(side="left", padx=2)
        self.manual_btns.append(b)

        # --- parameters ---------------------------------------------------------
        pr = ttk.LabelFrame(left, text="Measurement parameters")
        pr.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        self.vars = {}
        # own save folder (independent of the Cameras tab); used only while a measurement runs
        ttk.Label(pr, text="Folder").grid(row=10, column=0, sticky="w", padx=4, pady=(2, 4))
        self.folder_var = tk.StringVar(value=DEFAULT_BLEACH_FOLDER)
        ttk.Entry(pr, textvariable=self.folder_var, width=50).grid(
            row=10, column=1, columnspan=4, sticky="w", padx=2, pady=(2, 4))
        ttk.Button(pr, text="...", width=3, command=self._browse_folder).grid(row=10, column=5,
                                                                              sticky="w")
        ttk.Button(pr, text="Default", width=7,
                   command=lambda: self.folder_var.set(DEFAULT_BLEACH_FOLDER)
                   ).grid(row=10, column=6, sticky="w", padx=(2, 4))

        def field(row, col, key, label, default, unit="", width=9):
            ttk.Label(pr, text=label).grid(row=row, column=col, sticky="w", padx=4, pady=2)
            v = tk.StringVar(value=str(default))
            ttk.Entry(pr, textvariable=v, width=width).grid(row=row, column=col + 1,
                                                             sticky="w", padx=2)
            ttk.Label(pr, text=unit).grid(row=row, column=col + 2, sticky="w")
            v.trace_add("write", lambda *a: self.update_preview())
            self.vars[key] = v

        field(0, 0, "tbleach", "t bleach", "0.5", "s")
        field(0, 3, "tobserve", "t observe", "15", "s")
        field(1, 0, "power", "Power", "10", "mW")
        field(1, 3, "temperature", "Temperature", "56", "°C")
        field(2, 0, "spot", "Spot #", "111", "")
        field(2, 3, "pre", "Baseline before", "0", "s")
        self.autoinc_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(pr, text="Spot +1 after each run", variable=self.autoinc_var
                        ).grid(row=3, column=0, columnspan=3, sticky="w", padx=4)
        self.point_p_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(pr, text="Decimal point as p (0.5 → 0p5)", variable=self.point_p_var,
                        command=self.update_preview
                        ).grid(row=3, column=3, columnspan=3, sticky="w", padx=4)

        # naming mode: bleaching at a temperature, or with a voltage waveform applied
        nm = ttk.Frame(pr)
        nm.grid(row=4, column=0, columnspan=6, sticky="w", padx=4, pady=(6, 0))
        ttk.Label(nm, text="Naming:").pack(side="left")
        self.mode_var = tk.StringVar(value="temperature")
        self._mode_shown = "temperature"
        self._templates = dict(NAME_TEMPLATES)   # each mode keeps its own edited template
        for val, txt in (("temperature", "Temperature"), ("waveform", "Waveform (Vmin/Vmax/f)")):
            ttk.Radiobutton(nm, text=txt, value=val, variable=self.mode_var,
                            command=self._on_mode).pack(side="left", padx=(8, 0))

        self.wf_frame = wf = ttk.Frame(pr)
        wf.grid(row=5, column=0, columnspan=6, sticky="w", padx=4, pady=(2, 0))
        ttk.Label(wf, text="Waveform").grid(row=0, column=0, sticky="w", pady=2)
        self.wf_var = tk.StringVar(value=WAVEFORMS[0])
        ttk.Combobox(wf, textvariable=self.wf_var, values=WAVEFORMS, width=9
                     ).grid(row=0, column=1, sticky="w", padx=(4, 10))
        ttk.Label(wf, text="Vmin").grid(row=0, column=2, sticky="w")
        self.vmin_var = tk.StringVar(value="0")
        ttk.Entry(wf, textvariable=self.vmin_var, width=6).grid(row=0, column=3, padx=2)
        ttk.Label(wf, text="V").grid(row=0, column=4, sticky="w", padx=(0, 10))
        ttk.Label(wf, text="Vmax").grid(row=0, column=5, sticky="w")
        self.vmax_var = tk.StringVar(value="5")
        ttk.Entry(wf, textvariable=self.vmax_var, width=6).grid(row=0, column=6, padx=2)
        ttk.Label(wf, text="V").grid(row=0, column=7, sticky="w", padx=(0, 10))
        ttk.Label(wf, text="f").grid(row=0, column=8, sticky="w")
        self.freq_var = tk.StringVar(value="1")
        ttk.Entry(wf, textvariable=self.freq_var, width=6).grid(row=0, column=9, padx=2)
        self.funit_var = tk.StringVar(value=FREQ_UNITS[0])
        ttk.Combobox(wf, textvariable=self.funit_var, values=FREQ_UNITS, width=5,
                     state="readonly").grid(row=0, column=10, sticky="w")
        for v in (self.wf_var, self.vmin_var, self.vmax_var, self.freq_var, self.funit_var):
            v.trace_add("write", lambda *a: self.update_preview())
        wf.grid_remove()

        ttk.Label(pr, text="File name").grid(row=6, column=0, sticky="w", padx=4, pady=(6, 2))
        self.tmpl_var = tk.StringVar(value=DEFAULT_NAME_TEMPLATE)
        ttk.Entry(pr, textvariable=self.tmpl_var, width=58).grid(row=6, column=1, columnspan=5,
                                                                 sticky="w", padx=2,
                                                                 pady=(6, 2))
        self.tmpl_var.trace_add("write", lambda *a: self.update_preview())
        ttk.Button(pr, text="Default", width=7,
                   command=lambda: self.tmpl_var.set(NAME_TEMPLATES[self.mode_var.get()])
                   ).grid(row=6, column=6, sticky="w", padx=(2, 4), pady=(6, 2))
        self.fields_var = tk.StringVar(value=NAME_FIELDS["temperature"])
        ttk.Label(pr, textvariable=self.fields_var, foreground="#666666",
                  font=("TkDefaultFont", 8)).grid(row=7, column=1, columnspan=5, sticky="w")
        self.preview_var = tk.StringVar()
        ttk.Label(pr, textvariable=self.preview_var, foreground="#0050a0").grid(
            row=8, column=0, columnspan=6, sticky="w", padx=4, pady=(2, 4))

        # --- series ---------------------------------------------------------------
        se = ttk.LabelFrame(left, text="Series (optional)")
        se.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(se, text="t bleach list").grid(row=0, column=0, sticky="w", padx=4, pady=2)
        self.series_var = tk.StringVar(value="")
        ttk.Entry(se, textvariable=self.series_var, width=26).grid(row=0, column=1, sticky="w")
        ttk.Label(se, text="s, e.g. 0.1, 0.2, 0.5, 1  (empty = single run)",
                  foreground="#666666").grid(row=0, column=2, columnspan=3, sticky="w", padx=4)
        ttk.Label(se, text="Repeats").grid(row=1, column=0, sticky="w", padx=4, pady=2)
        self.repeats_var = tk.StringVar(value="1")
        ttk.Entry(se, textvariable=self.repeats_var, width=6).grid(row=1, column=1, sticky="w")
        ttk.Label(se, text="Wait between runs").grid(row=1, column=2, sticky="e", padx=4)
        self.between_var = tk.StringVar(value="30")
        ttk.Entry(se, textvariable=self.between_var, width=6).grid(row=1, column=3, sticky="w")
        ttk.Label(se, text="s").grid(row=1, column=4, sticky="w")
        for v in (self.series_var, self.repeats_var):
            v.trace_add("write", lambda *a: self.update_preview())

        # --- options ----------------------------------------------------------
        op = ttk.LabelFrame(left, text="Sequence options")
        op.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        self.prepare_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(op, text="Before recording: block laser, release camera",
                        variable=self.prepare_var).grid(row=0, column=0, columnspan=4,
                                                        sticky="w", padx=4)
        self.release_cam_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(op, text="After bleaching: release camera (blocker.release(1))",
                        variable=self.release_cam_var).grid(row=1, column=0, columnspan=4,
                                                            sticky="w", padx=4)
        self.use_fn_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(op, text="Call blocker.bleach(tb) directly (can't be aborted mid-bleach)",
                        variable=self.use_fn_var).grid(row=2, column=0, columnspan=4,
                                                       sticky="w", padx=4)
        ttk.Label(op, text="Camera block -> laser on delay").grid(row=3, column=0, sticky="w",
                                                                  padx=4, pady=(2, 4))
        self.cam_delay_var = tk.StringVar(value="1")
        ttk.Entry(op, textvariable=self.cam_delay_var, width=6).grid(row=3, column=1,
                                                                     sticky="w", pady=(2, 4))
        ttk.Label(op, text="s  (1 s in beamblocker.bleach)").grid(row=3, column=2, sticky="w",
                                                                  pady=(2, 4))
        for row_, (txt, attr) in enumerate((("Save timestamps", "ts_var"),
                                            ("Save .json", "json_var")), start=4):
            ttk.Label(op, text=txt).grid(row=row_, column=0, sticky="w", padx=4, pady=(0, 4))
            sf = ttk.Frame(op)
            sf.grid(row=row_, column=1, columnspan=3, sticky="w", pady=(0, 4))
            for i, panel in enumerate(app.panels):
                ttk.Checkbutton(sf, text=f"Camera {i + 1}", variable=getattr(panel, attr),
                                style="Side.TCheckbutton",
                                command=panel._on_sidefiles).pack(side="left", padx=(0, 8))

        # --- run ------------------------------------------------------------------
        rn = ttk.Frame(left)
        rn.grid(row=4, column=0, sticky="ew")
        self.run_btn = ttk.Button(rn, text="▶ Run measurement", command=self.start, width=22,
                                  style="Go.TButton")
        self.run_btn.grid(row=0, column=0, padx=(0, 6))
        self.abort_btn = ttk.Button(rn, text="■ Abort", command=self.abort, state="disabled")
        self.abort_btn.grid(row=0, column=1)
        self.run_status = tk.StringVar(value="idle")
        ttk.Label(rn, textvariable=self.run_status, font=("TkDefaultFont", 10, "bold")
                  ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.phase_var = tk.StringVar(value="")
        ttk.Label(rn, textvariable=self.phase_var).grid(row=2, column=0, columnspan=3,
                                                        sticky="w")
        self.progress = ttk.Progressbar(rn, length=380, mode="determinate")
        self.progress.grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # --- live previews ---------------------------------------------------------
        ttk.Label(right, text="Live view (settings in the Cameras tab) - wheel: zoom, "
                              "drag: move, double-click: fit").grid(row=0, column=0, sticky="w")
        self.canvases = []
        self.cap_vars = []
        for i in range(N_SLOTS):
            c = tk.Canvas(right, width=self.PREVIEW_W, height=self.PREVIEW_H, bg="black",
                          highlightthickness=0)
            c.grid(row=1 + 2 * i, column=0, pady=(4, 0), sticky="nsew")
            right.rowconfigure(1 + 2 * i, weight=1)
            zv = ZoomView(c, self.PREVIEW_W, self.PREVIEW_H)
            txt = c.create_text(6, 6, anchor="nw", fill="#ff3030", text="",
                                font=("TkDefaultFont", 10, "bold"))
            self.canvases.append((c, zv, txt))
            v = tk.StringVar(value=f"Camera {i + 1}: not connected")
            ttk.Label(right, textvariable=v).grid(row=2 + 2 * i, column=0, sticky="w")
            self.cap_vars.append(v)

        self._set_blocker_ui(False)
        self.update_preview()

    # -- blocker -----------------------------------------------------------------
    def _browse_mod(self):
        p = filedialog.askopenfilename(title="Select beamblocker.py",
                                       filetypes=[("Python", "*.py")])
        if p:
            self.mod_var.set(p)

    def _browse_folder(self):
        d = filedialog.askdirectory(initialdir=self.folder_var.get() or os.getcwd())
        if d:
            self.folder_var.set(os.path.normpath(d))

    def _set_blocker_ui(self, connected):
        for b in self.manual_btns:
            b.configure(state="normal" if connected else "disabled")
        self.bb_btn.configure(text="Disconnect" if connected else "Connect")

    def toggle_blocker(self):
        if self.blocker is not None:
            if self.runner is not None and not self.runner.done:
                messagebox.showwarning("Running", "Abort the measurement first.")
                return
            close_blocker(self.blocker)
            self.blocker = None
            self.bb_status.set("not connected")
            self.bb_status_lbl.configure(foreground=ui_color("red"))
            self._set_blocker_ui(False)
            log("Beam blocker disconnected")
            return
        port = self.port_var.get().strip()
        try:
            if self.sim_var.get():
                self.blocker = SimulatedBlocker(port)
                desc = "SIMULATED blocker"
            else:
                path = self.mod_var.get().strip()
                if not path or not os.path.exists(path):
                    raise RuntimeError("Select your beamblocker.py first")
                mod = load_beamblocker_module(path)
                self.blocker = mod.Beamblocker(port=port)
                desc = f"{os.path.basename(path)} on {port}"
        except Exception as e:
            self.blocker = None
            messagebox.showerror("Beam blocker", f"Could not connect:\n{e}")
            return
        self.bb_status.set(f"connected: {desc}")
        self.bb_status_lbl.configure(foreground=ui_color("green"))
        self._set_blocker_ui(True)
        log(f"Beam blocker connected ({desc})")

    def _manual(self, what, ch=None):
        b = self.blocker
        if b is None:
            return
        if self.runner is not None and not self.runner.done:
            messagebox.showwarning("Running", "A measurement is running.")
            return

        def work():
            try:
                if what == "block":
                    b.block(ch)
                elif what == "release":
                    b.release(ch)
                elif what == "off":
                    b.off()
                elif what == "move":
                    b.move_to(float(self.mv_angle.get()), ch=int(self.mv_ch.get()))
                log(f"Beam blocker: {what}" + (f" ch{ch}" if ch else ""))
            except Exception as e:
                log(f"Beam blocker error: {e}")
        threading.Thread(target=work, daemon=True).start()

    # -- parameters ----------------------------------------------------------------
    def _num(self, key, cast=float):
        s = self.vars[key].get().strip().replace(",", ".")
        return cast(float(s)) if cast is int else cast(s)

    def _on_mode(self):
        """Switch naming mode; each mode remembers its own (possibly edited) template."""
        mode = self.mode_var.get()
        if mode == self._mode_shown:
            return
        self._templates[self._mode_shown] = self.tmpl_var.get()
        self._mode_shown = mode
        if mode == "waveform":
            self.wf_frame.grid()
        else:
            self.wf_frame.grid_remove()
        self.fields_var.set(NAME_FIELDS[mode])
        self.tmpl_var.set(self._templates[mode])   # also refreshes the preview

    def build_runs(self):
        """List of per-run parameter dicts, with file names."""
        mode = self.mode_var.get()
        wave = dict(waveform=self.wf_var.get().strip(),
                    vmin=_numlike(self.vmin_var.get().strip()),
                    vmax=_numlike(self.vmax_var.get().strip()),
                    freq_value=_numlike(self.freq_var.get().strip()),
                    freq_unit=self.funit_var.get())
        wave["freq"] = f"{wave['freq_value']}{wave['freq_unit']}"
        if mode == "waveform":
            for k, label in (("vmin", "Vmin"), ("vmax", "Vmax"), ("freq_value", "f")):
                if not isinstance(wave[k], (int, float)):
                    raise ValueError(f"{label} is not a number")
        tb = self._num("tbleach")
        tobs = self._num("tobserve")
        pre = self._num("pre")
        power = self.vars["power"].get().strip()
        temp = self.vars["temperature"].get().strip()
        spot0 = self._num("spot", int)
        series = [x for x in re.split(r"[;,\s]+", self.series_var.get().strip()) if x]
        tbs = [float(x.replace(",", ".")) for x in series] if series else [tb]
        reps = max(1, int(float(self.repeats_var.get() or 1)))
        runs = []
        k = 0
        for t in tbs:
            for _ in range(reps):
                spot = spot0 + k if self.autoinc_var.get() else spot0
                now = datetime.datetime.now()
                fields = dict(tbleach=t, power=_numlike(power), tobserve=tobs,
                              temperature=_numlike(temp), spot=spot, pre=pre, run=k + 1,
                              date=now.strftime("%Y%m%d"), time=now.strftime("%H%M%S"),
                              **wave)
                if self.point_p_var.get():
                    name = _PointToP().format(self.tmpl_var.get(), **fields)
                else:
                    name = self.tmpl_var.get().format(**fields)
                runs.append(dict(fields, name=name, power=power, temperature=temp, mode=mode))
                k += 1
        return runs

    def update_preview(self):
        try:
            runs = self.build_runs()
            extra = f"   (+{len(runs) - 1} more runs)" if len(runs) > 1 else ""
            per = runs[0]["pre"] + runs[0]["tbleach"] + runs[0]["tobserve"] + 1.8
            self.preview_var.set(f"→ {runs[0]['name']}{extra}   ~{per:.0f} s per run")
        except Exception as e:
            self.preview_var.set(f"name/parameters invalid: {e}")

    # -- run -------------------------------------------------------------------------
    def start(self):
        if self.runner is not None and not self.runner.done:
            return
        if self.blocker is None:
            messagebox.showwarning("Beam blocker", "Connect the beam blocker first "
                                   "(or tick 'Simulated' for a dry run).")
            return
        if not any(s.connected and s.include for s in self.app.slots):
            messagebox.showwarning("Cameras", "No camera is connected / selected for "
                                   "recording (Cameras tab).")
            return
        if self.app.controller.recording:
            messagebox.showwarning("Recording", "A recording is already running.")
            return
        try:
            runs = self.build_runs()
            p = dict(prepare=self.prepare_var.get(), release_cam=self.release_cam_var.get(),
                     use_bleach_fn=self.use_fn_var.get(),
                     cam_delay=float(self.cam_delay_var.get().replace(",", ".")),
                     between=float(self.between_var.get().replace(",", ".") or 0))
        except Exception as e:
            messagebox.showerror("Parameters", f"Invalid parameters: {e}")
            return
        ctrl = self.app.controller
        folder = self.folder_var.get().strip().strip('"').strip("'")
        if not folder:
            messagebox.showerror("Folder", "Enter a folder for the measurement.")
            return
        prev = ctrl.folder
        ctrl.set_folder(folder)
        if os.path.normcase(os.path.abspath(ctrl.folder)) != \
                os.path.normcase(os.path.abspath(folder)):
            messagebox.showerror("Folder", f"Cannot create/use folder:\n{folder}")
            return
        self._prev_folder = prev     # the Cameras tab folder, restored when the run ends
        self.runner = ExperimentRunner(self.app, self.blocker, runs, p)
        self._n_runs = len(runs)
        self._spot_after = runs[-1]["spot"] + 1
        self.runner.start()
        self.run_btn.configure(state="disabled")
        self.abort_btn.configure(state="normal")

    def abort(self):
        if self.runner is not None:
            self.runner.abort()

    # -- periodic GUI update (called from App._tick) ---------------------------------
    def refresh(self):
        r = self.runner
        if r is not None:
            with r.lock:
                status, phase, end = r.status, r.phase, r.phase_end
            self.run_status.set(status)
            if end:
                left_s = max(0.0, end - time.time())
                self.phase_var.set(f"{phase}  -  {left_s:5.1f} s left")
            else:
                self.phase_var.set(phase)
            done_runs = r.run_index + (1 if r.done else 0)
            self.progress["maximum"] = self._n_runs
            self.progress["value"] = done_runs if r.done else r.run_index
            if r.done:
                self.run_btn.configure(state="normal")
                self.abort_btn.configure(state="disabled")
                if status == "finished" and self.autoinc_var.get():
                    self.vars["spot"].set(str(self._spot_after))
                self.phase_var.set("")
                self.runner = None
                if getattr(self, "_prev_folder", None):
                    self.app.controller.set_folder(self._prev_folder)
                    self._prev_folder = None
        # previews
        if str(self.app.nb.select()) != str(self):
            return
        for i, slot in enumerate(self.app.slots):
            c, zv, txt = self.canvases[i]
            arr = slot.latest if slot.connected else None
            if arr is None:
                self.cap_vars[i].set(f"Camera {i + 1}: " +
                                     ("waiting..." if slot.connected else "not connected"))
                continue
            cm, ac, sm = self.app.cmap_var.get(), self.app.auto_var.get(), self.app.sat_var.get()
            zv.show(zv.compose(arr, lambda a: render_frame(a, cm, ac, sm)))
            z = "" if zv.zoom <= 1.0 else f"   zoom {zv.describe()}"
            c.itemconfigure(txt, text=("● REC" if slot.recording else "") + z)
            self.cap_vars[i].set(f"Camera {i + 1} ({slot.tag}): {slot.fps:5.1f} fps, "
                                 f"max {int(arr.max())}, record as {slot.fmt.split(' ')[0]}")

    def shutdown(self):
        if self.runner is not None and not self.runner.done:
            self.runner.abort()
            self.runner.join(timeout=5)
        if self.blocker is not None:
            with contextlib.suppress(Exception):
                self.blocker.block(BLOCKER_LASER)
            close_blocker(self.blocker)
            self.blocker = None


def _numlike(s):
    """'10' -> 10, '10.5' -> 10.5, anything else unchanged (for name formatting)."""
    try:
        f = float(str(s).replace(",", "."))
        return int(f) if f.is_integer() and "." not in str(s) else f
    except ValueError:
        return s


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Dark mode + program settings
# ---------------------------------------------------------------------------
DARK = {"on": False}
DARK_FG = {     # hard-coded label colours (light) -> their dark-mode version
    "#0050a0": "#7ab8ff", "#606060": "#a8a8a8", "#666666": "#b0b0b0", "#888888": "#9a9a9a",
    "#d06000": "#ffa64d", "red": "#ff6b6b", "green": "#5fd35f", "black": "#e6e6e6",
    "#c00000": "#ff6a6a", "#007000": "#5ed35e", "#005a9e": "#6cb4ff", "#808080": "#8b8b8b",
}
LIGHT_FG = {v: k for k, v in DARK_FG.items()}
SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "dual_flir_recorder_settings.json")


def ui_color(c):
    """A colour adjusted for the current theme (use for colours set at run time)."""
    return DARK_FG.get(c, c) if DARK["on"] else c


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(d):
    with contextlib.suppress(Exception):
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)


def set_dark_titlebar(win, dark):
    """Dark window title bar on Windows 10 (1809+) / 11; ignored elsewhere."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):       # DWMWA_USE_IMMERSIVE_DARK_MODE (new / old number)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0:
                break
        # make Windows redraw the frame now (SWP_FRAMECHANGED | NOMOVE | NOSIZE |
        # NOZORDER | NOACTIVATE), otherwise the title bar changes only later
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0020 | 0x1 | 0x2 | 0x4 | 0x10)


# ---------------------------------------------------------------------------
# Help tab (F1): quick reference + the manual (README) rendered from Markdown
# ---------------------------------------------------------------------------
HELP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "README_dual_flir_recorder_v6.md")

QUICK_HELP = """# Quick reference

Press **F1** anywhere for this help. F1 on the *Bleaching experiment* tab jumps to its section, F1 in the *Calibrate...* window to *Measuring distances*. Click a heading on the left to jump, or use *Search*. **☾ Dark** (top right of the Cameras tab) switches to dark mode.

## Mouse and keys in the live views

| Action | Result |
|---|---|
| Mouse wheel | zoom in/out around the cursor |
| Left-drag | move around (in *Measure* mode: draw a measuring line) |
| Right- or middle-drag | move around (always) |
| Double-click / *Fit* | whole frame (not in *Measure* mode) |
| Shift while measuring | horizontal / vertical line |
| Click (in *Measure* mode) | remove the line |
| F11 / Esc (pop-out window) | full screen on / off |
"""


def md_slug(title):
    """GitHub-style anchor of a heading: '3.2 Live view' -> '32-live-view'."""
    s = re.sub(r"[^\w\- ]", "", title.strip().lower())
    return s.replace(" ", "-")


class HelpTab(ttk.Frame):
    """Shows QUICK_HELP and the manual (README_dual_flir_recorder_v6.md)."""

    INLINE = re.compile(r"(\{#[0-9a-fA-F]{6}:[^}]+\}|\*\*[^*]+\*\*|`[^`]+`|"
                        r"\[[^\]]+\]\([^)]+\)|(?<![\w*])\*[^*\s][^*]*\*)")

    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.rowconfigure(1, weight=1)
        self.columnconfigure(0, weight=1)

        bar = ttk.Frame(self)
        bar.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))
        ttk.Label(bar, text="Search:").pack(side="left")
        self.find_var = tk.StringVar()
        fe = ttk.Entry(bar, textvariable=self.find_var, width=30)
        fe.pack(side="left", padx=4)
        fe.bind("<Return>", lambda e: self.find_next())
        ttk.Button(bar, text="Find next", command=self.find_next).pack(side="left")
        self.find_msg = tk.StringVar()
        ttk.Label(bar, textvariable=self.find_msg, foreground="#d06000").pack(side="left", padx=6)
        ttk.Button(bar, text="Open manual file", command=self.open_file).pack(side="right")
        ttk.Button(bar, text="Reload", command=self.render).pack(side="right", padx=4)

        pw = ttk.PanedWindow(self, orient="horizontal")
        pw.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        tf = ttk.Frame(pw)
        self.toc = ttk.Treeview(tf, show="tree", selectmode="browse")
        tsb = ttk.Scrollbar(tf, orient="vertical", command=self.toc.yview)
        self.toc.configure(yscrollcommand=tsb.set)
        self.toc.pack(side="left", fill="both", expand=True)
        tsb.pack(side="right", fill="y")
        self.toc.bind("<<TreeviewSelect>>", self._on_toc)
        pw.add(tf, weight=1)

        xf = ttk.Frame(pw)
        fam = tkfont.nametofont("TkDefaultFont").actual("family")
        mono = tkfont.nametofont("TkFixedFont").actual("family")
        self.text = tk.Text(xf, wrap="word", padx=14, pady=10, borderwidth=0,
                            font=(fam, 10), cursor="arrow", spacing1=1, spacing3=2)
        xsb = ttk.Scrollbar(xf, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=xsb.set)
        self.text.pack(side="left", fill="both", expand=True)
        xsb.pack(side="right", fill="y")
        pw.add(xf, weight=4)

        t = self.text
        t.tag_configure("h1", font=(fam, 17, "bold"), spacing1=14, spacing3=6)
        t.tag_configure("h2", font=(fam, 14, "bold"), spacing1=14, spacing3=4)
        t.tag_configure("h3", font=(fam, 12, "bold"), spacing1=10, spacing3=3)
        t.tag_configure("h4", font=(fam, 10, "bold"), spacing1=8, spacing3=2)
        t.tag_configure("bold", font=(fam, 10, "bold"))
        t.tag_configure("italic", font=(fam, 10, "italic"))
        t.tag_configure("code", font=(mono, 9))
        t.tag_configure("block", font=(mono, 9), lmargin1=20, lmargin2=20, wrap="none")
        t.tag_configure("li", lmargin1=12, lmargin2=28)
        t.tag_configure("li2", lmargin1=32, lmargin2=48)
        t.tag_configure("li3", lmargin1=52, lmargin2=68)
        t.tag_configure("row", lmargin1=12, lmargin2=36)
        t.tag_configure("quote", lmargin1=12, lmargin2=12)
        t.tag_configure("link", underline=True)
        self.apply_theme(DARK["on"])
        t.tag_bind("link", "<Enter>", lambda e: t.configure(cursor="hand2"))
        t.tag_bind("link", "<Leave>", lambda e: t.configure(cursor="arrow"))
        self.render()

    HELP_COLORS = {   # light (False) / dark (True) colours of the help text
        False: dict(text=("#ffffff", "#000000"), h12="#003a70", h34="#005a9e",
                    code=("#eef1f4", "#a01040"), block="#f3f5f7", quote="#fff6d8",
                    rule="#c0c0c0", link="#0060c0", found="#ffe060"),
        True: dict(text=("#1e1f22", "#dcdcdc"), h12="#8cc4ff", h34="#6cb4ff",
                   code=("#2d3035", "#ff8fb1"), block="#26292d", quote="#3a3320",
                   rule="#555555", link="#7ab8ff", found="#806000"),
    }

    def apply_theme(self, dark):
        c = self.HELP_COLORS[bool(dark)]
        t = self.text
        t.configure(background=c["text"][0], foreground=c["text"][1],
                    insertbackground=c["text"][1], selectbackground="#2f65ca",
                    selectforeground="#ffffff")
        for tag in ("h1", "h2"):
            t.tag_configure(tag, foreground=c["h12"])
        for tag in ("h3", "h4"):
            t.tag_configure(tag, foreground=c["h34"])
        t.tag_configure("code", background=c["code"][0], foreground=c["code"][1])
        t.tag_configure("block", background=c["block"])
        t.tag_configure("quote", background=c["quote"])
        t.tag_configure("rule", foreground=c["rule"])
        t.tag_configure("link", foreground=c["link"])
        t.tag_configure("found", background=c["found"])
        # coloured {#rrggbb:...} spans
        for tag in t.tag_names():
            if re.fullmatch(r"c[0-9a-fA-F]{6}", tag):
                t.tag_configure(tag, foreground=ui_color("#" + tag[1:]))

    # -- rendering ----------------------------------------------------------------
    def render(self):
        try:
            with open(HELP_FILE, encoding="utf-8") as f:
                manual = f.read()
        except OSError:
            manual = (f"# Manual not found\n\n`{HELP_FILE}` is missing - it should be next to "
                      "the program.")
        t = self.text
        t.configure(state="normal")
        t.delete("1.0", "end")
        self.toc.delete(*self.toc.get_children())
        self.anchors = {}            # slug -> text index mark
        self.headings = []           # (title, mark)
        self._n_links = 0
        self._parse(QUICK_HELP + "\n---\n\n" + manual)
        t.configure(state="disabled")

    def _parse(self, md):
        lines = md.splitlines()
        i, parents = 0, {}
        while i < len(lines):
            ln = lines[i]
            if ln.startswith("```"):                         # code block
                i += 1
                while i < len(lines) and not lines[i].startswith("```"):
                    self.text.insert("end", lines[i] + "\n", "block")
                    i += 1
                i += 1
                continue
            if ln.lstrip().startswith("|"):                  # table
                rows = []
                while i < len(lines) and lines[i].lstrip().startswith("|"):
                    cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                    if not all(re.fullmatch(r":?-+:?", c) for c in cells if c):
                        rows.append(cells)
                    i += 1
                self._table(rows)
                continue
            m = re.match(r"(#{1,4})\s+(.*)", ln)
            if m:
                lvl, title = len(m.group(1)), m.group(2).strip()
                mark = f"h{len(self.headings)}"
                self.text.mark_set(mark, "end-1c")
                self.text.mark_gravity(mark, "left")
                self._inline(title, (f"h{lvl}",))
                self.text.insert("end", "\n")
                self.headings.append((title, mark))
                self.anchors.setdefault(md_slug(self._plain(title)), mark)
                if lvl <= 3:
                    parent = parents.get(lvl - 1, "") if lvl > 1 else ""
                    iid = self.toc.insert(parent, "end", text=self._plain(title),
                                          values=(mark,), open=lvl < 2)
                    parents[lvl] = iid
                    for k in range(lvl + 1, 5):
                        parents.pop(k, None)
                i += 1
                continue
            if re.fullmatch(r"\s*-{3,}\s*", ln):
                self.text.insert("end", "─" * 60 + "\n", "rule")
            elif ln.startswith(">"):
                self._inline(ln.lstrip("> ").rstrip(), ("quote",))
                self.text.insert("end", "\n", "quote")
            elif re.match(r"\s*([-*]|\d+\.)\s+", ln):
                ind = len(ln) - len(ln.lstrip())
                tag = "li" if ind < 2 else ("li2" if ind < 5 else "li3")
                mm = re.match(r"\s*([-*]|\d+\.)\s+(.*)", ln)
                bullet = "•" if mm.group(1) in "-*" else mm.group(1)
                self.text.insert("end", bullet + "  ", (tag,))
                self._inline(mm.group(2), (tag,))
                self.text.insert("end", "\n", (tag,))
            else:
                self._inline(ln, ())
                self.text.insert("end", "\n")
            i += 1

    def _table(self, rows):
        """Tables as indented lines ("first cell - rest"), which wrap nicely."""
        if not rows:
            return
        head, body = rows[0], rows[1:]
        for r in body:
            r = r + [""] * (len(head) - len(r))
            self.text.insert("end", "▸ ", ("row",))
            self._inline(r[0], ("row", "bold"))
            rest = [c for c in r[1:]]
            if len(head) == 2:
                if rest[0]:
                    self.text.insert("end", "  —  ", ("row",))
                    self._inline(rest[0], ("row",))
            else:
                for h, c in zip(head[1:], rest):
                    if c:
                        self.text.insert("end", f"   {self._plain(h)}: ", ("row", "italic"))
                        self._inline(c, ("row",))
            self.text.insert("end", "\n", ("row",))
        self.text.insert("end", "\n")

    @staticmethod
    def _plain(s):
        s = re.sub(r"\{#[0-9a-fA-F]{6}:([^}]+)\}", r"\1", s)
        s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
        return s.replace("**", "").replace("`", "").replace("*", "")

    def _inline(self, s, tags):
        t = self.text
        pos = 0
        for m in self.INLINE.finditer(s):
            if m.start() > pos:
                t.insert("end", s[pos:m.start()], tags)
            tok = m.group(0)
            if tok.startswith("{#"):                 # {#rrggbb:text} = coloured bold text
                col, txt = tok[1:-1].split(":", 1)
                ctag = "c" + col[1:]
                t.tag_configure(ctag, foreground=ui_color(col),
                                font=self.text.tag_cget("bold", "font"))
                t.insert("end", txt, tags + (ctag,))
            elif tok.startswith("**"):
                t.insert("end", tok[2:-2], tags + ("bold",))
            elif tok.startswith("`"):
                t.insert("end", tok[1:-1], tags + ("code",))
            elif tok.startswith("["):
                lm = re.match(r"\[([^\]]+)\]\(([^)]+)\)", tok)
                self._n_links += 1
                ltag = f"lnk{self._n_links}"
                t.insert("end", lm.group(1), tags + ("link", ltag))
                target = lm.group(2)
                t.tag_bind(ltag, "<Button-1>", lambda e, tg=target: self._follow(tg))
            else:
                t.insert("end", tok[1:-1], tags + ("italic",))
            pos = m.end()
        if pos < len(s):
            t.insert("end", s[pos:], tags)

    # -- navigation ------------------------------------------------------------------
    def _jump(self, mark):
        self.text.yview(mark)

    def _follow(self, target):
        if target.startswith("#"):
            mark = self.anchors.get(target[1:])
            if mark:
                self._jump(mark)
        elif re.match(r"https?://", target):
            webbrowser.open(target)
        else:
            path = os.path.join(os.path.dirname(HELP_FILE), target)
            if os.path.exists(path):
                with contextlib.suppress(Exception):
                    os.startfile(path)

    def _on_toc(self, _e=None):
        sel = self.toc.selection()
        if sel:
            self._jump(self.toc.item(sel[0], "values")[0])

    def goto(self, section):
        """Jump to the first heading containing `section` (case-insensitive)."""
        for title, mark in self.headings:
            if section.lower() in self._plain(title).lower():
                self.after_idle(lambda m=mark: self._jump(m))
                return True
        return False

    def find_next(self):
        q = self.find_var.get().strip()
        t = self.text
        t.tag_remove("found", "1.0", "end")
        self.find_msg.set("")
        if not q:
            return
        start = getattr(self, "_find_pos", "1.0")
        idx = t.search(q, start, stopindex="end", nocase=True)
        if not idx:
            idx = t.search(q, "1.0", stopindex="end", nocase=True)
            if idx:
                self.find_msg.set("(from the top)")
        if not idx:
            self.find_msg.set("not found")
            return
        end = f"{idx}+{len(q)}c"
        t.tag_add("found", idx, end)
        t.see(idx)
        self._find_pos = end

    def open_file(self):
        try:
            os.startfile(HELP_FILE)
        except Exception as e:
            messagebox.showerror("Help", f"Could not open {HELP_FILE}:\n{e}")


class App(tk.Tk):
    def __init__(self, host, port):
        super().__init__()
        self.title("Dual FLIR Recorder v6")
        self.system = SpinSystem()
        self.slots = [CameraSlot(i) for i in range(N_SLOTS)]
        self.controller = RecordController(self.slots)
        self.calibrations = Calibrations()
        self.server = None
        self.available = []
        self._folder_seen = -1
        self.settings = load_settings()
        self._light_theme = ttk.Style(self).theme_use()
        self._orig_opts = {}          # light-mode options of plain tk widgets
        self._setup_styles()

        # tabs: cameras | bleaching experiment
        self.nb = ttk.Notebook(self)
        self.nb.grid(row=0, column=0, sticky="nsew", padx=6, pady=(6, 0))
        # everything scales with the window (maximise -> bigger live views)
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        cam_tab = ttk.Frame(self.nb)
        self.nb.add(cam_tab, text="  Cameras  ")
        self.cam_tab = cam_tab

        # top bar
        top = ttk.Frame(cam_tab)
        top.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 4))
        ttk.Button(top, text="Scan for cameras", command=self.scan_cameras).pack(side="left")
        ttk.Button(top, text="? Help (F1)", style="Help.TButton",
                   command=self.show_help).pack(side="right")
        self.dark_btn = ttk.Button(top, text="☾ Dark", width=8, command=self.toggle_dark)
        self.dark_btn.pack(side="right", padx=(0, 4))
        ttk.Label(top, text="   Colormap:").pack(side="left")
        self.cmap_var = tk.StringVar(value="Grayscale")
        ttk.Combobox(top, textvariable=self.cmap_var, values=list(COLORMAPS),
                     state="readonly", width=10).pack(side="left", padx=4)
        self.auto_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Auto contrast (display only)",
                        variable=self.auto_var).pack(side="left", padx=8)
        ttk.Label(top, text="Saturated pixels:").pack(side="left", padx=(8, 2))
        self.sat_var = tk.StringVar(value="white")
        ttk.Combobox(top, textvariable=self.sat_var, values=["white", "red", "colormap"],
                     state="readonly", width=9).pack(side="left")
        self.compact_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Hide camera settings (bigger live view)",
                        variable=self.compact_var,
                        command=lambda: [p.set_compact(self.compact_var.get())
                                         for p in self.panels]).pack(side="left", padx=(12, 0))
        self._sync_counter = 0

        # camera panels
        pf = ttk.Frame(cam_tab)
        pf.grid(row=1, column=0, padx=10, pady=4, sticky="nsew")
        cam_tab.rowconfigure(1, weight=1)
        cam_tab.columnconfigure(0, weight=1)
        pf.rowconfigure(0, weight=1)
        self.panels = []
        for i, s in enumerate(self.slots):
            p = SlotPanel(pf, self, s)
            p.grid(row=0, column=i, padx=4, sticky="nsew")
            pf.columnconfigure(i, weight=1, uniform="cams")
            self.panels.append(p)

        self._build_record_bar()
        self._build_server_bar(host, port)
        self._build_log()

        self.exp_tab = ExperimentTab(self.nb, self)
        self.nb.add(self.exp_tab, text="  Bleaching experiment  ")
        self.help_tab = HelpTab(self.nb, self)
        self.nb.add(self.help_tab, text="  Help (F1)  ")
        self.bind_all("<F1>", self._on_f1)
        # new windows (pop-out, calibration, parameters...) follow the theme
        self.bind_class("Toplevel", "<Map>", self._on_toplevel_map, add="+")
        if self.settings.get("dark_mode"):
            self.apply_theme(True)

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self.scan_cameras)
        self.after(200, self.toggle_server)
        self._tick()

    # -- colours / help -----------------------------------------------------
    def _setup_styles(self):
        """Colours for the important controls (light or dark variant)."""
        dark = DARK["on"]
        st = ttk.Style(self)
        base = tkfont.nametofont("TkDefaultFont")
        if not hasattr(self, "_bold_font"):
            self._bold_font = base.copy()
            self._bold_font.configure(weight="bold")
        bold = self._bold_font
        red, grey, blue, orange, green, dis = (
            ("#ff6b6b", "#8a8a8a", "#7ab8ff", "#ffa64d", "#5fd35f", "#666666") if dark else
            ("#c00000", "#808080", "#005a9e", "#d06000", "#007000", "#a0a0a0"))
        st.configure("Bold.TLabelframe.Label", font=bold)
        # Record this camera: bold red when on, grey when the camera is left out
        st.configure("Record.TCheckbutton", font=bold)
        st.map("Record.TCheckbutton",
               foreground=[("disabled", dis), ("selected", red), ("!selected", grey)],
               font=[("!selected", str(base))])
        # Save timestamps / .json: blue when on, orange when off (file not written)
        st.map("Side.TCheckbutton",
               foreground=[("disabled", dis), ("selected", blue), ("!selected", orange)])
        st.map("Measure.TCheckbutton", foreground=[("selected", blue)],
               font=[("selected", str(bold))])
        st.configure("Rec.TButton", font=bold, foreground=red)
        st.configure("Go.TButton", font=bold, foreground=green)
        st.configure("Help.TButton", foreground=blue)

    # -- dark mode ---------------------------------------------------------------
    def toggle_dark(self):
        self.apply_theme(not DARK["on"])
        self.settings["dark_mode"] = DARK["on"]
        save_settings(self.settings)

    def apply_theme(self, dark):
        DARK["on"] = bool(dark)
        st = ttk.Style(self)
        if dark:
            bg, fg, field, btn, act, border, sel, dis = (
                "#2b2b2b", "#e6e6e6", "#3a3d40", "#3c3f41", "#4b5054", "#555a5f", "#2f65ca",
                "#7a7a7a")
            st.theme_use("clam")
            st.configure(".", background=bg, foreground=fg, fieldbackground=field,
                         bordercolor=border, darkcolor=bg, lightcolor="#3a3a3a",
                         troughcolor="#3a3a3a", selectbackground=sel,
                         selectforeground="#ffffff", insertcolor=fg, arrowcolor=fg,
                         focuscolor=border)
            st.map(".", foreground=[("disabled", dis)], background=[("disabled", bg)])
            st.configure("TButton", background=btn, bordercolor=border)
            st.map("TButton", background=[("pressed", "#2f3133"), ("active", act),
                                          ("disabled", bg)])
            st.configure("TCheckbutton", indicatorbackground=field, indicatorforeground=fg)
            st.map("TCheckbutton", background=[("active", bg)],
                   indicatorbackground=[("disabled", bg), ("pressed", act)])
            st.configure("TEntry", fieldbackground=field, foreground=fg, insertcolor=fg)
            st.map("TEntry", fieldbackground=[("readonly", bg), ("disabled", bg)])
            st.configure("TCombobox", fieldbackground=field, background=btn, foreground=fg,
                         arrowcolor=fg)
            st.map("TCombobox", fieldbackground=[("readonly", field), ("disabled", bg)],
                   foreground=[("readonly", fg), ("disabled", dis)],
                   selectbackground=[("readonly", field)],
                   selectforeground=[("readonly", fg)], background=[("active", act)])
            st.configure("TNotebook", background=bg, bordercolor=border)
            st.configure("TNotebook.Tab", background="#333537", foreground="#c8c8c8",
                         bordercolor=border, padding=(8, 3))
            st.map("TNotebook.Tab", background=[("selected", "#454a4f")],
                   foreground=[("selected", "#ffffff")])
            st.configure("Treeview", background=field, fieldbackground=field, foreground=fg)
            st.map("Treeview", background=[("selected", sel)],
                   foreground=[("selected", "#ffffff")])
            st.configure("Treeview.Heading", background=btn, foreground=fg)
            st.configure("TScrollbar", background=btn, troughcolor=bg, bordercolor=border,
                         arrowcolor=fg)
            st.configure("TLabelframe", background=bg, bordercolor=border)
            st.configure("TLabelframe.Label", background=bg, foreground=fg)
            st.configure("TPanedwindow", background=bg)
            lst = (field, fg, sel)
        else:
            st.theme_use(self._light_theme)
            lst = ("#ffffff", "#000000", "#0078d7")
        # drop-down lists of comboboxes (created later)
        self.option_add("*TCombobox*Listbox.background", lst[0])
        self.option_add("*TCombobox*Listbox.foreground", lst[1])
        self.option_add("*TCombobox*Listbox.selectBackground", lst[2])
        self._setup_styles()
        self._recolor(self)
        for w in self._all_toplevels():
            self._recolor(w)
            set_dark_titlebar(w, dark)
        set_dark_titlebar(self, dark)
        self.help_tab.apply_theme(dark)
        for p in self.panels:                  # slider tracks follow enabled state + theme
            for sl in p.sliders:
                sl._update_state()
        self.dark_btn.configure(text="☀ Light" if dark else "☾ Dark")

    def _all_toplevels(self):
        out, todo = [], list(self.winfo_children())
        while todo:
            w = todo.pop()
            if isinstance(w, tk.Toplevel):
                out.append(w)
            todo.extend(w.winfo_children())
        return out

    def _on_toplevel_map(self, e):
        if DARK["on"] and isinstance(e.widget, tk.Toplevel):
            self._recolor(e.widget)
            set_dark_titlebar(e.widget, True)

    def _recolor(self, root):
        """Apply the theme to hard-coded colours (ttk labels) and plain tk widgets."""
        dark = DARK["on"]
        fgmap = DARK_FG if dark else LIGHT_FG
        tk_dark = {
            tk.Text: dict(background="#1f1f1f", foreground="#dcdcdc",
                          insertbackground="#dcdcdc"),
            tk.Scale: dict(background="#3c3f41", activebackground="#5a6066",
                           foreground="#e6e6e6", highlightbackground="#2b2b2b"),
            tk.Toplevel: dict(background="#2b2b2b"),
            tk.Tk: dict(background="#2b2b2b"),
        }
        todo = [root]
        while todo:
            w = todo.pop()
            todo.extend(c for c in w.winfo_children() if not isinstance(c, tk.Toplevel))
            if w is getattr(getattr(self, "help_tab", None), "text", None):
                continue            # the help text has its own colours
            if isinstance(w, ttk.Widget):
                with contextlib.suppress(tk.TclError):
                    fg = str(w.cget("foreground"))
                    if fg in fgmap:
                        w.configure(foreground=fgmap[fg])
                continue
            opts = next((o for cls, o in tk_dark.items() if isinstance(w, cls)), None)
            if opts is None:
                continue
            key = str(w)
            if dark:
                if key not in self._orig_opts:
                    self._orig_opts[key] = {k: w.cget(k) for k in opts}
                w.configure(**opts)
            elif key in self._orig_opts:
                w.configure(**self._orig_opts.pop(key))

    def show_help(self, section=None):
        self.deiconify()
        self.lift()
        self.nb.select(self.help_tab)
        if section:
            self.help_tab.goto(section)

    def _on_f1(self, _e=None):
        # context help: jump to the part of the manual for the visible tab
        cur = str(self.nb.select())
        section = {str(self.exp_tab): "Bleaching experiment tab",
                   str(self.cam_tab): "Cameras tab"}.get(cur)
        if cur != str(self.help_tab):
            self.show_help(section)
        return "break"

    # -- recording bar -----------------------------------------------------
    def _build_record_bar(self):
        f = ttk.LabelFrame(self.cam_tab, text="Recording (both cameras)", style="Bold.TLabelframe")
        f.grid(row=2, column=0, sticky="ew", padx=10, pady=4)
        ttk.Label(f, text="Folder:").grid(row=0, column=0, sticky="w", padx=5, pady=3)
        self.folder_var = tk.StringVar(value=self.controller.folder)
        fe = ttk.Entry(f, textvariable=self.folder_var, width=80)
        fe.grid(row=0, column=1, columnspan=3, sticky="ew", padx=5)
        fe.bind("<FocusOut>", lambda e: self.controller.set_folder(self.folder_var.get()))
        fe.bind("<Return>", lambda e: self.controller.set_folder(self.folder_var.get()))
        ttk.Button(f, text="Browse...", command=self._browse).grid(row=0, column=4, padx=5)

        ttk.Label(f, text="Name:").grid(row=1, column=0, sticky="w", padx=5, pady=3)
        self.name_var = tk.StringVar()
        ttk.Entry(f, textvariable=self.name_var, width=40).grid(row=1, column=1, sticky="w",
                                                               padx=5)
        ttk.Label(f, text="(format: see 'Record as' per camera)",
                  foreground="#666666").grid(row=1, column=2, columnspan=2, sticky="w")

        of = ttk.Frame(f)
        of.grid(row=2, column=1, columnspan=4, sticky="w", padx=5)
        self.embed_var = tk.BooleanVar(value=self.controller.embed_info)
        ttk.Checkbutton(of, text="TWV: stamp last command text into first pixels "
                                 "(as FlyCapture2Natan)", variable=self.embed_var,
                        command=lambda: setattr(self.controller, "embed_info",
                                                self.embed_var.get())).pack(side="left")

        bf = ttk.Frame(f)
        bf.grid(row=3, column=0, columnspan=5, sticky="w", padx=5, pady=(3, 6))
        self.rec_btn = ttk.Button(bf, text="● Start recording", command=self.toggle_record,
                                  width=20, style="Rec.TButton")
        self.rec_btn.pack(side="left")
        ttk.Button(bf, text="Snapshot", command=self.snapshot).pack(side="left", padx=6)
        self.rec_status_var = tk.StringVar(value="Idle")
        self.rec_status_lbl = ttk.Label(bf, textvariable=self.rec_status_var)
        self.rec_status_lbl.pack(side="left", padx=10)

    def _browse(self):
        d = filedialog.askdirectory(initialdir=self.folder_var.get() or os.getcwd())
        if d:
            self.folder_var.set(d)
            self.controller.set_folder(d)

    def toggle_record(self):
        if self.controller.recording:
            self.controller.stop()
        else:
            self.controller.set_folder(self.folder_var.get())
            self.controller.start(self.name_var.get())

    def snapshot(self):
        self.controller.set_folder(self.folder_var.get())
        self.controller.snapshot(self.name_var.get())

    # -- TCP server bar ------------------------------------------------------
    def _build_server_bar(self, host, port):
        f = ttk.LabelFrame(self, text="Remote control (camera.py protocol: SETFOLDER / "
                                      "RECORDSTART / RECORDSTOP / SNAPSHOT)")
        f.grid(row=1, column=0, sticky="ew", padx=10, pady=4)
        ttk.Label(f, text="Host:").pack(side="left", padx=(5, 2), pady=4)
        self.host_var = tk.StringVar(value=host)
        ttk.Entry(f, textvariable=self.host_var, width=14).pack(side="left")
        ttk.Label(f, text="Port:").pack(side="left", padx=(10, 2))
        self.port_var = tk.StringVar(value=str(port))
        ttk.Entry(f, textvariable=self.port_var, width=7).pack(side="left")
        self.server_btn = ttk.Button(f, text="Start server", command=self.toggle_server)
        self.server_btn.pack(side="left", padx=8)
        self.server_var = tk.StringVar(value="stopped")
        ttk.Label(f, textvariable=self.server_var).pack(side="left", padx=5)

    def toggle_server(self):
        if self.server is not None:
            self.server.stop()
            self.server = None
            self.server_btn.configure(text="Start server")
            self.server_var.set("stopped")
            log("TCP server stopped")
            return
        try:
            host, port = self.host_var.get().strip(), int(self.port_var.get())
            self.server = CommandServer(self.controller, host, port)
            self.server.start()
        except Exception as e:
            self.server = None
            log(f"TCP server could not start on {self.host_var.get()}:{self.port_var.get()}: {e}"
                "  (is FlyCapture2Natan.exe still running on that port? Close it or "
                "choose another port)")
            self.server_var.set("not running (see log)")
            return
        self.server_btn.configure(text="Stop server")
        hint = "camera.Camera(fold) works unchanged" if port == 5000 else \
            f"in your script: camera.Camera(fold, PORT={port})"
        self.server_var.set(f"listening - {hint}")
        log(f"TCP server listening on {host}:{port}")

    # -- log -----------------------------------------------------------------
    def _build_log(self):
        f = ttk.LabelFrame(self, text="Log")
        f.grid(row=2, column=0, sticky="ew", padx=10, pady=(4, 10))
        self.log_text = tk.Text(f, height=4, state="disabled", wrap="none")
        sb = ttk.Scrollbar(f, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.pack(side="left", fill="both", expand=True, padx=(5, 0), pady=5)
        sb.pack(side="right", fill="y", pady=5)

    def _drain_log(self):
        lines = []
        with contextlib.suppress(queue.Empty):
            while True:
                lines.append(LOG_QUEUE.get_nowait())
        if lines:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", "\n".join(lines) + "\n")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

    # -- camera scan -------------------------------------------------------
    def scan_cameras(self):
        try:
            self.available = self.system.scan()
        except Exception as e:
            log(f"Camera scan failed: {e}")
            return
        for p in self.panels:
            p.set_choices(self.available)
        log(f"Found {len(self.available)} camera(s): " +
            ", ".join(f"{c['model']} ({c['serial']})" for c in self.available))

    # -- periodic GUI update -----------------------------------------------
    def _tick(self):
        t_start = time.perf_counter()
        self._drain_log()
        for p in self.panels:
            try:
                p.refresh()
            except Exception as e:
                log(f"display error: {e}")
        try:
            self.exp_tab.refresh()
        except Exception as e:
            log(f"experiment tab error: {e}")
        # pull slider values from the cameras ~2x per second (auto modes,
        # changes made in "All parameters...", limits that moved)
        self._sync_counter += 1
        if self._sync_counter * GUI_PERIOD_MS >= 500:
            self._sync_counter = 0
            for p in self.panels:
                if p.slot.connected:
                    try:
                        p.sync_controls()
                    except Exception as e:
                        log(f"settings sync error: {e}")
        c = self.controller
        if c.folder_version != self._folder_seen:
            self._folder_seen = c.folder_version
            self.folder_var.set(c.folder)
        if c.recording:
            self.rec_btn.configure(text="■ Stop recording")
            self.rec_status_var.set(f"● REC  {time.time() - c.rec_t0:7.1f} s   {c.rec_name}")
            self.rec_status_lbl.configure(foreground=ui_color("red"))
        else:
            self.rec_btn.configure(text="● Start recording")
            backlog = c.backlog()
            self.rec_status_var.set(f"Finishing writes... {backlog} frames queued"
                                    if backlog else "Idle")
            self.rec_status_lbl.configure(foreground=ui_color("black"))
        # adaptive refresh: if drawing (big / pop-out views) takes long, wait
        # longer so mouse, sliders and buttons stay responsive
        spent = (time.perf_counter() - t_start) * 1000
        self.after(int(max(GUI_PERIOD_MS - spent, 0.6 * spent, 10)), self._tick)

    def _on_close(self):
        with contextlib.suppress(Exception):
            self.exp_tab.shutdown()     # aborts a running measurement, blocks the laser
        self.controller.stop()
        if self.controller.backlog():
            log("Waiting for recordings to finish writing...")
            self._drain_log()
            self.update()
        self.controller.wait_writers(timeout=60)
        if self.server is not None:
            self.server.stop()
        for p in self.panels:
            if p.browser is not None:
                p.browser.close()
            with contextlib.suppress(Exception):
                p.slot.disconnect()
        self.system.release()
        self.destroy()


def main():
    ap = argparse.ArgumentParser(description="Dual FLIR camera recorder")
    ap.add_argument("--host", default=DEFAULT_HOST,
                    help="interface for the command server (0.0.0.0 = any)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args()
    App(args.host, args.port).mainloop()


if __name__ == "__main__":
    main()
