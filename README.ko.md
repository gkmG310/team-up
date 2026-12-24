<div align="center">

# Team Up

**격리된 병렬 Git worktree, 결정론적 검증 게이트, 교차 모델 적대적 리뷰로 로컬 공식 AI CLI·데스크톱·웹 에이전트를 통합 오케스트레이션**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.ko.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · [日本語](README.ja.md) · **한국어** · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/teamup-demo.gif" alt="Team Up 23초 멀티 에이전트 병렬 실행 데모" width="96%" />

*23초 실시간 병렬 실행 데모 · 10종 에이전트 매트릭스(내장 CLI 8종 + 커스텀 · Kimi Work · Gemini Web) · 6개 언어 네이티브 Tauri v2 데스크톱*

</div>

> **준수 고지**: 로컬에 설치된 공식 CLI와 공식 Remote MCP를 직접 호출합니다 — OAuth 토큰 추출, 바이너리 패치, 프록시 중계, 브라우저 스크래핑을 수행하지 않습니다. 선택적 로컬 할당량 조회(`cc-switch`)는 해당 DB가 있을 때만 읽기 전용으로 동작합니다(`TEAMUP_QUOTA_PROVIDER=none`으로 완전 비활성화 가능).

---

## 10종 에이전트 통합 매트릭스: 내장 CLI 8종 + 커스텀 · Kimi Work · Gemini Web

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 10종 에이전트 통합 생태계" width="100%" />
</div>

모든 작업 카드는 독립된 Git worktree에서 실행되며, `exclusive_paths` 쓰기 경계 게이트, 결정론적 검증 명령, 읽기 전용 교차 모델 적대적 리뷰를 거칩니다:

- **내장 CLI 8종 + 커스텀**: Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code 및 `~/.teamup/hosts.json`으로 선언 확장하는 임의의 헤드리스 CLI.
- **Kimi Work 데스크톱**: 대기 시 토큰 소모 없는 Stdio MCP 워치독 플러그인과 명시적 역할 라우팅.
- **Gemini Web**(선택 고급 구성): 로컬 Streamable HTTP + OAuth 2.0 PKCE 원격 MCP 게이트웨이 및 9개 샌드박스 도구.

---

## 자율 5단계 실행 루프 및 워크벤치 화면

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Team Up 자율 5단계 실행 루프" width="100%" />
</div>

### 멀티 에이전트 병렬 칸반

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Team Up 멀티 에이전트 병렬 칸반" width="96%" />
</div>

*카드별 독립 Git worktree · `All / Desktop / CLI` 필터 · `Decide — Execute — Review — Accept` 단계 표시줄 및 실시간 캐시 링*

### 코드 Diff 및 교차 모델 적대적 리뷰

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Team Up 코드 Diff 및 독립 적대적 리뷰" width="96%" />
</div>

*읽기 전용 병렬 리뷰(`Codex` 정확성/경합 + `Antigravity` 보안/회귀) · 차단 이슈 발견 시 자동 fail-closed로 병합 중단*

### 계층형 글래스 드로어(할당량 · 캐시 · 보관 · 모바일/Feishu)

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Team Up 계층형 글래스 드로어 및 프로젝트 보관" width="96%" />
</div>

*5탭 프로스트 드로어 · 6개 언어 즉시 전환 · 원클릭 프로젝트 보관/복원 · LAN/Tailscale 모바일 PWA(ETag 304) 및 Feishu 작업 카드*

<details>
<summary>워크벤치 홈 화면 펼치기</summary>
<div align="center">
<img src="docs/assets/en/workbench-home.png" alt="Team Up 워크벤치 홈" width="96%" />
</div>
</details>

---

## 정직한 캐시 원장 · 스마트 라우팅 · 로컬 퍼스트 보안

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up 캐시 원장, 할당량 라우팅 및 보안" width="100%" />
</div>

### 캐시 산정 기준 (Cache Accounting)

캐시 링은 **계측 가능한 CLI 호출의 프롬프트 입력 캐시 적중률**을 표시하며, 전체 요금 절감률이 아닙니다.

- **계산식**(`src/teamupd/telemetry.py`): `known_cache_read / known_total_in` (`granularity == "call"`, `precision != "unknown"`, `input_tokens > 0`인 계측 호출만 집계). 모든 `unknown` 호출과 `session_summary` 행은 분모에서 엄격히 제외됩니다.
- **실측 스냅샷**(`2026-12-17` – `2026-12-24`, 총 `3,714`건 호출):
  - **계측 입력 캐시 적중률**: **`96.94%`** (`125,248,013 / 129,205,079` 토큰)
  - **호출 커버리지**: 계측 호출 **`676 / 3,714`**건(**`18.2%`**); **`3,038`**건의 `unknown` 호출(**`81.8%`**) 제외(`zcode` `session_summary` 33건 및 미보고 디스패치 82건도 제외).
  - **계측 샘플 분포**: `dsh`(`deepseek-v4.1-flash`)가 계측 호출의 **`98.4%`**(`665/676`, 계측 입력 토큰의 `74.2%`, 적중률 `97.10%`), `codex`(`gpt-6.2-sol` / `gpt-6.3-astra`)가 **`1.6%`**(`11/676`, 계측 입력 토큰의 `25.8%`, 적중률 `96.48%`).
  - **제외된 미계측 호스트**: `opencode`(`2,586`건, 주로 `ambiguous_cache_accounting`), `kimicode`(`204`), `geminiweb`(`164`, MCP 미보고), `zcode`(호출 `45` + 요약 `33`), `antigravity`(`3`).
