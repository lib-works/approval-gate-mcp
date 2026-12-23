import json
import os
import subprocess
import sys
from datetime import timedelta

import anyio
import pytest
from mcp import Client, StdioServerParameters

from approval_gate_mcp import store as S
from approval_gate_mcp.cli import main as cli_main
from approval_gate_mcp.server import Config, create_server

EXPECTED_TOOLS = {"request_approval", "check_approval", "consume_approval", "report_outcome", "list_requests"}
DETAILS = {"subject": "請求書送付", "amount_jpy": 55000}


def audit_events(d):
    return [json.loads(x)["event"] for x in (d / "audit.jsonl").read_text(encoding="utf-8").splitlines()]


# ---------------------------------------------------------------- store

def test_lifecycle_and_audit(tmp_path):
    st = S.Store(tmp_path)
    r = st.create("send_email", "client@example.com", DETAILS)
    assert r["status"] == "pending"
    with pytest.raises(S.GateError):  # 未承認では使えない
        st.consume(r["id"], "send_email", "client@example.com", DETAILS)
    st.decide(r["id"], True, "tester")
    with pytest.raises(S.GateError):  # 二重判断はできない
        st.decide(r["id"], False, "tester", "x")
    # 内容をすり替えたら使えない
    with pytest.raises(S.GateError, match="一致しません"):
        st.consume(r["id"], "send_email", "attacker@example.com", DETAILS)
    # dictのキー順が違っても同じ内容ならOK
    ok = st.consume(r["id"], "send_email", "client@example.com", {"amount_jpy": 55000, "subject": "請求書送付"})
    assert ok["status"] == "consumed"
    with pytest.raises(S.GateError):  # 2回目は使えない
        st.consume(r["id"], "send_email", "client@example.com", DETAILS)
    st.report_outcome(r["id"], True, "sent")
    assert audit_events(tmp_path) == ["requested", "consume_denied", "approved", "consume_denied",
                                      "consumed", "consume_denied", "outcome"]


def test_reject(tmp_path):
    st = S.Store(tmp_path)
    r = st.create("delete_file", "C:/data/x.xlsx", None)
    st.decide(r["id"], False, "tester", "不要")
    rec = st.get(r["id"])
    assert rec["status"] == "rejected" and rec["reason"] == "不要"
    with pytest.raises(S.GateError):
        st.consume(r["id"], "delete_file", "C:/data/x.xlsx", None)


def test_expiry(tmp_path, monkeypatch):
    st = S.Store(tmp_path, ttl_seconds=60)
    r = st.create("pay", "INV-001", {"amount": 1000})
    st.decide(r["id"], True, "tester")
    real_now = S.now
    monkeypatch.setattr(S, "now", lambda: real_now() + timedelta(seconds=120))
    assert st.get(r["id"])["status"] == "expired"
    with pytest.raises(S.GateError):
        st.consume(r["id"], "pay", "INV-001", {"amount": 1000})
    assert "expired" in audit_events(tmp_path)


def test_bad_id_rejected(tmp_path):
    st = S.Store(tmp_path)
    for bad in ["../../etc/passwd", "a/b", ""]:
        with pytest.raises(S.GateError):
            st.get(bad)


def test_cli(tmp_path, capsys):
    st = S.Store(tmp_path)
    r1 = st.create("send_email", "a@example.com", "本文")
    r2 = st.create("publish_post", "blog", {"title": "t"})
    assert cli_main(["--dir", str(tmp_path), "list"]) == 0
    out = capsys.readouterr().out
    assert r1["id"] in out and r2["id"] in out
    assert cli_main(["--dir", str(tmp_path), "--by", "人間", "approve", r1["id"]]) == 0
    assert cli_main(["--dir", str(tmp_path), "reject", r2["id"], "-r", "まだ早い"]) == 0
    assert st.get(r1["id"])["decided_by"] == "人間"
    assert st.get(r2["id"])["status"] == "rejected"
    assert cli_main(["--dir", str(tmp_path), "approve", r2["id"]]) == 1  # 既に判断済み


