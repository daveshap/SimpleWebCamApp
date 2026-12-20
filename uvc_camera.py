#!/usr/bin/env python3
"""
Native Win32 UVC Camera Control & USB SuperSpeed Probe
------------------------------------------------------
Zero-dependency pure-Python `ctypes` Win32 module providing:
  1. DirectShow UVC hardware property control (`IAMCameraControl` &
     `IAMVideoProcAmp`) for live Manual/Auto Focus, Exposure, and Sharpness
     adjustment — works even while FFmpeg is streaming live preview.
  2. Real Windows USB Hub speed interrogation
     (`IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX` + `EX_V2`) to detect
     whether a USB camera is running at USB 3.0/3.2 SuperSpeed (5/10 Gbps)
     vs downgraded to USB 2.0 HighSpeed (480 Mbps).
"""

from __future__ import annotations

import ctypes
import re
import struct
import sys
import threading
from dataclasses import dataclass

IS_WIN32 = (sys.platform == "win32")

CAM_PROP_PAN = 0
CAM_PROP_TILT = 1
CAM_PROP_ROLL = 2
CAM_PROP_ZOOM = 3
CAM_PROP_EXPOSURE = 4
CAM_PROP_IRIS = 5
CAM_PROP_FOCUS = 6

VID_PROP_BRIGHTNESS = 0
VID_PROP_CONTRAST = 1
VID_PROP_HUE = 2
VID_PROP_SATURATION = 3
VID_PROP_SHARPNESS = 4
VID_PROP_GAMMA = 5
VID_PROP_WHITEBALANCE = 7
VID_PROP_BACKLIGHT = 8
VID_PROP_GAIN = 9

UVC_FLAGS_AUTO = 0x0001
UVC_FLAGS_MANUAL = 0x0002


@dataclass(frozen=True)
class UvcPropertyState:
    supported: bool = False
    value: int = 0
    is_auto: bool = True
    min_val: int = 0
    max_val: int = 100
    step: int = 1
    default: int = 0
    caps_flags: int = 0


@dataclass(frozen=True)
class UsbSpeedInfo:
    found: bool = False
    vid: int = 0
    pid: int = 0
    port: int = 0
    is_usb3: bool = False
    speed_label: str = "Unknown"
    detail: str = ""


