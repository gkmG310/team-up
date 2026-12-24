<div align="center">

# Team Up

**웹, 데스크톱, 로컬의 모든 AI CLI를 병렬·검증 가능·관측 가능한 하나의 엔지니어링 팀으로**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.ko.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![License](https://img.shields.io/badge/License-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · [日本語](README.ja.md) · **한국어** · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/en/workbench-home.png" alt="Team Up Apple Stack-Glass 워크벤치 홈" width="96%" />

*Apple Stack-Glass 계층형 워크벤치 · 기본 내장 6개 언어 UI(`zh-CN / en / ja / ko / es / de`) · 100% Rust Tauri v2 데스크톱 · 11종 에이전트 통합 · 실시간 호출 단위 캐시 적중률 링*

</div>

---

## 11종 에이전트 통합 매트릭스: Kimi Work + Gemini Web + 9대 CLI

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 11종 에이전트 통합 생태계" width="100%" />
</div>

> **추가 API 중계 비용 없음 · 클라우드 종속 없음**: 기존 구독을 그대로 재사용하며, **Gemini Web**(원격 MCP 게이트웨이 + OAuth 2.0 PKCE + 9개 샌드박스 도구)과 **Kimi Work 데스크톱**(무토큰 Stdio MCP 워치독)까지 동일한 독립 Git worktree 병렬 파이프라인에 통합합니다.

---

## 완전 자동 5단계 실행 루프

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Team Up 완전 자동 5단계 실행 루프" width="100%" />
</div>

### 멀티 에이전트 병렬 칸반 (Gemini Web + Kimi Work + CLI 동시 진행)

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Team Up 멀티 에이전트 병렬 칸반" width="96%" />
</div>

*카드별 독립 Git worktree · `All / Desktop / CLI` 필터 · `Decide — Execute — Review — Accept` 단계 표시줄 및 실시간 캐시 적중률 링*

### 코드 Diff 및 이중 관점 적대적 리뷰

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Team Up 코드 Diff 및 독립 적대적 리뷰" width="96%" />
</div>

*읽기 전용 병렬 리뷰(`Codex` 정확성/경합 + `Antigravity` 보안/회귀) · 차단 이슈 발견 시 자동 fail-closed로 병합 중단*

---

## 정직한 캐시 원장 · 스마트 라우팅 · 로컬 퍼스트 보안

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up 캐시 원장, 할당량 라우팅 및 보안" width="100%" />
</div>

### 계층형 글래스 드로어: 할당량 · 캐시 · 작업 및 프로젝트 보관

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Team Up 계층형 글래스 드로어 및 프로젝트 보관" width="96%" />
</div>

*배경 블러 퇴장 · 5탭 프로스트 드로어 · 6개 언어 즉시 전환(简体中文 / English / 日本語 / 한국어 / Español / Deutsch) · 원클릭 프로젝트 폴더 보관/복원 · LAN/Tailscale 모바일 PWA(ETag 304 즉시 로드) 및 Feishu 작업 알림 카드*

---

## Agent-First CLI: 어떤 Coding Agent에서도 한 줄로 병렬 실행

`teamupd`를 실행하면 외부 의존성 없는 JSON CLI(`teamup`)가 자동 배포되어 Claude Code, Codex, Antigravity, OpenCode, Cursor 등 모든 에이전트의 병렬 실행 엔진으로 활용할 수 있습니다.

```bash
# 데몬 상태, 호스트 신뢰도, 추론 강도, 남은 할당량 확인
teamup status

# Git 저장소를 협업 프로젝트로 등록 (반환된 project.project_id 사용)
teamup projects create --name my-app --workspace /path/to/your-git-repo

# 병렬 카드를 한 번에 배정하고 완료까지 대기
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# 민감정보가 마스킹된 Diff 확인 후 병합 (비 turbo 모드)
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

---

## 10초 빠른 시작 (데스크톱 설치 파일 / 한 줄 설치 / `uvx`)

> **데스크톱 앱 (설치 즉시 실행)**: [GitHub Releases](https://github.com/tiboman310/team-up/releases/latest)에서 Windows / macOS / Linux 네이티브 설치 파일을 내려받으세요(100% Rust Tauri v2 셸 + 듀얼 트랙 엔진: 시스템 Python 3.11+ 자동 재사용 또는 내장 독립 엔진 자동 실행).
>
> **CLI / 웹 워크벤치**: **Python 3.11+**(순수 표준 라이브러리, 외부 `pip install` 불필요) + **Git 2.30+** + 로그인된 호스트 1개 이상(CLI / Kimi Work / Gemini Web)만 있으면 됩니다.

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

# Gemini Web 2분 설정 마법사 (Tailscale Funnel, 인증, Docker 검증 이미지 자동 진단)
teamup remote-mcp setup --lang en
```

브라우저에서 `http://127.0.0.1:8766`을 열면 바로 사용할 수 있습니다. `~/.teamup/hosts.json`으로 원하는 헤드리스 CLI를 선언적으로 확장할 수 있습니다.

---

## 문서 안내

| 문서 | 설명 |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | 내장 CLI 어댑터, 데스크톱 협업기 및 선언형 커스텀 확장 매트릭스 |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini Web 원격 MCP 게이트웨이 연동 가이드 (Tailscale Funnel + OAuth 2.0 PKCE) |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Web / Desktop Worker 오픈 연동 프로토콜 v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | 모바일 LAN QR / Tailscale PWA 및 Feishu 봇 설정 가이드 |
| [docs/START-STOP.md](docs/START-STOP.md) | Windows / macOS / Linux 실행·중지·핫 리로드·문제 해결 |
| [docs/DESIGN.md](docs/DESIGN.md) | 단일 프로세스 엔진, SQLite 상태 머신, DAG 병렬 및 적대적 리뷰 설계 |
| [docs/SECURITY.md](docs/SECURITY.md) | 로컬 퍼스트 보안 경계, 크로스 프레임 마스킹 및 위협 모델 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 릴리스 이력 및 단일 진실 로드맵 (현재 기준선 `v0.9.2`) |

## 테스트 및 라이선스

```bash
# macOS / Linux
PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py"

# Windows (PowerShell)
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests -p "test_*.py"
```

[MITNC-1.0](LICENSE) 라이선스(`LicenseRef-MITNC-1.0`)로 배포됩니다 · 서드파티 고지는 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)를 참고하세요.