# ---------------------------------------------------------------- MCP

async def test_no_approve_tool_exposed(tmp_path):
    async with Client(create_server(Config(tmp_path))) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert names == EXPECTED_TOOLS
    assert not any("approve" in n and n != "request_approval" for n in names)


async def test_request_returns_pending_without_wait(tmp_path):
    async with Client(create_server(Config(tmp_path))) as c:
        r = (await c.call_tool("request_approval", {"action": "send_email", "target": "a@example.com",
                                                    "details": DETAILS, "wait_seconds": 0})).structured_content
        assert r["status"] == "pending" and "実行せず" in r["next_step"]
        lst = (await c.call_tool("list_requests", {"status": "pending"})).structured_content
        assert [x["id"] for x in lst["requests"]] == [r["id"]]


async def test_request_blocks_until_human_approves(tmp_path):
    """request_approval が待っている間に、別の経路(CLI相当)で人が承認すると approved が返る。"""
    server = create_server(Config(tmp_path, default_wait=10), poll_interval=0.05)
    st = S.Store(tmp_path)
    result = {}

    async def human():
        for _ in range(200):
            pend = st.list("pending")
            if pend:
                st.decide(pend[0]["id"], True, "human")
                return
            await anyio.sleep(0.02)

    async with Client(server) as c:
        async with anyio.create_task_group() as tg:
            tg.start_soon(human)
            r = await c.call_tool("request_approval", {"action": "pay_invoice", "target": "INV-9",
                                                       "details": {"amount_jpy": 1000}})
            result.update(r.structured_content)
        assert result["status"] == "approved"
        bad = await c.call_tool("consume_approval", {"id": result["id"], "action": "pay_invoice",
                                                     "target": "INV-9", "details": {"amount_jpy": 999999}})
        assert bad.is_error and "一致しません" in bad.content[0].text
        ok = await c.call_tool("consume_approval", {"id": result["id"], "action": "pay_invoice",
                                                    "target": "INV-9", "details": {"amount_jpy": 1000}})
        assert ok.structured_content["ok"] is True
        out = await c.call_tool("report_outcome", {"id": result["id"], "success": True, "note": "done"})
        assert out.structured_content["outcome"]["success"] is True


async def test_wait_timeout_returns_pending(tmp_path):
    async with Client(create_server(Config(tmp_path), poll_interval=0.05)) as c:
        r = (await c.call_tool("request_approval", {"action": "delete", "target": "x", "wait_seconds": 1}))
        assert r.structured_content["status"] == "pending"
        chk = await c.call_tool("check_approval", {"id": r.structured_content["id"]})
        assert chk.structured_content["status"] == "pending"
        missing = await c.call_tool("check_approval", {"id": "no-such-id"})
        assert missing.is_error


async def test_stdio_subprocess_with_cli_approval(tmp_path):
    """実プロセス: stdioでサーバーを起動 → 依頼 → 別プロセスのCLIで承認 → check_approval で approved。"""
    env = {"APPROVAL_GATE_DIR": str(tmp_path), "APPROVAL_GATE_WAIT_SECONDS": "0"}
    params = StdioServerParameters(command=sys.executable, args=["-m", "approval_gate_mcp"], env=env)
    async with Client(params) as c:
        assert {t.name for t in (await c.list_tools()).tools} == EXPECTED_TOOLS
        r = (await c.call_tool("request_approval", {"action": "send_email", "target": "b@example.com",
                                                    "details": "こんにちは"})).structured_content
        assert r["status"] == "pending"
        cp = subprocess.run([sys.executable, "-m", "approval_gate_mcp.cli", "--dir", str(tmp_path),
                             "approve", r["id"]], capture_output=True, text=True, encoding="utf-8",
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        assert cp.returncode == 0, cp.stderr
        chk = (await c.call_tool("check_approval", {"id": r["id"], "wait_seconds": 3})).structured_content
        assert chk["status"] == "approved"
    assert audit_events(tmp_path) == ["requested", "approved"]
