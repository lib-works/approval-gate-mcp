"""approval-gate-mcp: 戻せない操作の前に人間の承認を求める MCP サーバー(stdio)。

設定(環境変数):
  APPROVAL_GATE_DIR           承認キューと監査ログの置き場所(既定: ~/.approval-gate = C:\\Users\\<ユーザー名>\\.approval-gate)
  APPROVAL_GATE_WAIT_SECONDS  request_approval が承認を待つ既定秒数(既定: 45。0なら待たずにIDだけ返す)
  APPROVAL_GATE_MAX_WAIT      1回の呼び出しで待つ上限秒数(既定: 600)
  APPROVAL_GATE_TTL_HOURS     承認依頼の有効期限(既定: 24時間。過ぎると expired)
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .store import APPROVED, CONSUMED, EXPIRED, PENDING, REJECTED, GateError, Store, public_view

NEXT_STEP = {
    PENDING: "まだ人間が判断していません。操作は実行せず、check_approval(id, wait_seconds) で待つか、"
             "ユーザーに `approval-gate approve <id>` での承認を依頼してください。",
    APPROVED: "承認されました。実行の直前に consume_approval を同じ action/target/details で呼び、"
              "成功してから実行してください。実行後は report_outcome で結果を記録してください。",
    REJECTED: "却下されました。この操作は実行しないでください。reason を確認してユーザーに報告してください。",
    EXPIRED: "期限切れです。実行しないでください。必要なら request_approval からやり直してください。",
    CONSUMED: "この承認は使用済みです。もう一度実行するには新しく request_approval してください。",
}


@dataclass
class Config:
    data_dir: Path
    default_wait: int = 45
    max_wait: int = 600
    ttl_hours: float = 24


def _view(rec: dict[str, Any]) -> dict[str, Any]:
    v = public_view(rec)
    v["next_step"] = NEXT_STEP[rec["status"]]
    return v


def create_server(config: Config, poll_interval: float = 1.0) -> MCPServer:
    store = Store(config.data_dir, ttl_seconds=int(config.ttl_hours * 3600))

    mcp = MCPServer(
        "approval-gate",
        version="0.1.0",
        instructions=(
            "外部への送信・削除・支払い・公開など、取り消せない操作を実行する前に必ず request_approval を呼び、"
            "status が approved になるまで実行しないでください。approved になったら実行直前に consume_approval を呼び、"
            "実行後に report_outcome を呼んでください。rejected / expired のときは実行せずユーザーに報告してください。"
            "このサーバーには承認する機能はありません(承認は人間がCLIで行います)。"
        ),
    )

    async def _wait(req_id: str, wait_seconds: int | None) -> dict[str, Any]:
        wait = config.default_wait if wait_seconds is None else wait_seconds
        wait = max(0, min(int(wait), config.max_wait))
        deadline = anyio.current_time() + wait
        rec = store.get(req_id)
        while rec["status"] == PENDING and anyio.current_time() < deadline:
            await anyio.sleep(poll_interval)
            rec = store.get(req_id)
        return rec

    def _guard(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except GateError as e:
            raise ToolError(str(e)) from e

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                          idempotent_hint=False, open_world_hint=False))
    async def request_approval(
        action: str,
        target: str,
        details: dict[str, Any] | str | None = None,
        risk: str = "high",
        wait_seconds: int | None = None,
    ) -> dict[str, Any]:
        """取り消せない操作の前に人間の承認を求める。
        action: 操作の種類(例: send_email, delete_file, pay_invoice, publish_post)
        target: 対象(宛先・ファイルパス・請求書番号など)
        details: 人間が判断するのに必要な内容(本文・金額など)。consume_approval で同じ値を渡す必要がある
        risk: low / medium / high
        wait_seconds: 承認を待つ秒数(省略時はサーバー設定。0なら待たずにIDを返す)
        戻り値の status が approved になるまで操作を実行してはいけない。"""
        if risk not in {"low", "medium", "high"}:
            raise ToolError("risk は low / medium / high のどれかにしてください")
        rec = _guard(store.create, action, target, details, risk=risk)
        print(f"[approval-gate] 承認待ち {rec['id']}: {rec['action']} → {rec['target']}"
              f"  (承認: approval-gate approve {rec['id']})", file=sys.stderr, flush=True)
        return _view(await _wait(rec["id"], wait_seconds))

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                          idempotent_hint=True, open_world_hint=False))
    async def check_approval(id: str, wait_seconds: int = 0) -> dict[str, Any]:
        """承認依頼の現在の状態を返す。wait_seconds を指定すると、判断が出るまで最大その秒数待つ。"""
        _guard(store.get, id)
        return _view(await _wait(id, wait_seconds))

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                          idempotent_hint=False, open_world_hint=False))
    def consume_approval(id: str, action: str, target: str, details: dict[str, Any] | str | None = None) -> dict[str, Any]:
        """実行直前に呼ぶ。承認済み・期限内・未使用で、action/target/details が承認時と完全に同じときだけ成功し、
        承認を使用済みにする。失敗したら操作を実行してはいけない。"""
        rec = _guard(store.consume, id, action, target, details)
        return {"ok": True, **_view(rec)}

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                          idempotent_hint=False, open_world_hint=False))
    def report_outcome(id: str, success: bool, note: str = "") -> dict[str, Any]:
        """承認を使って実行した操作の結果を監査ログに記録する。"""
        return _view(_guard(store.report_outcome, id, success, note))

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                          idempotent_hint=True, open_world_hint=False))
    def list_requests(status: str | None = None, limit: int = 20) -> dict[str, Any]:
        """承認依頼の一覧(新しい順)。status で pending / approved / rejected / expired / consumed に絞れる。"""
        recs = _guard(store.list, status)
        recs = sorted(recs, key=lambda r: r["created_at"], reverse=True)[: max(1, min(limit, 200))]
        return {"requests": [public_view(r) for r in recs]}

    return mcp


def _int_env(name: str, default: int) -> int:
    v = os.environ.get(name)
    return int(v) if v and v.strip() else default


def config_from_env() -> Config:
    return Config(
        data_dir=Path(os.environ.get("APPROVAL_GATE_DIR") or Path.home() / ".approval-gate"),
        default_wait=_int_env("APPROVAL_GATE_WAIT_SECONDS", 45),
        max_wait=_int_env("APPROVAL_GATE_MAX_WAIT", 600),
        ttl_hours=float(os.environ.get("APPROVAL_GATE_TTL_HOURS") or 24),
    )


def main() -> None:
    create_server(config_from_env()).run("stdio")


if __name__ == "__main__":
    main()
