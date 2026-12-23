"""approval-gate-mcp を(.venv の python.exe -m approval_gate_mcp で) stdio 起動し、公式SDKクライアントから
依頼 → (別プロセスで python -m approval_gate_mcp.cli approve) → 確認 → consume → 結果記録 までを通す動作確認。

  .venv\\Scripts\\python scripts\\smoke_client.py
データは一時フォルダに作る。
"""
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters



async def main() -> None:
    with tempfile.TemporaryDirectory() as d:
        params = StdioServerParameters(command=sys.executable, args=["-m", "approval_gate_mcp"],
                                       env={"APPROVAL_GATE_DIR": d, "APPROVAL_GATE_WAIT_SECONDS": "0"})
        details = {"subject": "12月分請求書", "amount_jpy": 55000}
        async with Client(params) as c:
            print("tools:", [t.name for t in (await c.list_tools()).tools])
            r = (await c.call_tool("request_approval", {"action": "send_email", "target": "client@example.com",
                                                        "details": details})).structured_content
            print("request:", r["id"], r["status"])
            cli = [sys.executable, "-m", "approval_gate_mcp.cli", "--dir", d, "--by", "smoke-test"]
            print(subprocess.run(cli + ["list"], capture_output=True, text=True, encoding="utf-8").stdout.strip())
            print(subprocess.run(cli + ["approve", r["id"]], capture_output=True, text=True, encoding="utf-8").stdout.strip())
            chk = (await c.call_tool("check_approval", {"id": r["id"], "wait_seconds": 5})).structured_content
            print("check:", chk["status"], "/", chk["next_step"])
            ok = await c.call_tool("consume_approval", {"id": r["id"], "action": "send_email",
                                                        "target": "client@example.com", "details": details})
            print("consume:", ok.is_error, ok.structured_content and ok.structured_content["status"])
            again = await c.call_tool("consume_approval", {"id": r["id"], "action": "send_email",
                                                           "target": "client@example.com", "details": details})
            print("consume again (should fail):", again.is_error, again.content[0].text)
            await c.call_tool("report_outcome", {"id": r["id"], "success": True, "note": "smoke"})
        print("\naudit.jsonl:")
        for line in (Path(d) / "audit.jsonl").read_text(encoding="utf-8").splitlines():
            e = json.loads(line)
            print(" ", e["ts"], e["event"], e.get("status"))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
