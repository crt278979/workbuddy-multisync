"""Create Windows .lnk shortcuts with custom icons via ctypes IShellLinkW + IPersistFile."""
import ctypes
import os
import sys
from ctypes import wintypes


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def __init__(self, s: str):
        s = s.strip("{}")
        a, b, c, d, e = s.split("-")
        self.Data1 = int(a, 16)
        self.Data2 = int(b, 16)
        self.Data3 = int(c, 16)
        tail = bytes.fromhex(d + e)
        for i in range(8):
            self.Data4[i] = tail[i]


CLSID_ShellLink = GUID("00021401-0000-0000-C000-000000000046")
IID_IShellLinkW = GUID("000214F9-0000-0000-C000-000000000046")
IID_IPersistFile = GUID("0000010b-0000-0000-C000-000000000046")

ole32 = ctypes.windll.ole32
ole32.CoInitialize(None)


def _vcall(ptr, index, restype, argtypes, *args):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[index])
    return fn(ptr, *args)


def create_shortcut(lnk_path: str, target: str, args: str = "", icon: str = "", workdir: str = "", desc: str = "") -> bool:
    p_sl = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(ctypes.byref(CLSID_ShellLink), None, 1, ctypes.byref(IID_IShellLinkW), ctypes.byref(p_sl))
    if hr != 0 or not p_sl.value:
        print(f"CoCreateInstance failed hr=0x{hr & 0xFFFFFFFF:08x}")
        return False
    try:
        # IShellLinkW::SetPath (vtable index 20)
        hr = _vcall(p_sl, 20, ctypes.c_long, [wintypes.LPCWSTR], target)
        if hr != 0:
            print("SetPath failed", hr)
        if desc:
            _vcall(p_sl, 7, ctypes.c_long, [wintypes.LPCWSTR], desc)
        if workdir:
            _vcall(p_sl, 9, ctypes.c_long, [wintypes.LPCWSTR], workdir)
        if args:
            _vcall(p_sl, 11, ctypes.c_long, [wintypes.LPCWSTR], args)
        if icon:
            _vcall(p_sl, 17, ctypes.c_long, [wintypes.LPCWSTR, ctypes.c_int], icon, 0)
        # QueryInterface for IPersistFile (vtable index 0)
        p_pf = ctypes.c_void_p()
        hr = _vcall(p_sl, 0, ctypes.c_long, [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(IID_IPersistFile), ctypes.byref(p_pf))
        if hr != 0 or not p_pf.value:
            print("QI IPersistFile failed", hr)
            return False
        try:
            os.makedirs(os.path.dirname(lnk_path), exist_ok=True)
            # IPersistFile::Save (vtable index 6): HRESULT Save(LPCOLESTR, BOOL)
            hr = _vcall(p_pf, 6, ctypes.c_long, [wintypes.LPCWSTR, wintypes.BOOL], lnk_path, True)
            if hr != 0:
                print(f"IPersistFile::Save failed hr=0x{hr & 0xFFFFFFFF:08x} path={lnk_path}")
                return False
            return True
        finally:
            _vcall(p_pf, 2, wintypes.ULONG, [])  # Release
    finally:
        _vcall(p_sl, 2, wintypes.ULONG, [])  # Release


if __name__ == "__main__":
    # Test mode: create a test shortcut in temp
    import tempfile

    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tdir = tempfile.mkdtemp(prefix="wbms_lnk_test_")
    lnk = os.path.join(tdir, "test.lnk")
    ok = create_shortcut(
        lnk,
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "notepad.exe"),
        args="",
        icon=os.path.join(ROOT, "assets", "clone_cn.ico"),
        workdir=tdir,
        desc="test shortcut",
    )
    print("created:", ok, os.path.exists(lnk), os.path.getsize(lnk) if os.path.exists(lnk) else 0)
