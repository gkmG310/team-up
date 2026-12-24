<div align="center">

# Team Up

**Web・デスクトップ・ローカルのあらゆる AI CLI を、並列・検証可能・観測可能なひとつのエンジニアリングチームへ**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.ja.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![License](https://img.shields.io/badge/License-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · **日本語** · [한국어](README.ko.md) · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/en/workbench-home.png" alt="Team Up Apple Stack-Glass ワークベンチホーム" width="96%" />

*Apple Stack-Glass 階層ワークベンチ · 6 言語 UI 標準搭載（`zh-CN / en / ja / ko / es / de`） · 100% Rust Tauri v2 デスクトップ · 11 エージェント統合 · リアルタイム呼び出し単位キャッシュ率リング*

</div>

---

## 11 エージェント統合マトリクス：Kimi Work + Gemini Web + 9 大 CLI

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 11 エージェント統合エコシステム" width="100%" />
</div>

> **追加 API 中継費ゼロ・クラウドロックインなし**：手元の既存サブスクリプションをそのまま再利用——**Gemini Web**（リモート MCP ゲートウェイ + OAuth 2.0 PKCE + 9 種のサンドボックスツール）や **Kimi Work デスクトップ**（トークン消費ゼロの Stdio MCP ウォッチドッグ）まで、同一の独立 Git worktree 並列パイプラインへ組み込めます。

---

## 全自動 5 ステップ実行ループ

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Team Up 全自動 5 ステップ実行ループ" width="100%" />
</div>

### 並列カンバン（Gemini Web + Kimi Work + CLI 同時進行）

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Team Up マルチエージェント並列カンバン" width="96%" />
</div>

*カードごとの独立 Git worktree · `All / Desktop / CLI` フィルタ · `Decide — Execute — Review — Accept` ステージバーとリアルタイムキャッシュヒット率リング*

### コード差分と二視点敵対レビュー

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Team Up コード差分と独立敵対レビュー" width="96%" />
</div>

*読み取り専用の並列レビュー（`Codex` 正確性/競合 + `Antigravity` セキュリティ/回帰）· ブロッカー検出時は自動的に fail-closed でマージを停止*

---

## 正直なキャッシュ台帳 · スマートルーティング · ローカルファースト設計

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up キャッシュ台帳・クォータルーティング・セキュリティ" width="100%" />
</div>

### 階層ガラスドロワー：クォータ · キャッシュ · タスクとプロジェクトアーカイブ

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Team Up 階層ガラスドロワーとプロジェクトアーカイブ" width="96%" />
</div>

*背景ソフトフォーカス退避 · 5 タブのフロストドロワー · 6 言語リアルタイム切替（简体中文 / English / 日本語 / 한국어 / Español / Deutsch） · ワンクリックのプロジェクトアーカイブ/復元 · LAN/Tailscale モバイル PWA（ETag 304 即時再読込）と Feishu タスク通知カード*

---

## Agent-First CLI：任意の Coding Agent から 1 コマンドで並列実行

`teamupd` を起動すると依存ゼロの JSON CLI（`teamup`）が自動公開され、Claude Code・Codex・Antigravity・OpenCode・Cursor など任意の Agent から並列実行基盤として呼び出せます。

```bash
# デーモン状態・各ホスト信頼性スコア・推論強度・残クォータを確認
teamup status

# Git リポジトリをプロジェクト登録（返却された project.project_id を使用）
teamup projects create --name my-app --workspace /path/to/your-git-repo

# 並列カードを一括配分し完了までブロック待機
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# 秘匿情報を脱敏した Diff を確認してマージ（非 turbo モード時）
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

---

## 10 秒クイックスタート（デスクトップインストーラー / 1 行インストール / `uvx`）

> **デスクトップアプリ（すぐ使える）**：[GitHub Releases](https://github.com/tiboman310/team-up/releases/latest) から Windows / macOS / Linux ネイティブインストーラーをダウンロード（100% Rust Tauri v2 シェル＋デュアルトラックエンジン：既存の Python 3.11+ を自動再利用、未導入環境では内蔵スタンドアロンエンジンでそのまま起動）。
>
> **CLI / Web ワークベンチ**：必要なのは **Python 3.11+**（標準ライブラリのみ、外部 `pip install` 不要）+ **Git 2.30+** + サインイン済みホスト 1 つ以上（CLI / Kimi Work / Gemini Web）。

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

# Gemini Web 2 分セットアップウィザード（Tailscale Funnel・認証・Docker 検証イメージを自動診断）
teamup remote-mcp setup --lang en
```

ブラウザで `http://127.0.0.1:8766` を開くだけで利用開始できます。`~/.teamup/hosts.json` で任意のヘッドレス CLI を宣言的に追加できます。

---

## ドキュメント

| ドキュメント | 内容 |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | 組み込み CLI アダプター・デスクトップ連携・カスタム拡張マトリクス |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini Web リモート MCP ゲートウェイ導入ガイド（Tailscale Funnel + OAuth 2.0 PKCE） |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Web / Desktop Worker オープン接続プロトコル v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | モバイル LAN QR / Tailscale PWA および Feishu Bot 設定ガイド |
| [docs/START-STOP.md](docs/START-STOP.md) | Windows / macOS / Linux 起動・停止・ホットリロード・トラブルシュート |
| [docs/DESIGN.md](docs/DESIGN.md) | 単一プロセスエンジン・SQLite ステートマシン・DAG 並列・敵対レビュー設計 |
| [docs/SECURITY.md](docs/SECURITY.md) | ローカルファーストのセキュリティ境界・フレーム横断脱敏・脅威モデル |
| [docs/ROADMAP.md](docs/ROADMAP.md) | リリース履歴と公式ロードマップ（現行ベースライン `v0.9.2`） |

## テスト・ライセンス

```bash
# macOS / Linux
PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py"

# Windows (PowerShell)
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests -p "test_*.py"
```

[MITNC-1.0](LICENSE) ライセンス（`LicenseRef-MITNC-1.0`）· サードパーティ表記は [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) を参照してください。
