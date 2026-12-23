"""承認キュー(ローカルファイル)と監査ログ(JSONL)。MCPに依存しない。

フォルダ構成(APPROVAL_GATE_DIR):
  requests/<id>.json   1依頼=1ファイル。status: pending → approved / rejected / expired → (approvedのみ) consumed
  audit.jsonl          すべての出来事を1行1JSONで追記(上書き・削除しない)

設計の要点:
- 承認・却下はMCPツールとして公開しない(AIが自分で承認できないように)。人がCLIで行う。
- 承認は「その操作内容」に紐づく。consume 時に action/target/details のハッシュが一致しないと拒否。
- 承認は1回だけ使える(consumed)。期限切れ(expires_at)も使えない。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

PENDING, APPROVED, REJECTED, EXPIRED, CONSUMED = "pending", "approved", "rejected", "expired", "consumed"
FINAL_DECISIONS = {APPROVED, REJECTED, EXPIRED}


class GateError(Exception):
    pass


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def fingerprint(action: str, target: str, details: Any) -> str:
    """承認対象の指紋。details の dict キー順に左右されないよう正規化してからハッシュ。"""
    payload = json.dumps({"action": action, "target": target, "details": details},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class Store:
    base: Path
    ttl_seconds: int = 24 * 3600

    def __post_init__(self) -> None:
        self.base = Path(self.base)
        self.req_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    @property
    def req_dir(self) -> Path:
        return self.base / "requests"

    @property
    def audit_path(self) -> Path:
        return self.base / "audit.jsonl"

    # ------------------------------------------------------------ 低レベル

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        """プロセス間の簡易ロック(MCPサーバーとCLIが同時に書くのを防ぐ)。"""
        lock = self.base / ".lock"
        deadline = now() + timedelta(seconds=10)
        with self._lock:
            while True:
                try:
                    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    break
                except FileExistsError:
                    # 30秒以上残っているロックは異常終了の残骸とみなして消す
                    try:
                        if now().timestamp() - lock.stat().st_mtime > 30:
                            lock.unlink(missing_ok=True)
                            continue
                    except FileNotFoundError:
                        continue
                    if now() > deadline:
                        raise GateError("ロックを取得できません(.lock が残っていないか確認してください)")
                    import time
                    time.sleep(0.05)
            try:
                yield
            finally:
                os.close(fd)
                lock.unlink(missing_ok=True)

    def _path(self, req_id: str) -> Path:
        if not req_id or not all(c.isalnum() or c == "-" for c in req_id):
            raise GateError(f"不正なIDです: {req_id!r}")
        return self.req_dir / f"{req_id}.json"

    def _read(self, req_id: str) -> dict[str, Any]:
        p = self._path(req_id)
        if not p.exists():
            raise GateError(f"承認依頼が見つかりません: {req_id}")
        return json.loads(p.read_text(encoding="utf-8"))

    def _write(self, rec: dict[str, Any]) -> None:
        p = self._path(rec["id"])
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)

    def audit(self, event: str, rec: dict[str, Any] | None = None, **extra: Any) -> None:
        line: dict[str, Any] = {"ts": iso(now()), "event": event}
        if rec is not None:
            line.update({"id": rec["id"], "action": rec["action"], "target": rec["target"], "status": rec["status"]})
        line.update(extra)
        with open(self.audit_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

    def _expire_if_needed(self, rec: dict[str, Any]) -> dict[str, Any]:
        if rec["status"] in (PENDING, APPROVED) and now() > datetime.fromisoformat(rec["expires_at"]):
            prev = rec["status"]
            rec["status"] = EXPIRED
            rec["decided_at"] = rec.get("decided_at") or iso(now())
            self._write(rec)
            self.audit("expired", rec, previous_status=prev)
        return rec

    # ------------------------------------------------------------ 操作

    def create(self, action: str, target: str, details: Any, requested_by: str = "agent",
               risk: str = "high") -> dict[str, Any]:
        if not action.strip() or not target.strip():
            raise GateError("action と target は必須です")
        created = now()
        rec = {
            "id": f"{created.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}",
            "status": PENDING,
            "action": action.strip(),
            "target": target.strip(),
            "details": details,
            "risk": risk,
            "requested_by": requested_by,
            "fingerprint": fingerprint(action.strip(), target.strip(), details),
            "created_at": iso(created),
            "expires_at": iso(created + timedelta(seconds=self.ttl_seconds)),
            "decided_at": None,
            "decided_by": None,
            "reason": None,
            "consumed_at": None,
            "outcome": None,
        }
        with self._file_lock():
            self._write(rec)
            self.audit("requested", rec, details=details, risk=risk, requested_by=requested_by)
        return rec

    def get(self, req_id: str) -> dict[str, Any]:
        with self._file_lock():
            return self._expire_if_needed(self._read(req_id))

    def list(self, status: str | None = None) -> list[dict[str, Any]]:
        out = []
        with self._file_lock():
            for p in sorted(self.req_dir.glob("*.json")):
                rec = self._expire_if_needed(json.loads(p.read_text(encoding="utf-8")))
                if status is None or rec["status"] == status:
                    out.append(rec)
        return out

    def decide(self, req_id: str, approve: bool, decided_by: str, reason: str | None = None) -> dict[str, Any]:
        """人間(CLI)だけが呼ぶ。MCPツールにはしない。"""
        with self._file_lock():
            rec = self._expire_if_needed(self._read(req_id))
            if rec["status"] != PENDING:
                raise GateError(f"この依頼は既に {rec['status']} です")
            rec["status"] = APPROVED if approve else REJECTED
            rec["decided_at"] = iso(now())
            rec["decided_by"] = decided_by
            rec["reason"] = reason
            self._write(rec)
            self.audit("approved" if approve else "rejected", rec, decided_by=decided_by, reason=reason)
            return rec

    def consume(self, req_id: str, action: str, target: str, details: Any) -> dict[str, Any]:
        """実行直前にエージェントが呼ぶ。承認済み・期限内・内容一致・未使用のときだけ成功し、使用済みにする。"""
        with self._file_lock():
            rec = self._expire_if_needed(self._read(req_id))
            fp = fingerprint(action.strip(), target.strip(), details)
            problem = None
            if rec["status"] != APPROVED:
                problem = f"承認済みではありません(現在: {rec['status']})"
            elif fp != rec["fingerprint"]:
                problem = "承認された内容と action/target/details が一致しません"
            if problem:
                self.audit("consume_denied", rec, reason=problem)
                raise GateError(problem)
            rec["status"] = CONSUMED
            rec["consumed_at"] = iso(now())
            self._write(rec)
            self.audit("consumed", rec)
            return rec

    def report_outcome(self, req_id: str, success: bool, note: str = "") -> dict[str, Any]:
        """実行結果を記録する(監査用)。consumed の依頼にだけ付けられる。"""
        with self._file_lock():
            rec = self._read(req_id)
            if rec["status"] != CONSUMED:
                raise GateError(f"実行結果は consume 済みの依頼にだけ記録できます(現在: {rec['status']})")
            rec["outcome"] = {"success": success, "note": note, "reported_at": iso(now())}
            self._write(rec)
            self.audit("outcome", rec, success=success, note=note)
            return rec


def public_view(rec: dict[str, Any]) -> dict[str, Any]:
    """エージェントに返す形(指紋の値そのものは返さない)。"""
    keys = ["id", "status", "action", "target", "details", "risk", "created_at", "expires_at",
            "decided_at", "decided_by", "reason", "consumed_at", "outcome"]
    return {k: rec.get(k) for k in keys}
