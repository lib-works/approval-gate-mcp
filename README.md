# approval-gate-mcp

AI エージェントが **メール送信・ファイル削除・支払い・SNS投稿など「取り消せない操作」** を実行する前に、
人間の承認を取るための MCP サーバーです。承認は人がコマンド(CLI)で行い、すべての出来事を監査ログ(JSONL)に残します。

- 公式 MCP Python SDK(`mcp` 2.x の `MCPServer`)で実装、stdio で動きます
- **承認・却下するツールは MCP に公開していません**(AI が自分で承認できない)
- 承認は「その操作内容」に紐づきます。承認後に宛先や金額をすり替えると使えません
- 1つの承認は1回だけ使えます。期限(既定24時間)を過ぎると使えません

## 流れ

```
AI: request_approval(action="send_email", target="client@example.com", details={...})
      │  承認待ちキューに記録(requests/<id>.json)・監査ログに requested
      │  既定で最大45秒、人の判断を待つ(待っても出なければ pending とIDを返す)
人: approval-gate list / show <id> / approve <id>   (または reject <id> -r 理由)
AI: check_approval(id)            … pending ならまた待つ
AI: consume_approval(id, 同じ action/target/details)  … 成功したときだけ実行してよい
AI: (実際の送信・削除などを実行)
AI: report_outcome(id, success=true, note="...")
```

## ツール一覧

| ツール | 内容 |
|---|---|
| `request_approval(action, target, details, risk, wait_seconds)` | 承認を依頼。`wait_seconds` 秒まで判断を待つ(0なら即座にIDを返す) |
| `check_approval(id, wait_seconds)` | 状態を見る。判断が出るまで最大 `wait_seconds` 秒待てる |
| `consume_approval(id, action, target, details)` | 実行直前に呼ぶ。承認済み・期限内・未使用・内容一致のときだけ成功し、使用済みにする |
| `report_outcome(id, success, note)` | 実行結果を監査ログに残す |
| `list_requests(status, limit)` | 依頼の一覧 |

状態: `pending`(待ち) → `approved` / `rejected` / `expired` → (`approved` のみ)`consumed`

## 人が使う CLI

```powershell
.venv\Scripts\python -m approval_gate_mcp.cli list            # 承認待ち
.venv\Scripts\python -m approval_gate_mcp.cli list --all
.venv\Scripts\python -m approval_gate_mcp.cli show <id>       # 内容を確認
.venv\Scripts\python -m approval_gate_mcp.cli approve <id>
.venv\Scripts\python -m approval_gate_mcp.cli reject <id> -r "宛先が違う"
.venv\Scripts\python -m approval_gate_mcp.cli review          # 1件ずつ y/n で判断
.venv\Scripts\python -m approval_gate_mcp.cli log -n 50       # 監査ログの末尾
```

`pip install -e .` 後は `approval-gate list` のようにも呼べます(`.venv\Scripts\approval-gate.exe`)。
判断者名は既定で Windows のユーザー名、`--by 名前` で変えられます。

## インストール

```powershell
cd C:\path\to\approval-gate-mcp
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest
.venv\Scripts\python scripts\smoke_client.py   # stdio で起動→依頼→CLIで承認→consume まで通す確認
```

## 設定(環境変数)

| 変数 | 既定 | 意味 |
|---|---|---|
| `APPROVAL_GATE_DIR` | `%USERPROFILE%\.approval-gate` | キューと監査ログの場所。**サーバーと CLI で同じ値にする** |
| `APPROVAL_GATE_WAIT_SECONDS` | 45 | `request_approval` が判断を待つ既定秒数 |
| `APPROVAL_GATE_MAX_WAIT` | 600 | 1回の呼び出しで待つ上限 |
| `APPROVAL_GATE_TTL_HOURS` | 24 | 依頼の有効期限 |

待ち時間を長くするときは、MCP クライアント側のツール呼び出しタイムアウトより短くしてください
(Claude Code は環境変数 `MCP_TOOL_TIMEOUT` で変えられます)。タイムアウトしても依頼は残るので、`check_approval` で続きから確認できます。

## Claude Code への登録

起動は `python.exe -m approval_gate_mcp` を推奨します(Windows 11 のスマート アプリ コントロールが pip 製の `.exe` を初回にブロックすることがあったため)。
パスはすべて **絶対パス** で書いてください。

### 書き方

```
claude mcp add [--scope local|project|user] [-e 変数=値 ...] <名前> -- <起動コマンド> [引数 ...]
```

