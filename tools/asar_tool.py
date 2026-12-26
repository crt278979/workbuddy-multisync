"""Minimal read-only asar extractor/searcher (no npm needed)."""
import json
import os
import struct
import sys


class Asar:
    def __init__(self, path):
        self.path = path
        self.fp = open(path, "rb")
        hdr = self.fp.read(16)
        _, header_block_size, _, str_len = struct.unpack("<IIII", hdr)
        raw = self.fp.read(str_len)
        self.header = json.loads(raw.decode("utf-8"))
        self.data_base = 8 + header_block_size

    def walk(self, prefix=""):
        out = []

        def rec(node, p):
            for name, meta in node.get("files", {}).items():
                full = f"{p}/{name}" if p else name
                if "files" in meta:
                    rec(meta, full)
                else:
                    out.append((full, meta))

        rec(self.header, prefix)
        return out

    def find(self, needle):
        needle = needle.lower().replace("\\", "/")
        return [(p, m) for p, m in self.walk() if needle in p.lower()]

    def read(self, rel_path):
        rel_path = rel_path.replace("\\", "/").lstrip("/")
        node = self.header
        parts = rel_path.split("/")
        for part in parts[:-1]:
            node = node["files"][part]
        meta = node["files"][parts[-1]]
        if meta.get("unpacked"):
            unpack_dir = self.path + ".unpacked"
            with open(os.path.join(unpack_dir, rel_path.replace("/", os.sep)), "rb") as f:
                return f.read()
        self.fp.seek(self.data_base + int(meta.get("offset", 0)))
        return self.fp.read(meta["size"])

    def grep(self, keyword, exts=(".js", ".json"), max_hits=30):
        kb = keyword.encode("utf-8") if isinstance(keyword, str) else keyword
        hits = []
        for p, m in self.walk():
            if not p.endswith(exts) or m.get("size", 0) > 30 * 1024 * 1024:
                continue
            try:
                content = self.read(p)
            except Exception:
                continue
            if kb in content:
                hits.append((p, content.count(kb)))
                if len(hits) >= max_hits:
                    break
        return hits


if __name__ == "__main__":
    asar_path = sys.argv[1]
    cmd = sys.argv[2]
    a = Asar(asar_path)
    if cmd == "find":
        for p, m in a.find(sys.argv[3]):
            print(p, m.get("size"), "unpacked" if m.get("unpacked") else "")
    elif cmd == "grep":
        for p, c in a.grep(sys.argv[3]):
            print(p, c)
    elif cmd == "extract":
        # extract exact path or regex match to outdir
        outdir = sys.argv[4]
        target = sys.argv[3]
        matches = [p for p, _ in a.walk() if p == target]
        if not matches:
            import re
            rx = re.compile(target)
            matches = [p for p, _ in a.walk() if rx.search(p)]
        for p in matches:
            dst = os.path.join(outdir, p.replace("/", "__"))
            os.makedirs(outdir, exist_ok=True)
            with open(dst, "wb") as f:
                f.write(a.read(p))
            print("extracted", p, "->", dst)
