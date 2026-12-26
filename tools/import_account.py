"""Import an existing WorkBuddy `.info` credential file into the account vault.

Used for recovery/migration: e.g. restore an old account whose credential file was backed up
or snapshotted elsewhere, so it can be applied to an instance from the manager ("切换账号…").

Usage:
    python tools/import_account.py --brand ai --auth <path-to-workbuddy-desktop-ai.info> \
        [--snapshot <account-snapshot.json>] [--nickname <nickname>] [--uid <expected-uid>]

Then:
    python app_src/main.py --accounts
    python app_src/main.py --switch-account ai-main <uid>
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app_src"))

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

from wbms.accounts import AccountError, import_account  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Import a WorkBuddy credential (.info) into the account vault")
    ap.add_argument("--brand", required=True, choices=["cn", "ai"])
    ap.add_argument("--auth", required=True, help="path to <authId>.info")
    ap.add_argument("--snapshot", help="optional path to account-snapshot.json")
    ap.add_argument("--nickname", default="", help="display nickname when no snapshot is available")
    ap.add_argument("--uid", default="", help="expected uid (sanity check)")
    args = ap.parse_args()
    if not os.path.isfile(args.auth):
        print("credential file not found:", args.auth)
        return 2
    try:
        meta = import_account(
            args.brand,
            args.uid,
            args.auth,
            snapshot_path=args.snapshot,
            nickname=args.nickname,
            log=lambda lv, m: print(f"[{lv}] {m}"),
        )
    except AccountError as e:
        print("import failed:", e)
        return 1
    print(f"OK: {meta['brand']} / {meta['uid']} / {meta['nickname'] or '(未命名)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
