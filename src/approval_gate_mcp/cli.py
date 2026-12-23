"""人間が承認・却下するためのCLI。

  approval-gate list [--all]            承認待ち(--all で全件)を表示
  approval-gate show <id>               詳細を表示
  approval-gate approve <id> [-r 理由]  承認
  approval-gate reject <id> -r 理由     却下
  approval-gate review                  承認待ちを1件ずつ表示して y/n/s(スキップ) で判断
  approval-gate log [-n 20]             監査ログの末尾を表示

保存先は環境変数 APPROVAL_GATE_DIR(MCPサーバーと同じ値にすること)か --dir。
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from .store import PENDING, GateError, Store


def _fmt(rec: dict) -> str:
    details = rec.get("details")
    if not isinstance(details, str):
        details = json.dumps(details, ensure_ascii=False, indent=2)
    return (
        f"ID      : {rec['id']}\n"
        f"状態    : {rec['status']}\n"
        f"操作    : {rec['action']}\n"
        f"対象    : {rec['target']}\n"
        f"リスク  : {rec['risk']}\n"
        f"依頼日時: {rec['created_at']}(期限 {rec['expires_at']})\n"
        f"内容    :\n{details}\n"
        + (f"判断    : {rec['decided_by']} {rec['decided_at']} 理由: {rec['reason']}\n" if rec.get("decided_at") else "")
    )


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windowsのコンソールで日本語が化けないように
    p = argparse.ArgumentParser(prog="approval-gate", description="approval-gate-mcp の承認CLI")
    p.add_argument("--dir", default=os.environ.get("APPROVAL_GATE_DIR") or str(Path.home() / ".approval-gate"))
    p.add_argument("--by", default=getpass.getuser(), help="判断者名(監査ログに残る)")
    sub = p.add_subparsers(dest="cmd", required=True)
    lp = sub.add_parser("list")
    lp.add_argument("--all", action="store_true")
    sp = sub.add_parser("show")
    sp.add_argument("id")
    ap = sub.add_parser("approve")
    ap.add_argument("id")
    ap.add_argument("-r", "--reason", default=None)
    rp = sub.add_parser("reject")
    rp.add_argument("id")
    rp.add_argument("-r", "--reason", required=True)
    sub.add_parser("review")
    gp = sub.add_parser("log")
    gp.add_argument("-n", type=int, default=20)
    a = p.parse_args(argv)

    store = Store(Path(a.dir))
    try:
        if a.cmd == "list":
            recs = store.list(None if a.all else PENDING)
            if not recs:
                print("承認待ちはありません。" if not a.all else "依頼はありません。")
            for r in recs:
                print(f"{r['id']}  [{r['status']}]  {r['action']} → {r['target']}")
        elif a.cmd == "show":
            print(_fmt(store.get(a.id)))
        elif a.cmd == "approve":
            r = store.decide(a.id, True, a.by, a.reason)
            print(f"承認しました: {r['id']}")
        elif a.cmd == "reject":
            r = store.decide(a.id, False, a.by, a.reason)
            print(f"却下しました: {r['id']}")
        elif a.cmd == "review":
            pending = store.list(PENDING)
            if not pending:
                print("承認待ちはありません。")
            for r in pending:
                print("-" * 60)
                print(_fmt(r))
                ans = input("承認しますか? [y=承認 / n=却下 / s=スキップ] ").strip().lower()
                if ans == "y":
                    store.decide(r["id"], True, a.by, None)
                    print("→ 承認")
                elif ans == "n":
                    reason = input("却下理由: ").strip() or "(理由なし)"
                    store.decide(r["id"], False, a.by, reason)
                    print("→ 却下")
                else:
                    print("→ スキップ")
        elif a.cmd == "log":
            if store.audit_path.exists():
                lines = store.audit_path.read_text(encoding="utf-8").splitlines()[-a.n:]
                print("\n".join(lines))
    except GateError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
