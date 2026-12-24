<div align="center">

# Team Up

**独立した並列 Git worktree・決定論的な検証ゲート・異モデル間の敵対レビューで、ローカルの公式 AI CLI・デスクトップ・Web エージェントを統合オーケストレーション**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.ja.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · **日本語** · [한국어](README.ko.md) · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/teamup-demo.gif" alt="Team Up 23 秒マルチエージェント並列実行デモ" width="96%" />

*23 秒ライブ並列実行デモ · 10 エージェント統合（8 組み込み CLI + カスタム · Kimi Work · Gemini Web）· 6 言語ネイティブ Tauri v2 デスクトップ*

</div>

> **コンプライアンス声明**：ローカルに導入済みの公式 CLI および公式 Remote MCP を直接呼び出します——OAuth トークン抽出、バイナリ改変、プロキシ中継、ブラウザスクレイピングは一切行いません。オプションの `cc-switch` クォータ参照はローカル DB 検出時のみ読み取り専用で有効化されます（`TEAMUP_QUOTA_PROVIDER=none` で完全無効化可能）。

---

## 10 エージェント統合マトリクス：8 組み込み CLI + カスタム · Kimi Work · Gemini Web

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 10 エージェント統合エコシステム" width="100%" />
</div>

各カードは独立した Git worktree で実行され、`exclusive_paths` 書き込み境界ゲート、決定論的な検証コマンド、読み取り専用の異モデル敵対レビューによって保護されます：

- **8 組み込み CLI + カスタム**：Codex、Antigravity、Gemini CLI、OpenCode、Kimi Code、CodeBuddy、DSH、Z-Code、および `~/.teamup/hosts.json` で宣言的に追加できる任意のヘッドレス CLI。
- **Kimi Work デスクトップ**：待機トークン消費ゼロの Stdio MCP ウォッチドッグプラグイン。
- **Gemini Web**（オプションの上級設定）：ローカル Streamable HTTP + OAuth 2.0 PKCE リモート MCP ゲートウェイと 9 種のサンドボックスツール。

---

## 自律 5 ステップ実行ループとワークベンチ実画面

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Team Up 自律 5 ステップ実行ループ" width="100%" />
</div>

### マルチエージェント並列カンバン

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Team Up マルチエージェント並列カンバン" width="96%" />
</div>

*カードごとの独立 Git worktree · `All / Desktop / CLI` フィルタ · `Decide — Execute — Review — Accept` ステージバーとリアルタイムキャッシュリング*

### コード差分と異モデル敵対レビュー

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Team Up コード差分と独立敵対レビュー" width="96%" />
</div>

*読み取り専用の並列レビュー（`Codex` 正確性/競合 + `Antigravity` セキュリティ/回帰）· ブロッカー検出時は自動的に fail-closed でマージ停止*

### 階層ガラスドロワー（クォータ · キャッシュ · アーカイブ · モバイル/Feishu）

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Team Up 階層ガラスドロワーとプロジェクトアーカイブ" width="96%" />
</div>

*5 タブのフロストドロワー · 6 言語リアルタイム切替 · プロジェクトアーカイブ/復元 · LAN/Tailscale モバイル PWA（ETag 304）および Feishu タスクカード*

<details>
<summary>ワークベンチホーム画面を展開</summary>
<div align="center">
<img src="docs/assets/en/workbench-home.png" alt="Team Up ワークベンチホーム" width="96%" />
</div>
</details>

---

## 正直なキャッシュ台帳 · スマートルーティング · ローカルファースト設計

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up キャッシュ台帳・クォータルーティング・セキュリティ" width="100%" />
</div>

### キャッシュ集計仕様（Cache Accounting）

キャッシュリングが示す数値は**計測可能な CLI 呼び出しにおけるプロンプト入力キャッシュヒット率**であり、総請求額の削減率ではありません。

- **計算式**（`src/teamupd/telemetry.py`）：`known_cache_read / known_total_in`（`granularity == "call"`、`precision != "unknown"`、`input_tokens > 0` の計測済み呼び出しのみ対象）。すべての `unknown` 呼び出しと `session_summary` 行は分母から除外されます。
- **実測スナップショット**（`2026-12-17` – `2026-12-24`、全 `3,714` 呼び出し）：
  - **計測済み入力キャッシュヒット率**：**`96.94%`**（`125,248,013 / 129,205,079` トークン）
  - **カバレッジ**：計測対象 **`676 / 3,714`** 回（**`18.2%`**）。**`3,038`** 回の `unknown` 呼び出し（**`81.8%`**）は除外済み（加えて `zcode` の `session_summary` 33 件および未報告ディスパッチ 82 件も除外）。
  - **計測済みモデル/ホスト内訳**：`dsh`（`deepseek-v4.1-flash`）が計測呼び出しの **`98.4%`**（`665/676`、計測入力トークンの `74.2%`、ヒット率 `97.10%`）、`codex`（`gpt-6.2-sol` / `gpt-6.3-astra`）が **`1.6%`**（`11/676`、計測入力トークンの `25.8%`、ヒット率 `96.48%`）。
  - **除外された未計測ホスト**：`opencode`（`2,586` 回、主に `ambiguous_cache_accounting`）、`kimicode`（`204`）、`geminiweb`（`164`、MCP 非報告）、`zcode`（呼び出し `45` + サマリー `33`）、`antigravity`（`3`）。
