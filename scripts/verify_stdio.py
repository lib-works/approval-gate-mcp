"""approval-gate-mcp を実際の MCP クライアント(公式 Python SDK)から stdio で起動し、
ツール一覧の取得と「全ツール」の呼び出しが通るかを判定する確認スクリプト。

  .venv\\Scripts\\python scripts\\verify_stdio.py

確認内容:
  1. ツール一覧が5つ(request/check/consume/report/list)で、承認系ツール(approve 等)が公開されていないこと
  2. 依頼 → 人がCLIで承認 → check → consume → report_outcome → list_requests の正常系
  3. 却下された依頼は consume できない / 承認後に内容をすり替えると consume できない / 2回目の consume は失敗
  4. 監査ログ(audit.jsonl)に各イベントが残ること
データは一時フォルダに作る(ユーザーの ~/.approval-gate には触らない)。
1件でも失敗すると終了コード 1。
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters

EXPECTED = {"request_approval", "check_approval", "consume_approval", "report_outcome", "list_requests"}
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, info: str = "") -> None:
    results.append((name, ok, info))
    print(f"[{'OK' if ok else 'NG'}] {name}" + (f"  … {info}" if info else ""))


def cli(d: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "approval_gate_mcp.cli", "--dir", d, "--by", "verify", *args],
                          capture_output=True, text=True, encoding="utf-8")


async def main() -> int:
    with tempfile.TemporaryDirectory() as d:
        params = StdioServerParameters(command=sys.executable, args=["-m", "approval_gate_mcp"],
                                       env={"APPROVAL_GATE_DIR": d, "APPROVAL_GATE_WAIT_SECONDS": "0"})
        async with Client(params) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            check("ツール一覧が5つ", names == EXPECTED, str(sorted(names)))
            check("承認・却下ツールは公開されていない",
                  not any(k in n for n in names for k in ("approve", "reject", "decide")))

            details = {"subject": "12月分請求書", "amount_jpy": 55000}
            args = {"action": "send_email", "target": "client@example.com", "details": details}

            r = await c.call_tool("request_approval", {**args, "wait_seconds": 0})
            s = r.structured_content or {}
            rid = s.get("id")
            check("request_approval", not r.is_error and s.get("status") == "pending", f"id={rid}")

            r = await c.call_tool("consume_approval", {"id": rid, **args})
            check("未承認(pending)の consume は失敗", r.is_error)

            p = cli(d, "approve", rid)
            check("CLIで承認", p.returncode == 0, p.stdout.strip() or p.stderr.strip())

            r = await c.call_tool("check_approval", {"id": rid, "wait_seconds": 3})
            check("check_approval", not r.is_error and (r.structured_content or {}).get("status") == "approved")

            r = await c.call_tool("consume_approval", {"id": rid, **args, "details": {**details, "amount_jpy": 550000}})
            check("承認後に金額をすり替えた consume は失敗", r.is_error)

            r = await c.call_tool("consume_approval", {"id": rid, **args})
            check("consume_approval(同じ内容)", not r.is_error and (r.structured_content or {}).get("status") == "consumed")

            r = await c.call_tool("consume_approval", {"id": rid, **args})
            check("2回目の consume は失敗", r.is_error)

            r = await c.call_tool("report_outcome", {"id": rid, "success": True, "note": "verify"})
            check("report_outcome", not r.is_error)

            # 却下の流れ
            r2 = (await c.call_tool("request_approval", {"action": "delete_file", "target": "C:/tmp/x.txt",
                                                         "wait_seconds": 0})).structured_content
            p = cli(d, "reject", r2["id"], "-r", "確認用")
            r = await c.call_tool("check_approval", {"id": r2["id"]})
            check("CLIで却下 → rejected", p.returncode == 0 and (r.structured_content or {}).get("status") == "rejected")
            r = await c.call_tool("consume_approval", {"id": r2["id"], "action": "delete_file", "target": "C:/tmp/x.txt"})
            check("却下された依頼の consume は失敗", r.is_error)

            r = await c.call_tool("request_approval", {**args, "risk": "extreme", "wait_seconds": 0})
            check("不正な risk はエラー", r.is_error)

            r = await c.call_tool("list_requests", {})
            reqs = (r.structured_content or {}).get("requests", [])
            check("list_requests", not r.is_error and len(reqs) == 2, f"{len(reqs)}件")

        events = [json.loads(x)["event"] for x in (Path(d) / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
        need = {"requested", "approved", "rejected", "consumed", "consume_denied", "outcome"}
        check("監査ログに全イベントが残る", need <= set(events), ",".join(events))

    ng = [n for n, ok, _ in results if not ok]
    print(f"\n結果: {len(results) - len(ng)}/{len(results)} 通過" + (f"  失敗: {ng}" if ng else ""))
    return 1 if ng else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(asyncio.run(main()))