if IS_WIN32:
    from ctypes import wintypes

    COINIT_MULTITHREADED = 0x0
    CLSCTX_INPROC_SERVER = 0x1
    VT_BSTR = 8

    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x1
    FILE_SHARE_WRITE = 0x2
    OPEN_EXISTING = 3
    DIGCF_PRESENT = 0x02
    DIGCF_DEVICEINTERFACE = 0x10

    IOCTL_USB_GET_NODE_INFORMATION = 0x00220408
    IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX = 0x00220448
    IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX_V2 = 0x0022045C

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_uint8 * 8),
        ]

        @classmethod
        def from_str(cls, s: str) -> "GUID":
            s = s.strip("{}").replace("-", "")
            d1 = int(s[0:8], 16)
            d2 = int(s[8:12], 16)
            d3 = int(s[12:16], 16)
            d4 = (ctypes.c_uint8 * 8)(*[int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
            return cls(d1, d2, d3, d4)

    class VARIANT(ctypes.Structure):
        _fields_ = [
            ("vt", ctypes.c_uint16),
            ("wReserved1", ctypes.c_uint16),
            ("wReserved2", ctypes.c_uint16),
            ("wReserved3", ctypes.c_uint16),
            ("val1", ctypes.c_size_t),
            ("val2", ctypes.c_size_t),
        ]

    class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("InterfaceClassGuid", GUID),
            ("Flags", wintypes.DWORD),
            ("Reserved", ctypes.c_void_p),
        ]

    GUID_DEVINTERFACE_USB_HUB = GUID.from_str("{f18a0e88-c30c-11d0-8815-00a0c906bed8}")
    CLSID_SystemDeviceEnum = GUID.from_str("{62BE5D10-60EB-11d0-BD3B-00A0C911CE86}")
    CLSID_VideoInputDeviceCategory = GUID.from_str("{860BB310-5D01-11d0-BD3B-00A0C911CE86}")
    IID_ICreateDevEnum = GUID.from_str("{29840822-5B84-11D0-BD3B-00A0C911CE86}")
    IID_IPropertyBag = GUID.from_str("{55272A00-42CB-11CE-8135-00AA004BB851}")
    IID_IBaseFilter = GUID.from_str("{56a86895-0ad4-11ce-b03a-0020af0ba770}")
    IID_IAMCameraControl = GUID.from_str("{C6E13370-30AC-11d0-A18C-00A0C9118956}")
    IID_IAMVideoProcAmp = GUID.from_str("{C6E13360-30AC-11d0-A18C-00A0C9118956}")

    _ole32 = ctypes.WinDLL("ole32")
    _oleaut32 = ctypes.WinDLL("oleaut32")
    _kernel32 = ctypes.WinDLL("kernel32")
    _setupapi = ctypes.WinDLL("setupapi")

    _ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    _ole32.CoInitializeEx.restype = ctypes.c_long
    _ole32.CoUninitialize.argtypes = []
    _ole32.CoUninitialize.restype = None
    _ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    _ole32.CoCreateInstance.restype = ctypes.c_long

    _oleaut32.VariantClear.argtypes = [ctypes.POINTER(VARIANT)]
    _oleaut32.VariantClear.restype = ctypes.c_long

    _setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]
    _setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    _setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GUID),
        wintypes.DWORD, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
    ]
    _setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
    _setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    _setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
    _setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    _setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    _kernel32.DeviceIoControl.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    def _com_fn(obj_ptr: ctypes.c_void_p, slot: int, restype, *argtypes):
        vtable = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[slot])

    def _com_release(obj_ptr: ctypes.c_void_p | None) -> None:
        if obj_ptr and obj_ptr.value:
            try:
                _com_fn(obj_ptr, 2, ctypes.c_uint32)(obj_ptr)
            except Exception:
                pass


# ----------------------------------------------------------------------
# USB 2.0 / 3.0 / 3.2 Negotiated Speed Detection
# ----------------------------------------------------------------------
def parse_vid_pid_from_alt_name(alt_name: str) -> tuple[int, int] | None:
    """Extract `(vid, pid)` hex ints from a DirectShow `@device_pnp_...usb#vid_XXXX&pid_YYYY` string."""
    if not alt_name:
        return None
    m = re.search(r"vid_([0-9a-fA-F]{4})&pid_([0-9a-fA-F]{4})", alt_name)
    if not m:
        return None
    return int(m.group(1), 16), int(m.group(2), 16)


