"""Research helper: locate the ACP / internal-agent HTTP routes inside an installed WorkBuddy build.

Usage (paths are auto-detected from the registry via wbms.profiles, or override with env):
    set WB_CN_DIR=D:\\workbuddy
    set WB_AI_DIR=D:\\workbuddy-ai\\WorkBuddyAI
    python tools/find_internal_agent.py
"""
import glob
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app_src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from asar_tool import Asar  # noqa: E402
from wbms.profiles import detect_ai_app_exe, detect_cn_exe  # noqa: E402


def _base_dirs():
    cn_exe = os.environ.get("WB_CN_DIR") or detect_cn_exe()
    ai_exe = os.environ.get("WB_AI_DIR") or detect_ai_app_exe()
    out = []
    for exe in (cn_exe, ai_exe):
        if not exe:
            continue
        # exe is either <base>/WorkBuddy.exe or <base>/versions/<ver>/WorkBuddy-app.exe
        d = os.path.dirname(exe)
        if os.path.basename(d).startswith("versions") or os.path.basename(os.path.dirname(d)) == "versions":
            out.append(d)
        else:
            for v in sorted(glob.glob(os.path.join(d, "versions", "*"))):
                out.append(v)
            out.append(d)
    return out


def main():
    bases = [b for b in _base_dirs() if os.path.isdir(b)]
    if not bases:
        print("No WorkBuddy installation found. Set WB_CN_DIR / WB_AI_DIR to the install root.")
        return 1
    for base in bases:
        asar = os.path.join(base, "resources", "app.asar")
        if not os.path.isfile(asar):
            continue
        a = Asar(asar)
        for p, _c in a.grep("internal/agent", exts=(".js", ".mjs", ".cjs"), max_hits=20):
            t = a.read(p).decode("utf-8", errors="replace")
            pos = 0
            shown = 0
            while shown < 3:
                i = t.find("internal/agent", pos)
                if i < 0:
                    break
                print("ASAR", p, ">>>", t[max(0, i - 250): i + 600].replace("\n", " "))
                pos = i + 15
                shown += 1

    roots = []
    for base in bases:
        roots += [
            os.path.join(base, "resources", "app.asar.unpacked", "node_modules", "@genie"),
            os.path.join(base, "resources", "app.asar.unpacked", "cli"),
        ]
    needle = "/internal/agent"
    for r in roots:
        if not os.path.isdir(r):
            continue
        for root, dirs, files in os.walk(r):
            if "vendor" in root.split(os.sep):
                continue
            for f in files:
                if not f.endswith((".js", ".mjs", ".cjs")):
                    continue
                p = os.path.join(root, f)
                try:
                    if os.path.getsize(p) > 40 * 1024 * 1024:
                        continue
                    t = open(p, encoding="utf-8", errors="ignore").read()
                except Exception:
                    continue
                idx = t.find(needle)
                while idx >= 0:
                    ctx = t[max(0, idx - 250): idx + 800].replace("\n", " ")
                    if "post(" in ctx or "router" in ctx or "route" in ctx or "register" in ctx or "case " in ctx:
                        print("UNPACKED", p, ">>>", ctx)
                        break
                    idx = t.find(needle, idx + len(needle))
    return 0


if __name__ == "__main__":
    sys.exit(main())
