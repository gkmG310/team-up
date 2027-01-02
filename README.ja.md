<div align="center">

# Team Up

**手元の AI コーディングツールをひとつのチームに：個別ブランチ・自動テスト・相互レビュー後にマージ**

[![Version](https://img.shields.io/badge/version-v0.9.4-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.ja.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Win%20%26%20macOS%20App%20%7C%20Linux%20CLI-0ea5e9?style=flat-square)](https://github.com/gkmG310/team-up/releases/latest)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[English](README.md) · [简体中文](README.zh-CN.md) · **日本語** · [한국어](README.ko.md) · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/teamup-demo.gif" alt="Team Up 28 秒ライブ実行デモ" width="96%" />

*28 秒ライブ実演 · 10 ツール連携（8 組み込み CLI + カスタム · Kimi Work · Gemini Web）· 6 言語デスクトップ版*

</div>

> **接続ポリシー**：ローカルに導入済みの公式 CLI と公式 Remote MCP を直接呼び出します——トークン抽出・バイナリ改変・プロキシ中継・ブラウザ取得は一切行いません。
> ローカルの `cc-switch` クォータ参照は導入時のみ読み取り専用で有効になります（`TEAMUP_QUOTA_PROVIDER=none` で完全オフ）。

---

## つなげるツール（10 種）

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 10 ツール連携" width="100%" />
</div>

- **8 組み込み CLI + カスタム**：Codex、Antigravity、Gemini CLI、OpenCode、Kimi Code、CodeBuddy、DSH、Z-Code。他の CLI も `~/.teamup/hosts.json` に書くだけで追加できます。
- **Kimi Work デスクトップ**：割り当て時だけ起動し、待機中は枠を消費しません。
- **Gemini Web（任意）**：指定フォルダ内だけを安全に編集できます。

---

## 動き方

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Team Up 5 ステップの流れ" width="100%" />
</div>

- **ファイルを奪い合わない**：カードごとに別ブランチで作業し、担当ファイル以外は触れません。
- **テストを自動実行**：テストに通ってから引き渡します。
- **別 AI が先にチェック**：問題が見つかればマージを自動で止めます。

### 並列カンバン

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Team Up 並列カンバン" width="96%" />
</div>

*複数カードを同時進行 · すべて / デスクトップ / CLI で絞り込み · 進捗とキャッシュを一覧表示*

### 差分と相互チェック

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Team Up 差分と相互チェック" width="96%" />
</div>

*Codex がロジックと競合、Antigravity が安全性と回帰を確認。問題があれば自動停止*

### 残枠と設定

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Team Up 残枠・キャッシュ・アーカイブ" width="96%" />
</div>

*残枠・キャッシュ明細・アーカイブを 1 画面に集約 · 6 言語切替 · スマホからも進捗確認*

<details>
<summary>ホーム画面を見る</summary>
<div align="center">
<img src="docs/assets/en/workbench-home.png" alt="Team Up ホーム画面" width="96%" />
</div>
</details>

---

## キャッシュの正直な内訳

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up キャッシュ内訳・ルーティング・ローカル安全" width="100%" />
</div>

- **請求額の節約ではなく入力キャッシュ率**：`96.94%` は、明細が取れる CLI 呼び出しにおける入力キャッシュ一致率です（`known_cache_read / known_total_in` = `125,248,013 / 129,205,079` トークン）。
- **計測できた呼び出しだけ集計**（`2026-12-17` – `2026-12-24`、全 `3,714` 回）：対象は **`676` 回（`18.2%`）**。不明な **`3,038` 回（`81.8%`）** は推測せず除外しています（要約 33 件・未報告 82 件も除外）。
- **676 回の内訳**：`98.4%` が DSH（`deepseek-v4.1-flash`、`97.10%`）、`1.6%` が Codex（`gpt-6.2-sol` / `gpt-6.3-astra`、`96.48%`）。除外した `3,038` 回には未計測ホスト（OpenCode・Kimi Code・Gemini Web・Z-Code・Antigravity）と DSH/Codex 上の不明 `36` 回が含まれます。
- **料金は推測しない**：定額・未報告ツールは単価が取れないため（`costComplete: false`）、単価欄は空（`null`）のままにします。

---

## CLI からの呼び出し

起動すると `teamup` コマンドが使え、Codex・Antigravity・OpenCode・Gemini CLI・Cursor などから並列実行を指示できます：

```bash
# 状態と残枠を確認
teamup status

# ローカル Git リポジトリを登録（返却された project.project_id を使用）
teamup projects create --name my-app --workspace /path/to/your-git-repo

# 並列タスクを配って完了まで待つ
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# 差分を見てマージ（非 turbo モード）
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

---

## はじめ方

### 必要なもの

1. **デスクトップ版（Windows / macOS）**：[GitHub Releases](https://github.com/gkmG310/team-up/releases/latest) から入れてすぐ使えます。（Linux を含む CLI / ソース起動は **Python 3.11+** と **Git 2.30+** のみ、`pip install` 不要。）
2. **AI CLI**：手元に公式 CLI を 1 つ以上インストールしてログイン（または `~/.teamup/hosts.json` に追加）。
3. **Gemini Web（任意）**：必要なのは HTTPS トンネル（Tailscale Funnel など）だけで、**Docker は任意**です（`teamup remote-mcp setup --lang en` を実行）。Docker が利用可能なら `geminiweb` のコード検証はオフラインの Docker コンテナで自動実行され、Docker がない場合はカードの Git worktree 内で事前承認済みの `verifyCommands` だけをローカル直接実行に自動切り替えします。Docker 専用隔離を強制したい場合は `TEAMUP_REMOTE_VERIFY_MODE=docker`（Docker チェックを省く場合は `host`、既定は `auto`）を設定してください。

### コマンドで起動

```bash
# 方法 A：1 行インストール＆起動
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.ps1 | iex

# 方法 B：uvx で直接起動（clone 不要）
uvx --from git+https://github.com/gkmG310/team-up.git teamup start --open-browser

# 方法 C：ソースから起動
git clone https://github.com/gkmG310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# 任意：Gemini Web 設定ウィザード
teamup remote-mcp setup --lang en
```

ブラウザで `http://127.0.0.1:8766` を開きます。

### インストーラーについての注意

v1.0 以前のインストーラーは現在コード未署名です：

- **macOS**：Apple Silicon (`aarch64`) 向け `.dmg` は実機 Mac で動作確認済みです（Apple 公証は未取得）。初回起動時にブロックされたら `xattr -cr "/Applications/Team Up.app"` を実行してください。
- **Windows**：SmartScreen が出たら **詳細情報 → 実行** を選択してください。
- **Linux**：上の `uvx`・`pip`・インストールスクリプトで起動してください（CLI + Web UI、v0.9.4 では Linux デスクトップ版は未配布）。
- **ハッシュ確認**：[Releases](https://github.com/gkmG310/team-up/releases/latest) の `SHA256SUMS.txt` で照合できます（`sha256sum -c SHA256SUMS.txt` / PowerShell `Get-FileHash`）。
- **ソース実行**：未署名バイナリを避けたい場合は上の `uvx`・スクリプト・`git clone` を使ってください。

---

## ドキュメント

| ドキュメント | 内容 |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | 対応ツールとカスタム追加 |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini Web 連携ガイド |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Web / デスクトップ連携プロトコル v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | スマホ確認と Feishu 通知 |
| [docs/START-STOP.md](docs/START-STOP.md) | 起動・停止とトラブル対処 |
| [docs/DESIGN.md](docs/DESIGN.md) | 仕組みとレビュー設計 |
| [docs/SECURITY.md](docs/SECURITY.md) | ローカル安全境界とマスキング |
| [docs/ROADMAP.md](docs/ROADMAP.md) | リリース履歴と計画（現行ベースライン `v0.9.4`） |

## ライセンス

Source-available（ソースコード公開）· [MITNC-1.0](LICENSE)（`LicenseRef-MITNC-1.0`）ライセンス · サードパーティ表記は [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) を参照してください。
