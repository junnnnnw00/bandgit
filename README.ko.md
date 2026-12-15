# 🎸 bandgit (한국어 안내)

[![CI](https://github.com/junnnnnw00/bandgit/actions/workflows/ci.yml/badge.svg)](https://github.com/junnnnnw00/bandgit/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/junnnnnw00/bandgit)](https://github.com/junnnnnw00/bandgit/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**macOS GarageBand (`.band`) 프로젝트를 git처럼 버전 관리·클라우드 경량 동기화·락 기반 협업·트랙/오디오 diff까지 한 번에 해결하는 오픈소스 도구입니다.**

[🇺🇸 English README](README.md) · [🔬 `ProjectData` 바이너리 분석 문서](docs/format.md) · [🤝 기여 가이드](CONTRIBUTING.md)

![bandgit demo](assets/demo.gif)

---

## 실측 저장 공간 절약 & 속도 벤치마크

실제 **1.24 GB** GarageBand 10.4.15 프로젝트(`meaningful_stone.band`, 9트랙, 165 MB WAV 스템 8개, 7분 38초)로 **10개 믹스 버전**을 저장했을 때의 실측 결과입니다:

| 방식 (10개 버전 기준) | 저장 용량 | 절감 효과 | 증분 저장 속도 | 트랙 설정 Diff |
|---|---:|---:|---:|---|
| `.band` 폴더 통복사 (`v1..v10`) | **12.36 GB** | 1.0x | 수십 초 | 없음 |
| Git + Git LFS | **~12.4 GB** (+ LFS 과금) | ~1.0x | 수 초~수 분 | 없음 |
| **`bandgit` 로컬 중복 제거 저장소** | **0.98 GB** (**92.1% 절약!**) | **12.68x 중복 제거** | **평균 68.7 ms** | 볼륨·팬·뮤트·플러그인·EQ·리전·LUFS |
| **`bandgit` GitHub 메타데이터 저장소** | **432.4 KB** (10커밋 전체) | **29,000배 경량** | 즉시 푸시 | 커밋 로그 + 협업 락 |
| **클라우드(R2) 푸시 후 `prune-local`** | **< 2 MB** 로컬 히스토리 | **무료 송신(R2)** | 필요 스템만 Lazy Fetch | 오프라인 diff/로그 유지 |

---

## 왜 만들었나요?

GarageBand의 `.band` 파일은 겉으로는 파일 하나처럼 보이지만 실제로는 **수 GB의 불변 WAV 오디오 스템**과 **저장할 때마다 바뀌는 약 660 KB의 `ProjectData` 바이너리**가 함께 들어 있는 macOS 패키지 폴더입니다.

- **Git / Git LFS**: 오디오 파일 때문에 용량과 비용이 폭증하고, 믹스 설정 변경(diff)을 볼 수 없습니다.
- **iCloud Drive**: 동기화만 되고 버전 기록·브랜치·안전한 되돌리기가 없습니다.
- **Splice Studio**: 서비스가 종료되었습니다.

**`bandgit`의 핵심 기능:**

1. **중복 제거 스냅샷 (restic 방식)** — 4 MiB SHA-256 청크 중복 제거로 1.2 GB 프로젝트의 버전을 여러 개 만들어도 추가 용량은 매 저장당 수백 KB 수준이며, 증분 스냅샷은 **0.1초 미만**입니다. (`Undo Data.nosync` 자동 제외)
2. **클라우드 저장 + 오디오 Lazy Fetch** — 무거운 오디오 청크는 저렴한 S3 호환 객체 저장소(**Cloudflare R2**, AWS S3, MinIO 등)에 올리고, 가벼운 커밋 메타데이터와 락 정보만 **GitHub**에 저장합니다. `MetaData.plist`를 읽어 현재 버전이 실제로 쓰는 오디오만 받아오므로 로컬 용량을 아낄 수 있습니다.
3. **트랙 설정 Diff & 오디오 바운스 A/B 비교** — `ProjectData`를 읽기 전용으로 해석해 트랙별 볼륨(+ dB), 팬(`L64..C..R63`), 뮤트, 플러그인/프리셋, EQ/리전/오토메이션 변경을 보여주고, 바운스 오디오의 **LUFS · True Peak · 저/중/고역 레벨 · 스테레오 폭**을 수치와 A/B 플레이어로 비교합니다.
4. **자동 스냅샷 + 원클릭 되돌리기 + GarageBand 플로팅 HUD** — GarageBand에서 `Cmd+S`를 누를 때마다 자동 스냅샷을 남기고(`bandgit watch` / `launchd`), **전체 저장 / ★ 마일스톤** 필터링과 안전한 되돌리기(`bandgit undo`, 복원 전 자동 안전 백업), 그리고 **GarageBand 창 옆에 자동으로 따라다니는 macOS 네이티브 플로팅 HUD (`bandgit hud`)**를 제공합니다!

---

## 설치 (한 줄)

```bash
# Homebrew (macOS 권장 — 실설치 검증 완료)
brew install junnnnnw00/tap/bandgit

# 또는 pipx
pipx install "bandgit[all] @ git+https://github.com/junnnnnw00/bandgit.git"

# 또는 pip
pip install "bandgit[all] @ git+https://github.com/junnnnnw00/bandgit.git"
```

---

## 빠른 시작

```bash
# 1. 프로젝트 트랙/볼륨/팬/플러그인 상태 확인 (원본 수정 안 함)
bandgit inspect ~/Music/GarageBand/meaningful_stone.band

# 2. 버전 관리 초기화 (옆에 meaningful_stone.bandgit/ 생성, 원본 .band 보존)
bandgit init ~/Music/GarageBand/meaningful_stone.band -m "초기 믹스"

# 3. GarageBand 옆에 플로팅 HUD + Cmd+S 자동 스냅샷 실행!
bandgit hud ~/Music/GarageBand/meaningful_stone.band

# 4. 변경점 비교 (파일 + 트랙 설정 + 바운스 LUFS/EQ)
bandgit diff -p ~/Music/GarageBand/meaningful_stone.band

# 5. 마일스톤 커밋 & 바운스 첨부
bandgit snap -p ~/Music/GarageBand/meaningful_stone.band -m "드럼 볼륨 정리" --bounce mix_v2.wav

# 6. 한 줄로 안전하게 직전 버전 되돌리기 (복원 전 현재 상태 자동 백업)
bandgit undo -p ~/Music/GarageBand/meaningful_stone.band
```

---

## 클라우드(Cloudflare R2 + GitHub) 및 협업 설정

자격 증명은 **절대 코드나 저장소(`project.json`)에 저장하지 않고** macOS 키체인 또는 환경 변수에서만 읽습니다.

```bash
# 1. macOS 키체인에 R2/S3 키 저장 (최초 1회)
bandgit auth set-s3

# 2. 전역 기본 R2 버킷 등록 (최초 1회 — 이후 모든 `bandgit init` / `bandgit hud`에 자동 적용!)
bandgit config set-default-remote \
  --s3-endpoint https://<account-id>.r2.cloudflarestorage.com \
  --s3-bucket garageband-chunks

# 3. 새 프로젝트는 그냥 `bandgit hud` 한 줄이면 자동 초기화 + R2 연결 + HUD 실행 완료!
bandgit hud ~/Music/GarageBand/new_song.band

# 4. (선택) GitHub 메타데이터 저장소 연결 후 업로드 및 로컬 오디오 캐시 정리
bandgit remote set -p ~/Music/GarageBand/meaningful_stone.band \
  --git-url https://github.com/<아이디>/meaningful-stone-meta.git
bandgit push -p ~/Music/GarageBand/meaningful_stone.band
bandgit prune-local -p ~/Music/GarageBand/meaningful_stone.band

# 5. 협업: 락 잡고 작업 시작 → 끝나면 스냅샷+푸시+락 해제
bandgit checkout-lock -p ~/Music/GarageBand/meaningful_stone.band -m "드럼 믹싱 중"
bandgit checkin -p ~/Music/GarageBand/meaningful_stone.band -m "드럼 믹싱 완료"
```

---

## 안전 원칙

- **바이트 단위 안전 복원**: `ProjectData` 파서는 비공식 포맷을 읽기 전용으로만 해석합니다. GarageBand 업데이트로 알 수 없는 덩어리가 생겨도 스냅샷과 복원은 100% 바이트 단위로 안전합니다.
- **원본 보호**: 실험과 미리보기 복원은 `--to preview.band`로 APFS 클론에 복원할 수 있습니다.

MIT License © 2026 Junwoo Hong