- **コスト表記の誠実性**：未計測・定額サブスクリプションホストは課金テレメトリを返さないため（`costComplete: false`）、納品単価は推定せず意図的に `null` のまま保持します。

---

## Agent-First CLI

`teamupd` を起動すると依存ゼロの JSON CLI（`teamup`）が自動公開され、Codex・Antigravity・OpenCode・Gemini CLI・Cursor や独自エージェントから並列タスクを投入できます：

```bash
# デーモン状態・各ホスト信頼性スコア・推論強度・残クォータを確認
teamup status

# Git リポジトリをプロジェクト登録（返却された project.project_id を使用）
teamup projects create --name my-app --workspace /path/to/your-git-repo

# 並列カードを一括配分し完了までブロック待機
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# 脱敏済み Diff を確認してマージ（非 turbo モード時）
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

---

## クイックスタートと段階的前提条件

### 段階的前提条件

1. **デスクトップワークベンチ（すぐ使える）**：[GitHub Releases](https://github.com/tiboman310/team-up/releases/latest) からネイティブ Tauri v2 インストーラーを入手（システム Python 3.11+ を自動再利用、未導入時は内蔵エンジンで起動）。ソース/CLI 実行には **Python 3.11+**（標準ライブラリのみ、外部 `pip install` 不要）+ **Git 2.30+** が必要です。
2. **Coding CLI**：ローカルに 1 つ以上の公式 CLI をインストール・サインインしてください（Codex / Antigravity / Gemini CLI / OpenCode / Kimi Code / CodeBuddy / DSH / Z-Code、または `~/.teamup/hosts.json` のカスタム CLI）。
3. **Gemini Web Remote MCP（オプションの上級設定）**：Docker 検証イメージ + HTTPS トンネル（例：Tailscale Funnel）+ OAuth 2.0 PKCE 設定が必要です（`teamup remote-mcp setup --lang en`）。

### インストールと起動

```bash
# 方法 A：1 行インストール＆起動
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.ps1 | iex

# 方法 B：uvx でクローン不要の直接起動
uvx --from git+https://github.com/tiboman310/team-up.git teamup start --open-browser

# 方法 C：ソースから起動
git clone https://github.com/tiboman310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# Gemini Web オプション設定ウィザード（Tailscale Funnel・認証・Docker 検証イメージを自動診断）
teamup remote-mcp setup --lang en
```

ブラウザで `http://127.0.0.1:8766` を開いて利用開始できます。

### 未署名バイナリとチェックサム検証

v1.0 以前のデスクトップインストーラーは現在コード未署名です：

- **macOS**：現在の `.dmg` / `.app.tar.gz` は Apple Silicon (`aarch64`) 向けの CI ビルドであり、**実機 Mac での手動検証は未完了**です。Gatekeeper でブロックされた場合は `xattr -cr "/Applications/Team Up.app"` を実行してください。
- **Windows**：SmartScreen の警告が表示された場合は **詳細情報 → 実行** を選択してください。
- **チェックサム検証**：[Releases](https://github.com/tiboman310/team-up/releases/latest) の `SHA256SUMS.txt` でハッシュを照合してください（`sha256sum -c SHA256SUMS.txt` または PowerShell `Get-FileHash`）。
- **ソース実行フォールバック**：未署名バイナリを避けたい場合は `uvx`・インストールスクリプト・`git clone` から直接実行できます。

---

## ドキュメント

| ドキュメント | 内容 |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | 組み込み CLI アダプター・デスクトップ連携・カスタム拡張マトリクス |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini Web リモート MCP ゲートウェイ導入ガイド（Tailscale Funnel + OAuth 2.0 PKCE） |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Web / Desktop Worker 接続プロトコル v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | モバイル LAN QR / Tailscale PWA および Feishu Bot 設定ガイド |
| [docs/START-STOP.md](docs/START-STOP.md) | Windows / macOS / Linux 起動・停止・ホットリロード・トラブルシュート |
| [docs/DESIGN.md](docs/DESIGN.md) | 単一プロセスエンジン・SQLite ステートマシン・DAG 並列・敵対レビュー設計 |
| [docs/SECURITY.md](docs/SECURITY.md) | ローカルファーストのセキュリティ境界・フレーム横断脱敏・脅威モデル |
| [docs/ROADMAP.md](docs/ROADMAP.md) | リリース履歴と公式ロードマップ（現行ベースライン `v0.9.2`） |

## ライセンス

Source-available（ソースコード公開）· [MITNC-1.0](LICENSE)（`LicenseRef-MITNC-1.0`）ライセンス · サードパーティ表記は [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) を参照してください。