def probe_usb_speed_for_vid_pid(target_vid: int, target_pid: int) -> UsbSpeedInfo:
    """
    Interrogate all active Windows USB hubs via `IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX`
    and `EX_V2` to determine the exact negotiated bus speed of `(target_vid, target_pid)`.
    """
    if not IS_WIN32 or not target_vid or not target_pid:
        return UsbSpeedInfo(found=False)

    guid = GUID_DEVINTERFACE_USB_HUB
    hinfo = _setupapi.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
    )
    if not hinfo or hinfo == _INVALID_HANDLE:
        return UsbSpeedInfo(found=False)

    best: UsbSpeedInfo | None = None
    try:
        ifdata = SP_DEVICE_INTERFACE_DATA()
        ifdata.cbSize = ctypes.sizeof(ifdata)
        detail_cb = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
        idx = 0
        while _setupapi.SetupDiEnumDeviceInterfaces(hinfo, None, ctypes.byref(guid), idx, ctypes.byref(ifdata)):
            idx += 1
            req = wintypes.DWORD(0)
            _setupapi.SetupDiGetDeviceInterfaceDetailW(
                hinfo, ctypes.byref(ifdata), None, 0, ctypes.byref(req), None
            )
            if req.value < 8:
                continue
            buf = ctypes.create_string_buffer(req.value)
            struct.pack_into("<I", buf, 0, detail_cb)
            if not _setupapi.SetupDiGetDeviceInterfaceDetailW(
                hinfo, ctypes.byref(ifdata), buf, req.value, None, None
            ):
                continue
            hub_path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            h_hub = _kernel32.CreateFileW(
                hub_path, GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None
            )
            if not h_hub or h_hub == _INVALID_HANDLE:
                continue
            try:
                ni = ctypes.create_string_buffer(76)
                ret = wintypes.DWORD(0)
                nports = 32
                if _kernel32.DeviceIoControl(
                    h_hub, IOCTL_USB_GET_NODE_INFORMATION, ni, 76, ni, 76, ctypes.byref(ret), None
                ):
                    nports = max(1, min(64, int(ni.raw[6])))

                cb = ctypes.create_string_buffer(4096)
                v2 = ctypes.create_string_buffer(16)
                for port in range(1, nports + 1):
                    ctypes.memset(cb, 0, 64)
                    struct.pack_into("<I", cb, 0, port)
                    if not _kernel32.DeviceIoControl(
                        h_hub,
                        IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX,
                        cb, 4096, cb, 4096,
                        ctypes.byref(ret), None,
                    ):
                        continue
                    vid, pid = struct.unpack_from("<HH", cb.raw, 12)
                    if vid != target_vid or pid != target_pid:
                        continue

                    spd = int(cb.raw[23])
                    struct.pack_into("<IIII", v2, 0, port, 16, 7, 0)
                    ok2 = bool(
                        _kernel32.DeviceIoControl(
                            h_hub,
                            IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX_V2,
                            v2, 16, v2, 16,
                            ctypes.byref(ret), None,
                        )
                    )
                    v2_flags = struct.unpack_from("<I", v2.raw, 12)[0] if ok2 else 0

                    if (v2_flags & 0x4) != 0:
                        info = UsbSpeedInfo(
                            found=True, vid=vid, pid=pid, port=port, is_usb3=True,
                            speed_label="USB 3.2 SuperSpeed+ (10 Gbps)",
                            detail=f"Port {port}",
                        )
                    elif (v2_flags & 0x1) != 0 or spd >= 3:
                        info = UsbSpeedInfo(
                            found=True, vid=vid, pid=pid, port=port, is_usb3=True,
                            speed_label="USB 3.0 SuperSpeed (5 Gbps)",
                            detail=f"Port {port}",
                        )
                    elif spd == 2:
                        info = UsbSpeedInfo(
                            found=True, vid=vid, pid=pid, port=port, is_usb3=False,
                            speed_label="USB 2.0 HighSpeed (480 Mbps)",
                            detail=f"Port {port} — 4K/Uncompressed locked",
                        )
                    elif spd == 1:
                        info = UsbSpeedInfo(
                            found=True, vid=vid, pid=pid, port=port, is_usb3=False,
                            speed_label="USB 1.1 FullSpeed (12 Mbps)",
                            detail=f"Port {port}",
                        )
                    else:
                        info = UsbSpeedInfo(
                            found=True, vid=vid, pid=pid, port=port, is_usb3=False,
                            speed_label="USB LowSpeed",
                            detail=f"Port {port}",
                        )
                    # Prefer SuperSpeed match if duplicate/companion port exists
                    if best is None or (info.is_usb3 and not best.is_usb3):
                        best = info
            finally:
                _kernel32.CloseHandle(h_hub)
    finally:
        _setupapi.SetupDiDestroyDeviceInfoList(hinfo)

    return best if best is not None else UsbSpeedInfo(found=False)


def probe_usb_speed_from_alt_name(alt_name: str) -> UsbSpeedInfo:
    vp = parse_vid_pid_from_alt_name(alt_name)
    if not vp:
        return UsbSpeedInfo(found=False)
    return probe_usb_speed_for_vid_pid(vp[0], vp[1])