- **비용 표시 투명성**: 미계측·구독형 호스트는 과금 텔레메트리를 제공하지 않으므로(`costComplete: false`), 납품 단위 비용은 추정하지 않고 의도적으로 `null`로 비워 둡니다.

---

## Agent-First CLI

`teamupd`를 실행하면 외부 의존성 없는 JSON CLI(`teamup`)가 자동 배포되어 Codex, Antigravity, OpenCode, Gemini CLI, Cursor 등 어떤 에이전트에서도 병렬 작업을 호출할 수 있습니다:

```bash
# 데몬 상태, 호스트 신뢰도, 추론 강도, 남은 할당량 확인
teamup status

# Git 저장소를 협업 프로젝트로 등록 (반환된 project.project_id 사용)
teamup projects create --name my-app --workspace /path/to/your-git-repo

# 병렬 카드를 한 번에 배정하고 완료까지 대기
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# 마스킹된 Diff 확인 후 병합 (비 turbo 모드)
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

---

## 빠른 시작 및 단계별 사전 요구사항

### 단계별 사전 요구사항

1. **데스크톱 워크벤치(바로 실행)**: [GitHub Releases](https://github.com/tiboman310/team-up/releases/latest)에서 네이티브 Tauri v2 설치 파일 다운로드(시스템 Python 3.11+ 자동 재사용 또는 내장 엔진 사용). 소스/CLI 실행 시 **Python 3.11+**(순수 표준 라이브러리, `pip install` 런타임 의존성 없음) + **Git 2.30+**가 필요합니다.
2. **Coding CLI**: 로컬에 최소 1개 이상의 공식 CLI를 직접 설치하고 로그인해야 합니다(Codex / Antigravity / Gemini CLI / OpenCode / Kimi Code / CodeBuddy / DSH / Z-Code 또는 `~/.teamup/hosts.json` 커스텀 CLI).
3. **Gemini Web Remote MCP(선택 고급 구성)**: Docker 검증 이미지 + HTTPS 터널(예: Tailscale Funnel) + OAuth 2.0 PKCE 설정이 필요합니다(`teamup remote-mcp setup --lang en`).

### 설치 및 실행

```bash
# 방법 A: 한 줄 설치 및 실행
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.ps1 | iex

# 방법 B: uvx로 클론 없이 바로 실행
uvx --from git+https://github.com/tiboman310/team-up.git teamup start --open-browser

# 방법 C: 소스에서 실행
git clone https://github.com/tiboman310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# Gemini Web 선택 고급 설정 마법사 (Tailscale Funnel, 인증, Docker 검증 이미지 자동 진단)
teamup remote-mcp setup --lang en
```

브라우저에서 `http://127.0.0.1:8766`을 열면 바로 사용할 수 있습니다.

### 미서명 바이너리 및 체크섬 검증

v1.0 이전 데스크톱 설치 파일은 현재 코드 서명이 되어 있지 않습니다:

- **macOS**: 현재 `.dmg` / `.app.tar.gz`는 Apple Silicon(`aarch64`) CI 빌드이며 **실제 Mac 기기에서는 아직 수동 검증되지 않았습니다**. Gatekeeper 차단 시 `xattr -cr "/Applications/Team Up.app"`을 실행하세요.
- **Windows**: SmartScreen 경고가 나타나면 **추가 정보 → 실행**을 선택하세요.
- **체크섬 검증**: [Releases](https://github.com/tiboman310/team-up/releases/latest)의 `SHA256SUMS.txt`로 해시를 검증하세요(`sha256sum -c SHA256SUMS.txt` 또는 PowerShell `Get-FileHash`).
- **소스 실행 대안**: 미서명 바이너리 대신 언제든지 `uvx`, 설치 스크립트 또는 `git clone`으로 소스에서 직접 실행할 수 있습니다.

---

## 문서 안내

| 문서 | 설명 |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | 내장 CLI 어댑터, 데스크톱 협업기 및 선언형 커스텀 확장 매트릭스 |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini Web 원격 MCP 게이트웨이 연동 가이드 (Tailscale Funnel + OAuth 2.0 PKCE) |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Web / Desktop Worker 연동 프로토콜 v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | 모바일 LAN QR / Tailscale PWA 및 Feishu 봇 설정 가이드 |
| [docs/START-STOP.md](docs/START-STOP.md) | Windows / macOS / Linux 실행·중지·핫 리로드·문제 해결 |
| [docs/DESIGN.md](docs/DESIGN.md) | 단일 프로세스 엔진, SQLite 상태 머신, DAG 병렬 및 적대적 리뷰 설계 |
| [docs/SECURITY.md](docs/SECURITY.md) | 로컬 퍼스트 보안 경계, 크로스 프레임 마스킹 및 위협 모델 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 릴리스 이력 및 단일 진실 로드맵 (현재 기준선 `v0.9.2`) |

## 라이선스

Source-available · [MITNC-1.0](LICENSE)(`LicenseRef-MITNC-1.0`) 라이선스 · 서드파티 고지는 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)를 참고하세요.
