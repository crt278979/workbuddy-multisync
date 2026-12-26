import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
from asar_tool import Asar

a = Asar(r"D:\workbuddy\resources\app.asar")

print("=== assertConversationWorkspaceUsable ===")
for p, _ in a.grep("assertConversationWorkspaceUsable", exts=(".js",), max_hits=5):
    t = a.read(p).decode("utf-8", errors="replace")
    i = t.find("function assertConversationWorkspaceUsable")
    if i < 0:
        i = t.find("assertConversationWorkspaceUsable")
    if i >= 0:
        print("FILE", p)
        print(t[max(0, i - 200): i + 3500])
        break

print("=== worker launch spec command (codebuddy-lite-wb / cli entry) ===")
for kw in ["codebuddy-lite-wb", "agent-cli", "cli-entry", "launchSpec"]:
    for p, _ in a.grep(kw, exts=(".js",), max_hits=15):
        if not p.startswith("main/"):
            continue
        t = a.read(p).decode("utf-8", errors="replace")
        i = t.find(kw)
        print("KW", kw, "in", p, ">>>", t[max(0, i - 300): i + 500].replace("\n", " "))
