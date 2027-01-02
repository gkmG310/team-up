<div align="center">

# Team Up

**로컬 AI 코딩 도구를 한 팀으로: 독립 브랜치·자동 테스트·교차 검토 후 병합**

[![Version](https://img.shields.io/badge/version-v0.9.4-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.ko.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Win%20%26%20macOS%20App%20%7C%20Linux%20CLI-0ea5e9?style=flat-square)](https://github.com/gkmG310/team-up/releases/latest)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[English](README.md) · [简体中文](README.zh-CN.md) · [日本語](README.ja.md) · **한국어** · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/teamup-demo.gif" alt="Team Up 28초 멀티 에이전트 실행 데모" width="96%" />

*28초 실사 데모 · 10개 도구 연동(내장 CLI 8종 + 커스텀 · Kimi Work · Gemini Web) · 6개 언어 데스크톱 앱*

</div>

> **연결 방식**: PC에 설치된 공식 CLI와 공식 Remote MCP만 직접 호출합니다 — 토큰 추출, 바이너리 변조, 프록시 중계, 브라우저 크롤링을 하지 않습니다.
> 로컬 `cc-switch` 잔여량 조회는 설치된 경우에만 읽기 전용으로 켜집니다(`TEAMUP_QUOTA_PROVIDER=none`으로 완전 해제).

---

## 함께 쓸 수 있는 도구 (10종)

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 10개 도구 연동" width="100%" />
</div>

- **내장 CLI 8종 + 커스텀**: Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code. 다른 CLI도 `~/.teamup/hosts.json`에 적으면 바로 연결됩니다.
- **Kimi Work 데스크톱**: 작업이 배정될 때만 깨어나고, 대기 중에는 한도를 쓰지 않습니다.
- **Gemini Web (선택)**: 지정한 프로젝트 폴더만 안전하게 수정합니다.

---

## 작동 방식

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Team Up 5단계 작업 흐름" width="100%" />
</div>

- **파일 충돌 없음**: 카드마다 별도 브랜치에서 맡은 파일만 수정합니다.
- **자동 테스트**: 테스트를 통과해야 완료로 인정합니다.
- **다른 AI가 먼저 검토**: 문제가 나오면 병합을 자동으로 멈춥니다.

### 병렬 보드

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Team Up 병렬 보드" width="96%" />
</div>

*여러 카드를 동시에 실행 · 전체 / 데스크톱 / CLI 필터 · 진행 상태와 캐시 한눈에 확인*

### 변경 비교와 교차 검토

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Team Up 코드 변경 비교와 교차 검토" width="96%" />
</div>

*Codex는 로직과 동시성, Antigravity는 보안과 회귀를 점검. 차단 이슈가 있으면 자동 일시정지*

### 한도와 설정

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Team Up 한도, 캐시, 프로젝트 보관" width="96%" />
</div>

*한도·캐시 내역·프로젝트 보관을 한 서랍에 · 6개 언어 전환 · 휴대폰 QR로 진행 확인*

<details>
<summary>홈 화면 보기</summary>
<div align="center">
<img src="docs/assets/en/workbench-home.png" alt="Team Up 홈 화면" width="96%" />
</div>
</details>

---

## 캐시 수치 솔직 공개

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up 캐시 통계, 라우팅, 로컬 보안" width="100%" />
</div>

- **전체 요금 절감이 아니라 입력 캐시율**: `96.94%`는 캐시 수치를 보고하는 CLI 호출에서 반복 입력이 캐시에 적중한 비율입니다(`known_cache_read / known_total_in` = `125,248,013 / 129,205,079` 토큰).
- **측정된 호출만 집계**(`2026-12-17` – `2026-12-24`, 총 `3,714`건): 집계 대상은 **`676`건(`18.2%`)**이며, 미보고 **`3,038`건(`81.8%`)**은 추정하지 않고 제외했습니다(요약 33건·미보고 실행 82건도 제외).
- **676건 구성**: `98.4%` DSH(`deepseek-v4.1-flash`, `97.10%`), `1.6%` Codex(`gpt-6.2-sol` / `gpt-6.3-astra`, `96.48%`). 제외된 `3,038`건에는 미계측 호스트(OpenCode, Kimi Code, Gemini Web, Z-Code, Antigravity)와 DSH/Codex의 미확인 호출 `36`건이 포함됩니다.
- **비용은 추측하지 않음**: 정액제·미보고 도구는 단가 정보가 없어(`costComplete: false`) 작업당 비용은 비워 둡니다(`null`).

---

## CLI로 바로 호출

실행하면 `teamup` 명령이 자동 준비되어 Codex, Antigravity, OpenCode, Gemini CLI, Cursor 등 어떤 에이전트에서도 병렬 작업을 맡길 수 있습니다:

```bash
# 도구 상태와 잔여 한도 확인
teamup status

# 로컬 Git 저장소 등록 (반환된 project.project_id 사용)
teamup projects create --name my-app --workspace /path/to/your-git-repo

# 병렬 작업 배정 후 완료까지 대기
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# 변경 내용 확인 후 병합 (비 turbo 모드)
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

---

## 시작하기

### 필요한 것

1. **데스크톱 앱(Windows / macOS)**: [GitHub Releases](https://github.com/gkmG310/team-up/releases/latest)에서 설치하면 바로 실행됩니다. (Linux 포함 CLI/소스 실행 시 **Python 3.11+**과 **Git 2.30+**만 필요, `pip install` 없음.)
2. **AI CLI**: 공식 CLI를 로컬에 1개 이상 설치하고 로그인하세요(또는 `~/.teamup/hosts.json`에 추가).
3. **Gemini Web (선택)**: HTTPS 터널(예: Tailscale Funnel)만 있으면 되며 **Docker는 선택 사항**입니다(`teamup remote-mcp setup --lang en`). Docker가 설치되어 실행 중이면 `geminiweb` 코드 검증이 오프라인 Docker 컨테이너에서 자동 실행되고, Docker가 없으면 카드의 로컬 Git worktree 안에서 사전 승인된 `verifyCommands`만 직접 실행하도록 자동 전환됩니다. 엄격한 Docker 전용 격리가 필요하면 `TEAMUP_REMOTE_VERIFY_MODE=docker`를 설정하세요(`host`는 Docker 확인 생략, 기본값 `auto`).

### 명령어로 실행

```bash
# 방법 A: 한 줄 설치 및 실행
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.ps1 | iex

# 방법 B: uvx로 바로 실행 (clone 불필요)
uvx --from git+https://github.com/gkmG310/team-up.git teamup start --open-browser

# 방법 C: 소스에서 실행
git clone https://github.com/gkmG310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# 선택: Gemini Web 설정 마법사
teamup remote-mcp setup --lang en
```

브라우저에서 `http://127.0.0.1:8766`을 열면 됩니다.

### 설치 파일 안내

v1.0 이전 데스크톱 설치 파일은 현재 코드 서명이 없습니다:

- **macOS**: Apple Silicon(`aarch64`) `.dmg`는 실제 Mac 기기에서 동작 검증을 마쳤습니다(Apple 공증 미적용). 첫 실행 시 차단되면 `xattr -cr "/Applications/Team Up.app"`을 실행하세요.
- **Windows**: SmartScreen 경고가 뜨면 **추가 정보 → 실행**을 누르세요.
- **Linux**: 위의 `uvx`, `pip` 또는 설치 스크립트로 실행하세요(CLI + 웹 UI, v0.9.4에서는 Linux 데스크톱 설치 파일 미제공).
- **해시 확인**: [Releases](https://github.com/gkmG310/team-up/releases/latest)의 `SHA256SUMS.txt`로 파일을 검증하세요(`sha256sum -c SHA256SUMS.txt` 또는 PowerShell `Get-FileHash`).
- **소스 실행**: 미서명 설치 파일 대신 위의 `uvx`, 스크립트, `git clone`으로 바로 실행할 수 있습니다.

---

## 문서

| 문서 | 내용 |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | 지원 도구 목록과 커스텀 연결 |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini Web 연결 방법 |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | 웹·데스크톱 워커 프로토콜 v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | 휴대폰 확인과 Feishu 봇 |
| [docs/START-STOP.md](docs/START-STOP.md) | 실행·중지 및 문제 해결 |
| [docs/DESIGN.md](docs/DESIGN.md) | 내부 구조와 리뷰 방식 |
| [docs/SECURITY.md](docs/SECURITY.md) | 로컬 안전 경계와 마스킹 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 릴리스 기록과 로드맵 (현재 기준선 `v0.9.4`) |

## 라이선스

Source-available · [MITNC-1.0](LICENSE)(`LicenseRef-MITNC-1.0`) 라이선스 · 서드파티 고지는 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)를 참고하세요.