# ----------------------------------------------------------------------
# DirectShow UVC Hardware Control (IAMCameraControl / IAMVideoProcAmp)
# ----------------------------------------------------------------------
class _UvcHelper:
    """Internal COM runner executed on a clean MTA worker call."""

    @staticmethod
    def _bind_camera_filter(cam_friendly_name: str) -> ctypes.c_void_p | None:
        dev_enum = ctypes.c_void_p()
        enum_mon = ctypes.c_void_p()
        try:
            hr = _ole32.CoCreateInstance(
                ctypes.byref(CLSID_SystemDeviceEnum),
                None,
                CLSCTX_INPROC_SERVER,
                ctypes.byref(IID_ICreateDevEnum),
                ctypes.byref(dev_enum),
            )
            if hr != 0 or not dev_enum.value:
                return None

            create_enum = _com_fn(
                dev_enum, 3, ctypes.c_long,
                ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD,
            )
            hr = create_enum(
                dev_enum, ctypes.byref(CLSID_VideoInputDeviceCategory), ctypes.byref(enum_mon), 0
            )
            if hr != 0 or not enum_mon.value:
                return None

            mon_next = _com_fn(
                enum_mon, 3, ctypes.c_long,
                wintypes.ULONG, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG),
            )
            target_low = cam_friendly_name.strip().lower()
            mon_ptr = ctypes.c_void_p()
            fetched = wintypes.ULONG(0)

            while mon_next(enum_mon, 1, ctypes.byref(mon_ptr), ctypes.byref(fetched)) == 0 and fetched.value == 1:
                bag_ptr = ctypes.c_void_p()
                matched = False
                try:
                    bind_storage = _com_fn(
                        mon_ptr, 9, ctypes.c_long,
                        ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
                    )
                    if (
                        bind_storage(mon_ptr, None, None, ctypes.byref(IID_IPropertyBag), ctypes.byref(bag_ptr)) == 0
                        and bag_ptr.value
                    ):
                        bag_read = _com_fn(
                            bag_ptr, 3, ctypes.c_long,
                            wintypes.LPCWSTR, ctypes.POINTER(VARIANT), ctypes.c_void_p,
                        )
                        var = VARIANT()
                        if bag_read(bag_ptr, "FriendlyName", ctypes.byref(var), None) == 0:
                            if var.vt == VT_BSTR and var.val1:
                                name = ctypes.wstring_at(var.val1).strip()
                                if name == cam_friendly_name or name.lower() == target_low:
                                    matched = True
                            _oleaut32.VariantClear(ctypes.byref(var))
                finally:
                    _com_release(bag_ptr)

                if matched:
                    filt_ptr = ctypes.c_void_p()
                    bind_obj = _com_fn(
                        mon_ptr, 8, ctypes.c_long,
                        ctypes.c_void_p, ctypes.c_void_p,
                        ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p),
                    )
                    hr_b = bind_obj(mon_ptr, None, None, ctypes.byref(IID_IBaseFilter), ctypes.byref(filt_ptr))
                    _com_release(mon_ptr)
                    if hr_b == 0 and filt_ptr.value:
                        return filt_ptr
                    return None

                _com_release(mon_ptr)
                mon_ptr = ctypes.c_void_p()
            return None
        finally:
            _com_release(enum_mon)
            _com_release(dev_enum)

    @staticmethod
    def _query_interface(filt_ptr: ctypes.c_void_p, iid: GUID) -> ctypes.c_void_p | None:
        qi = _com_fn(filt_ptr, 0, ctypes.c_long, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
        out = ctypes.c_void_p()
        if qi(filt_ptr, ctypes.byref(iid), ctypes.byref(out)) == 0 and out.value:
            return out
        return None


def _run_mta(fn):
    """Execute `fn()` on a clean MTA thread to avoid Tkinter STA/COM collisions."""
    if not IS_WIN32:
        return None
    box: dict[str, object] = {}

    def runner() -> None:
        hr_co = _ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        need_uninit = hr_co in (0, 1)
        try:
            box["res"] = fn()
        except Exception as exc:
            box["err"] = exc
        finally:
            if need_uninit:
                _ole32.CoUninitialize()

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout=3.0)
    return box.get("res")