- `--` より前は `claude mcp add` 自身のオプション、`--` より後ろがサーバーの起動コマンドです。
- `--scope`(`-s`)は登録先です。

  | scope | 保存先 | 使える範囲 |
  |---|---|---|
  | `local`(既定) | `~/.claude.json` の、そのプロジェクト用の欄 | 自分・そのプロジェクトだけ |
  | `project` | プロジェクト直下の `.mcp.json` | そのフォルダで Claude Code を開いた人全員(初回に承認を求められる) |
  | `user` | `~/.claude.json` | 自分・全プロジェクト |

  まず試すなら `project` で、試し用フォルダに `.mcp.json` を作るのが一番影響が小さいです(フォルダを消せば元通り)。
  この `.mcp.json` には個人のパスが入るので、`.gitignore` で除外してあります。

### Windows での例(PowerShell)

```powershell
cd C:\work\approval-try
claude mcp add --scope project -e APPROVAL_GATE_DIR=C:\path\to\approval-data approval-gate -- C:\path\to\approval-gate-mcp\.venv\Scripts\python.exe -m approval_gate_mcp

# 待ち時間も変える場合(-e は複数書ける)
claude mcp add --scope project -e APPROVAL_GATE_DIR=C:\path\to\approval-data -e APPROVAL_GATE_WAIT_SECONDS=120 approval-gate -- C:\path\to\approval-gate-mcp\.venv\Scripts\python.exe -m approval_gate_mcp

claude mcp list
claude mcp remove approval-gate --scope project
```

作られる `.mcp.json` はこの形です(手で書いても同じ):

```json
{
  "mcpServers": {
    "approval-gate": {
      "type": "stdio",
      "command": "C:\\path\\to\\approval-gate-mcp\\.venv\\Scripts\\python.exe",
      "args": ["-m", "approval_gate_mcp"],
      "env": { "APPROVAL_GATE_DIR": "C:\\path\\to\\approval-data" }
    }
  }
}
```

登録後、Claude Code で `/mcp` を開き `approval-gate` が connected になっていれば使えます。
承認は別の PowerShell で `.venv\Scripts\python -m approval_gate_mcp.cli list` / `approve <id>` を実行します
(CLI 側にも同じ `APPROVAL_GATE_DIR` を設定するか `--dir` で指定)。

### `--allow-write` について

このサーバーには `--allow-write` はありません(ledger-mcp 用の設定です)。
approval-gate が書くのは `APPROVAL_GATE_DIR` 内の承認キューと監査ログだけで、外部への送信やファイル削除は一切しません。
**承認・却下するツールは AI に公開していない** ので、AI 側から承認を出すことはできません。

### 登録前の動作確認

```powershell
.venv\Scripts\python scripts\verify_stdio.py   # stdio起動→全ツール→CLI承認/却下→すり替え検知→監査ログを判定
```

### AI に必ず使わせるには

AI に必ず使わせるには、CLAUDE.md などに次のような一文を入れておきます:

> 外部送信・削除・支払い・公開の前には必ず approval-gate の request_approval を呼び、approved になって consume_approval が成功するまで実行しないこと。

## Claude Desktop への登録

`%APPDATA%\Claude\claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "approval-gate": {
      "command": "C:\\path\\to\\approval-gate-mcp\\.venv\\Scripts\\python.exe",
      "args": ["-m", "approval_gate_mcp"],
      "env": { "APPROVAL_GATE_DIR": "C:\\path\\to\\approval-data" }
    }
  }
}
```

## 監査ログ(audit.jsonl)

1行1件の JSON で追記されます。イベント: `requested` `approved` `rejected` `expired` `consumed` `consume_denied` `outcome`。

```json
{"ts": "2026-12-22T01:13:25+00:00", "event": "requested", "id": "20261222-011325-6d774a", "action": "send_email", "target": "client@example.com", "status": "pending", "details": {...}, "risk": "high", "requested_by": "agent"}
```

時刻は UTC です。`details` にはメール本文などがそのまま入るので、ログの置き場所と保管期間に注意してください。

## 制限事項(重要)

- **これは「協力的な」ゲートです。** AI が承認を経ずに別のツール(メール送信ツールなど)を直接呼ぶことは、このサーバーだけでは止められません。
  強制するには、送信・削除を行う側のツール/MCP サーバーが実行前に承認状態を確認する作りにするか、
  Claude Code の権限設定(該当ツールを ask/deny にする)やフックと併用してください。
- 承認ファイルは普通のローカルファイルです。同じPCでファイルを書き換えられる者(AI のファイル編集ツールを含む)は承認を偽装できます。
  `APPROVAL_GATE_DIR` は AI の作業フォルダの外に置き、AI にそのフォルダの書き込み権限を与えないでください。
- 通知機能はありません(承認待ちはサーバーの標準エラー出力と `approval-gate list` で確認)。Slack/Chatwork 等への通知は今後の拡張。
- 複数PC・複数人での承認、承認者の本人確認はありません(判断者名は自己申告)。
- 同時アクセスは簡易ファイルロックで保護していますが、ネットワークドライブ上での利用は想定していません。

## ライセンス

MIT(`LICENSE` を参照)