def get_uvc_camera_property(cam_friendly_name: str, prop_id: int, is_video_proc: bool = False) -> UvcPropertyState:
    """Read a UVC property (`IAMCameraControl` or `IAMVideoProcAmp`) from the camera."""
    if not IS_WIN32 or not cam_friendly_name:
        return UvcPropertyState(supported=False)

    def _work() -> UvcPropertyState:
        filt = _UvcHelper._bind_camera_filter(cam_friendly_name)
        if not filt:
            return UvcPropertyState(supported=False)
        iface = None
        try:
            iid = IID_IAMVideoProcAmp if is_video_proc else IID_IAMCameraControl
            iface = _UvcHelper._query_interface(filt, iid)
            if not iface:
                return UvcPropertyState(supported=False)
            get_range = _com_fn(
                iface, 3, ctypes.c_long,
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_long),
                ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_long),
                ctypes.POINTER(ctypes.c_long),
            )
            get_val = _com_fn(
                iface, 5, ctypes.c_long,
                ctypes.c_long, ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_long),
            )
            mn = ctypes.c_long(0)
            mx = ctypes.c_long(0)
            st = ctypes.c_long(1)
            df = ctypes.c_long(0)
            cf = ctypes.c_long(0)
            val = ctypes.c_long(0)
            fl = ctypes.c_long(0)
            if get_range(iface, prop_id, ctypes.byref(mn), ctypes.byref(mx), ctypes.byref(st), ctypes.byref(df), ctypes.byref(cf)) != 0:
                return UvcPropertyState(supported=False)
            if get_val(iface, prop_id, ctypes.byref(val), ctypes.byref(fl)) != 0:
                return UvcPropertyState(supported=False)
            return UvcPropertyState(
                supported=True,
                value=int(val.value),
                is_auto=bool(fl.value & UVC_FLAGS_AUTO),
                min_val=int(mn.value),
                max_val=int(mx.value),
                step=max(1, int(st.value)),
                default=int(df.value),
                caps_flags=int(cf.value),
            )
        finally:
            _com_release(iface)
            _com_release(filt)

    res = _run_mta(_work)
    return res if isinstance(res, UvcPropertyState) else UvcPropertyState(supported=False)


def set_uvc_camera_property(
    cam_friendly_name: str,
    prop_id: int,
    value: int,
    auto: bool = False,
    is_video_proc: bool = False,
) -> bool:
    """Write a UVC property (`IAMCameraControl` or `IAMVideoProcAmp`) live to the camera."""
    if not IS_WIN32 or not cam_friendly_name:
        return False

    def _work() -> bool:
        filt = _UvcHelper._bind_camera_filter(cam_friendly_name)
        if not filt:
            return False
        iface = None
        try:
            iid = IID_IAMVideoProcAmp if is_video_proc else IID_IAMCameraControl
            iface = _UvcHelper._query_interface(filt, iid)
            if not iface:
                return False
            set_val = _com_fn(iface, 4, ctypes.c_long, ctypes.c_long, ctypes.c_long, ctypes.c_long)
            flags = UVC_FLAGS_AUTO if auto else UVC_FLAGS_MANUAL
            return set_val(iface, int(prop_id), int(value), int(flags)) == 0
        finally:
            _com_release(iface)
            _com_release(filt)

    return bool(_run_mta(_work))


def get_camera_focus(cam_friendly_name: str) -> UvcPropertyState:
    return get_uvc_camera_property(cam_friendly_name, CAM_PROP_FOCUS, is_video_proc=False)


def set_camera_focus(cam_friendly_name: str, value: int, auto: bool = False) -> bool:
    return set_uvc_camera_property(cam_friendly_name, CAM_PROP_FOCUS, value, auto=auto, is_video_proc=False)


def get_camera_sharpness(cam_friendly_name: str) -> UvcPropertyState:
    return get_uvc_camera_property(cam_friendly_name, VID_PROP_SHARPNESS, is_video_proc=True)


def set_camera_sharpness(cam_friendly_name: str, value: int) -> bool:
    return set_uvc_camera_property(cam_friendly_name, VID_PROP_SHARPNESS, value, auto=False, is_video_proc=True)
