# moni-pod

[![CI](https://github.com/reddol18/moni_pod/actions/workflows/ci.yml/badge.svg)](https://github.com/reddol18/moni_pod/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
![Platforms](https://img.shields.io/badge/tested-Linux%20%7C%20Windows%20%7C%20macOS-informational.svg)
[![Claude Code plugin](https://img.shields.io/badge/Claude%20Code-plugin-d97757.svg)](https://code.claude.com/docs/en/plugins)

[English](README.md) | **한국어**

AI 에이전트가 RunPod이나 Modal GPU 요금을 쌓지 못하게 하는 Claude Code 플러그인입니다.
RunPod에서는 Pod의 시작과 종료를 사용자가 명령으로 직접 하고, 에이전트가 Pod를 만들거나 켤 수 있는 다른 경로는 잠급니다.
각 Pod는 합의한 시간이 지나면 PC가 꺼져 있어도 스스로 정지합니다.
Modal에서는 `/moni-pod:modal-run`으로 시작하는 실행마다 사용자 승인이 필요하고, 장부와 세션 예산에 기록됩니다.
컨테이너는 스스로 멈춥니다. 둘 다 설정돼 있으면 `/moni-pod:gpu-advise`가 계획에 맞는 더 싼 쪽을 알려 줍니다.

```
/moni-pod:gpu-list 24           # 24 GB 이상 GPU 재고, 시간당 요금, 잔액으로 쓸 수 있는 시간
/moni-pod:gpu-estimate image-flux-dev-1024 10   # 재고 있는 GPU 중 결과물 1개당 가장 싼 것과 대기 시간
/moni-pod:gpu-advise image-flux2-klein-4b-1024 37   # 이 계획엔 RunPod과 Modal 중 어디가 나은지, 몇 개부터 바뀌는지
/moni-pod:gpu-start 4090 2h     # 견적 -> 사용자 확인 -> 2시간 뒤 자동 정지하는 Pod 시작
/moni-pod:gpu-status            # 켜진/정지된 Pod, 남은 시간, 누적 요금, 정지 후에도 나가는 디스크 요금, SSH 주소
/moni-pod:gpu-extend pod-1 1h   # 자동 정지 시각 연장 (추가 비용 먼저 확인)
/moni-pod:gpu-stop pod-1        # "결과 파일 회수했나?" -> 정지 또는 삭제 -> 최종 요금과 청구액 대조
/moni-pod:modal-run app.py      # Modal: GPU·예상 시간·예상 $ -> 사용자 확인 -> `modal run`, 장부 기록·예산 반영
```

## 왜 만들었나

에이전트가 대화만으로 클라우드 GPU를 켤 수 있게 되면(RunPod 공식 Claude Code 플러그인이 바로 그 기능입니다),
비용은 더 이상 도구 호출 한 번에 붙어 있지 않습니다. Pod 생성 호출 자체는 $0입니다. 돈은
**Pod가 켜져 있는 시간만큼** 쌓이는데, 그 시간을 관리하는 장치가 없습니다.

| 기존 도구 | 하는 일 | 비어 있는 곳 |
|---|---|---|
| [RunPod 공식 Claude Code 플러그인](https://github.com/runpod/runpod-plugins-official) | 스킬 + 호스팅 MCP: Pod 생성·정지·삭제, 가격·지출 조회 | 에이전트가 스스로 GPU를 켤 수 있고, 지출을 막는 장치는 없음 |
| [Runpod Idle Pod Monitor](https://github.com/runpod/Runpod-Idle-Pod-Monitor) | CPU·GPU·메모리 사용률이 낮게 유지되면 Pod 정지 | 사용률만 봄. 바쁘지만 필요 없는 Pod는 계속 과금되고, 예산·소유자 개념이 없음 |
| 호출 단위 에이전트 예산 가드 | 도구 호출 1회의 비용으로 차단 | 생성 호출은 $0이라 시간에 비례하는 지출은 원리상 못 막음 |
| RunPod `stopAfter` | 정한 시각에 Pod를 정지하려던 기능 | 동작하지 않아 제거됨 ([runpod/runpodctl PR 330](https://github.com/runpod/runpodctl/pull/330)) |
| [aniket-desh/agents](https://github.com/aniket-desh/agents) | RunPod + Claude Code 개인 설정. 사용 한도 장부와 감시 프로세스 | 설치 가능한 플러그인 형태가 아님 |

moni-pod는 이 도구들이 비워 둔 곳, 즉 에이전트가 쓰는 Pod의 **수명**을 맡습니다. 시작과 최대 비용을
사용자가 합의하고, 켜져 있는 동안 지출을 기록하고, 종료와 정산은 사용자가 직접 합니다. 유휴 감지는
만들지 않았습니다. 그 용도로는 공식 Idle Monitor를 쓰면 됩니다.

## 동작 방식

1. **시작과 종료는 사용자가 직접 합니다.** `/gpu-start`, `/gpu-stop`, `/gpu-extend`는 모델이 호출할 수 없습니다.
   사용자가 입력하면 1회용 승인 토큰이 발급되고, 견적을 보여 준 뒤 확인을 받습니다.
2. **훅은 판단하지 않고 잠그기만 합니다.** RunPod MCP, `runpodctl`, 셸에서 직접 부르는 REST/GraphQL을 통한
   생성·시작·수정·삭제는 토큰이 없으면 거부됩니다. 지출이 생기는 호출에는 Claude Code 자체 권한 확인 창도
   한 번 더 뜹니다. `bypassPermissions`, `auto`를 포함한 모든 권한 모드에서 동작하는 것을 확인했습니다.
3. **최후 방어선은 Pod 안에 있습니다.** Pod의 시작 명령을 타이머로 감싸서, 합의한 시간(TTL)이 지나면 Pod가
   스스로 정지합니다. PC나 Claude Code가 꺼져 있어도 동작합니다. 기본 2시간, 상한 8시간, 세션 예산 $2이며
   모두 설정에서 바꿀 수 있습니다. 타이머 스크립트는 명령줄이 아니라 환경변수로 넘기므로, Pod 안에서
   `pkill -f curl` 같은 정리 명령을 써도 타이머가 같이 죽지 않습니다.
4. **자동 삭제는 없습니다.** 삭제는 `/gpu-stop`에서 결과 파일을 회수했는지 답한 뒤에만 합니다.
5. **정지해도 요금이 0은 아닙니다.** 정지한 Pod도 디스크 요금이 나갑니다. 상태 화면, 세션 시작 알림,
   상태줄에서 얼마가 얼마 동안 나가고 있는지 보여 줍니다.

개발 중 실제 Pod로 측정한 결과, 장부 추정치와 실제 청구액의 차이는 **0.4%** 였습니다
(Pod 7개, 실제 $0.1003 / 추정 $0.1007). TTL 자동 정지, 정지, 삭제, 재시작, 연장도 각각 실제 Pod로 확인했습니다.

## 설치

필요한 것: [Claude Code](https://claude.com/claude-code), [uv](https://docs.astral.sh/uv/), Python 3.11 이상,
RunPod API 키.

Claude Code에서:

```
/plugin marketplace add reddol18/moni_pod
/plugin install moni-pod@moni-pod
```

키는 moni-pod가 찾을 수 있는 곳에 둡니다. 예: `~/.moni_pod/.env`

```
RUNPOD_API_KEY=your-key
```

찾는 순서: 환경변수 `RUNPOD_API_KEY` → 플러그인 폴더의 `.env` → `~/.moni_pod/.env` → 작업 폴더 →
Claude 프로젝트 폴더.

업데이트: 터미널에서 `claude plugin update moni-pod@moni-pod`. 이미 켜져 있는 세션은
시작할 때 읽은 명령 정의를 계속 쓰므로, 업데이트 후 `/reload-plugins`를 실행하세요(재시작은 필요 없음).
업데이트로 새로 생긴 슬래시 명령(예: 0.3.0의 `/moni-pod:modal-run`)은 그 전까지 보이지 않습니다.

**RunPod 계정에서는 Auto-Pay를 꺼 두세요.** 선불 크레딧에 Auto-Pay를 끄면 최대 손실은 잔액까지입니다.
잔액이 $0이 되면 RunPod가 Pod를 정지합니다(네트워크 볼륨이 없는 Pod는 삭제됨). RunPod의 지출 한도
(기본 시간당 $80)는 견적과 상태 화면에 참고로만 표시합니다. 사용자가 낮출 수 없는 값입니다
([RunPod 결제 문서](https://docs.runpod.io/accounts-billing/billing)).

### 선택 사항

- **`/gpu-extend`는 대화형 입력 없이 되는 SSH가 필요합니다.** 암호 없는 키나 ssh-agent에 올린 키를 쓰세요.
  로컬 공개키(`~/.ssh/id_ed25519.pub` 등)를 각 Pod에 넣으며 RunPod 계정 설정은 바꾸지 않습니다.
  넣지 않으려면 `--no-local-ssh-key`. Windows에서는 내장 OpenSSH(`C:\Windows\System32\OpenSSH\ssh.exe`)를
  쓰며 `MONI_POD_SSH`로 바꿀 수 있습니다.
- **상태줄** (플러그인이 직접 설정할 수 없어 `~/.claude/settings.json`에 추가):
  ```json
  { "statusLine": { "type": "command", "command": "uv run --quiet --project <plugin dir> moni-pod statusline", "refreshInterval": 60 } }
  ```
  출력 예: `moni_pod: GPU 1 on $0.13/h, next stop 36m | 1 stopped $0.13/day (1 old!)`. 과금 중인 것이 없으면 아무것도 표시하지 않습니다.
  상태줄은 RunPod를 조회하지 않습니다. 자동 정지 시각이 지난 Pod는 `1 past auto-stop (unverified)`로 표시합니다.
- **세션 알림**: 세션이 끝나면 OS 알림(Windows 토스트, macOS, Linux `notify-send`)이 뜹니다. 다음 세션을 시작하면
  먼저 열린 Pod를 RunPod에 조회(읽기만)해서 다른 곳(TTL, 웹 콘솔)에서 일어난 정지·삭제를 기록에 반영한 뒤,
  켜진 Pod와 디스크 요금이 나가는 정지 Pod 목록을 보여 줍니다. 자동 정지 시각이 지났는데 RunPod에서 아직 켜져 있는
  Pod는 "TTL 정지 실패"로 경고합니다. RunPod에 연결하지 못하면 "ledger only"로 표시하고, 자동 정지 시각이 지난 Pod는
  "정지됐을 가능성 높음, 확인 안 됨"으로 보여 주며 추정 요금도 그 시각까지만 셉니다. 둘 다 알리기만 하고, 정지나
  삭제는 하지 않습니다.

## Modal

moni-pod는 [Modal](https://modal.com) 실행(초 단위 과금 서버리스 GPU)도 다룹니다
([ADR-0012](docs/adr/0012-modal-backend.md)). 필요한 것: PATH에 있는 `modal` CLI, 사용자가 직접 자기 터미널에서
한 `modal setup`. moni-pod는 `~/.modal.toml`이 있는지만 확인하고, 읽거나 출력하거나 복사하지 않습니다.

| 항목 | RunPod | Modal |
|---|---|---|
| 가격·결과물당 비용 | `/moni-pod:gpu-list`, `/moni-pod:gpu-estimate` (실시간) | `--backend modal\|all` (날짜 붙은 고정 표) |
| 이 계획엔 어느 쪽 | `/moni-pod:gpu-advise` (`moni-pod advise`, 읽기 전용) | 같은 명령 |
| 사용자 승인 후 시작 | `/moni-pod:gpu-start` (견적, 1회용 토큰) | `/moni-pod:modal-run` (요약, 그 실행 하나에만 묶이는 1회용 토큰) |
| 세션 예산 | 공용: RunPod Pod + Modal 실행 | 공용 |
| 장부와 `/moni-pod:gpu-status` | Pod | Modal 실행 (앱 id, GPU, 시간, 추정치, 청구액) |
| 청구액 | `moni-pod reconcile` (RunPod 청구) | `moni-pod reconcile` (`modal billing report --json`) |
| 자동 정지 | Pod 안 TTL 타이머 | 필요 없음: 컨테이너가 스스로 내려감 |
| 에이전트가 직접 실행 | 거부 | `modal run/deploy/serve/shell`은 매번 사용자에게 물음 |

`/moni-pod:modal-run <script.py> [-- 인자]`: 에이전트가 승인 요약(`moni-pod modal-run ... --dry-run`)을 보여 줍니다.
GPU(스크립트의 `gpu="..."` 또는 `--gpu`), 예상 시간과 비용(`--workload`/`--count`로 직접 잰 Modal 시간(M) 또는
가정값(A)을 쓰거나 `--minutes`), 남은 세션 예산이 나옵니다. 이 요약이 1회용 승인을 그 실행 하나에 묶습니다.
다른 스크립트, 내용이 바뀐 스크립트, 다른 인자, 다른 GPU는 거부됩니다. 사용자가 확인하면 moni-pod가 사용자의
`modal run`을 실행하고 출력을 그대로 흘려 보냅니다(대시보드 URL의 워크스페이스 이름은 가림). 앱 id·시작·끝·종료
상태를 기록하고(Ctrl+C는 중단으로 기록), `moni-pod reconcile`이 청구액을 읽기 전까지 추정치를 세션 예산에
넣습니다. Modal 청구액은 실행 뒤 한동안 조금씩 늘어나므로, 뒤의 reconcile이 같은 값을 다시 볼 때(실행 후 1시간
이상) 또는 24시간이 지날 때까지 "잠정"으로 표시합니다. 스크립트에 `timeout=`이 없거나(Modal 기본 300초 적용)
`scaledown_window`가 60초를 넘으면 요약에 경고가 붙습니다. 카드로 청구되지 않게 Modal 워크스페이스 사용 한도를
$30로 낮춰 두세요.

추정치는 스크립트에 적힌 `scaledown_window`를 쓰고, `timeout`은 함수 호출 한 번의 상한(GPU $/초 × timeout × GPU 수)으로
보여 줍니다. 둘 다 스크립트를 import하지 않고 글자로만 읽습니다: 숫자, 같은 파일의 상수, 같은 폴더 모듈의 상수
(`klein_bench.py`의 `kb.SCALEDOWN_SEC`). 읽지 못하면 요약에 그렇게 적고 Modal 기본값(scaledown 60초)을 씁니다.
`moni-pod estimate --backend modal|all --script <app.py>`도 Modal 행에 같은 값을 씁니다. 스크립트가 로컬 파일(작업
목록, 프롬프트 등)을 읽는다면 `--input <경로>`(여러 번 가능)로 넘기세요. 파일의 sha256이 승인에 들어가므로 요약 뒤에
파일을 고치면 승인이 무효가 됩니다. 요약에는 이름과 크기만 나오고 내용은 나오지 않으며, `--input`으로 넘기지 않은
로컬 파일처럼 보이는 스크립트 인자가 있으면 경고합니다.

**어느 쪽을 쓸까?** `moni-pod advise --workload <id> --count N [--runs-per-month M] [--deadline-min T] [--script
app.py] [--model-cached runpod|modal|both|none] [--json]`(`/moni-pod:gpu-advise`, 읽기 전용)이 사용 계획에 맞는
백엔드와 GPU를 추천합니다. 양쪽마다 한 번 실행의 구성 요소를 M/A 태그와 함께 보여 줍니다. RunPod: Pod 시작, 모델
다운로드(네트워크 볼륨이면 없음), 의존성 설치 + 모델 로드, 결과물 N개, 결과물 복사, Pod를 끌 때까지의 유휴 시간
(과금됨, `--idle-min`, 기본 5분). Modal: 컨테이너 시작, 모델 다운로드(모델이 이미 Modal Volume에 있으면 없음), 모델
로드, 결과물 N개, scaledown 시간(`--script`에서 읽음). 이어서 총비용과 걸리는 시간, 더 싼 쪽이 바뀌는 개수 N(1부터
10,000까지 탐색), 짧은 이유 최대 4개를 보여 줍니다. `--runs-per-month`를 주면 저장 비용을 포함한 월 비용(네트워크
볼륨 vs 매번 다운로드, Modal Volume은 1 TiB까지 무료)과 Modal 크레딧 설정값을 비교합니다(남은 크레딧은 moni-pod가 읽을
수 없음). `--deadline-min`은 그보다 오래 걸리는 선택지를 뺍니다. 어떤 백엔드를 쓸 수 있는지는 존재 여부만 확인합니다.
RunPod 키는 moni-pod 자체 조회로(값은 표시 안 함), Modal은 `modal` CLI와 `~/.modal.toml` 또는 `MODAL_TOKEN_ID`로
(읽지 않음). 한쪽만 쓸 수 있으면 백엔드 간 비교를 하지 않았다고 밝힙니다. 에이전트는 무엇이든 시작하기 전에 이
결과를 먼저 제안하도록 안내받으며, 시작에는 여전히 `/moni-pod:gpu-start`나 `/moni-pod:modal-run`이 필요합니다.

## 한계

알려진 빈틈입니다. 모두 개발 중에 확인했고 [`docs/adr/`](docs/adr)와 [`docs/reports/`](docs/reports)에 기록돼 있습니다.

- 잠금은 에이전트가 보통 쓰는 직접 경로(RunPod MCP, `runpodctl`, 셸 명령 안의 REST/GraphQL)를 잡습니다.
  스크립트 파일·SDK·다른 MCP 클라이언트·웹 콘솔 안의 호출은 보지 못합니다. 그래서 Pod 안의 TTL과 선불 잔액을
  최후 방어선으로 둡니다.
- 잠금은 지출을 막을 뿐 키 읽기는 막지 않습니다. 사용자 계정으로 실행되는 에이전트는 `.env`를 읽을 수 있습니다.
  대신 그럴 이유를 없앴습니다. `/moni-pod:gpu-list`가 키 없이 재고·가격 질문에 답하고, `moni-pod status --json`이
  켜진 Pod의 SSH 호스트·포트·사용자를 알려 주며, 세션 시작 때 Claude에게 둘 다 안내합니다. OS 수준의 키 격리는
  구현하지 않았습니다([ADR-0006](docs/adr/0006-stock-lookup-and-key-access.md), [ADR-0007](docs/adr/0007-ssh-info-in-status.md)).
- 셸 리다이렉트로 `~/.moni_pod`에 쓰면 승인 토큰을 위조할 수 있습니다. 그래도 지출 호출마다 뜨는 권한 확인 창은
  막아 줍니다([ADR-0002](docs/adr/0002-lock-mechanism.md)).
- RunPod은 Pod만 다룹니다. RunPod 서버리스 엔드포인트와 네트워크 볼륨은 잠그지도 추적하지도 않습니다.
- Modal은 `/moni-pod:modal-run`을 거친 실행만 기록하고 예산에 넣습니다. 에이전트가 직접 띄운 `modal run`은 사용자에게
  묻지만 기록되지 않고, 파일 안에서 modal을 import하는 `python my_job.py`는 아예 보이지 않습니다. Modal 코드의
  timeout은 moni-pod가 강제할 수 없습니다. Modal 추정치는 GPU만 셉니다(Modal은 CPU·메모리도 과금). `reconcile`이
  읽는 청구액에는 전부 들어 있습니다.
- 추정치는 생성 시점 단가를 쓰며, 커뮤니티 가격은 바뀔 수 있습니다. RunPod 청구 내역은 몇 시간 늦게 올라오므로
  `/gpu-status`는 계정 잔액과 현재 지출 속도를 실시간 기준으로 씁니다.
- TTL은 컨테이너 시작부터 셉니다. 그 전의 이미지 다운로드 시간은 과금될 수 있습니다.
- 재고는 RunPod 카탈로그의 수준(NONE/LOW/MEDIUM/HIGH)이며 예약이 아닙니다. NONE이면 생성 전에 거부하고,
  LOW는 실패할 수 있습니다. COMMUNITY 생성이 실패하면 같은 사양의 SECURE 가격을 보여 주고, 시작할지는
  사용자가 고릅니다.
- 볼륨이 없으면 TTL로 정지될 때 Pod 안의 모든 것이 지워집니다. GPU Pod는 기본으로 20 GB 볼륨을 붙입니다.
- 0.1.1 이전에 만든 Pod는 예전 타이머 방식(명령줄에 스크립트)을 그대로 쓰므로 `pkill -f curl`에 타이머가 죽을 수 있습니다.

## 변경 내역

**0.3.2** (2026-12-23) — `moni-pod advise`: 사용 계획으로 RunPod과 Modal 중 추천
([이슈 21](https://github.com/reddol18/moni_pod/issues/21) 파트 B):

- 읽기 전용 `moni-pod advise`와 `/moni-pod:gpu-advise` 추가(위 "Modal" 참고): 추천 백엔드·GPU, 양쪽의 비용과
  시간, 손익분기 N, 이유, 저장 비용을 포함한 월 비용, 마감 필터, `--model-cached`. 가장 싼 선택지가 가정한 속도에
  기대면 측정한 속도가 있는 선택지 중 가장 싼 것도 함께 보여 줍니다.
- Modal 행(`estimate`, `modal-run`도)은 모든 모델을 합친 처리량 대신, Modal에서 측정한 그 작업 모델의 다운로드
  시간이 있으면 그것을 씁니다: FLUX.2 klein 4B 62초(A) → 27초(M, #13).
- 실제 청구액과 비교(Modal L40S, klein 4B, dogfood 스크립트, scaledown 2초, GPU만): 모델이 Volume에 있는 8장
  $0.0236 vs 청구 $0.0287(잠정), 37장 캐시 없음 $0.0596 / 캐시 $0.0448 vs 청구 $0.0627(콜드) / $0.0550(웜).

**0.3.1** (2026-12-23) — 스크립트 자체 설정으로 Modal 추정, 입력 파일을 승인에 포함
([이슈 22](https://github.com/reddol18/moni_pod/issues/22)):

- `modal-run`과 `estimate --backend modal|all --script <app.py>`가 스크립트 글자에서 `scaledown_window=`와
  `timeout=`을 읽습니다(숫자, 같은 파일 상수, 같은 폴더 모듈 상수; import하지 않음). 추정치는 60초 기본값 대신 그
  scaledown을 쓰고(못 읽으면 60초로 대신했다고 표시), 요약에 호출 한 번의 상한(GPU $/초 × timeout)을 보여 줍니다.
  첫 실제 실행(이미지 8장, L40S, scaledown 2초): 추정 $0.0861 → $0.0541, 청구 $0.0287(잠정). 남은 차이는 주로
  가정한 모델 다운로드 시간이며, Modal Volume에 모델이 이미 있으면 그 시간이 들지 않습니다.
- `modal-run --input <경로>`(여러 번 가능): 각 파일의 sha256이 승인에 들어가고, `--dry-run` 뒤에 바뀌면 승인이
  무효가 됩니다. 요약에는 이름과 크기만 나옵니다. `--input`으로 넘기지 않은 기존 로컬 파일을 가리키는 스크립트
  인자는 경고합니다.
- 문서: 플러그인 업데이트 후 `/reload-plugins`를 실행해야 새 슬래시 명령이 보입니다.

**0.3.0** (2026-12-23) — moni-pod를 거치는 Modal 실행
([이슈 21](https://github.com/reddol18/moni_pod/issues/21) A, [이슈 20](https://github.com/reddol18/moni_pod/issues/20)):

- `/moni-pod:modal-run`과 `moni-pod modal-run <script.py[::fn]> [--gpu] [--workload --count | --minutes] [--budget]
  [--dry-run] [-- 인자]`: `/gpu-start`와 같은 승인 방식입니다. GPU·예상 시간·예상 $(M/A)를 담은 승인 요약, 그 실행
  하나(스크립트 경로와 내용, 인자, GPU)에만 묶이는 1회용 토큰, RunPod Pod와 함께 쓰는 세션 예산을 거친 뒤 사용자의
  `modal run`을 실행하고 장부에 기록합니다(앱 id, GPU, 시작/끝, 추정치, 종료 상태, 중단 표시). 워크스페이스 이름은
  저장하지 않고 출력에서도 가립니다.
- `/moni-pod:gpu-status`가 Modal 실행(이 세션과 최근 7일)과 RunPod·Modal을 합친 세션 예산 사용액을 보여 줍니다.
  잠금 확인 창의 남은 예산에도 Modal 실행이 들어갑니다.
- `moni-pod reconcile [--backend runpod|modal|all]`이 `modal billing report --json`에서 앱 id별 청구액을 채웁니다
  (뒤의 reconcile이 실행 1시간 이후 같은 값을 보거나 24시간이 지나기 전까지는 잠정). RunPod 키가 없어도 Modal은
  정산합니다.
- 잠금: 유효한 승인 없는 `moni-pod modal-run`은 거부, 승인이 있으면 권한 확인 창(`moni-pod start`와 같음). 에이전트가
  직접 실행하는 `modal run/deploy/serve/shell`은 여전히 매번 묻고, 토큰 파일 규칙은 그대로입니다.
- 만들지 않은 것: Modal 시작/정지/연장/TTL(컨테이너가 스스로 내려감), 백엔드 추천기(이슈 21 B).

**0.2.4** (2026-12-23) — Modal 계정 확인 결과와 Modal 벤치마크
([이슈 13](https://github.com/reddol18/moni_pod/issues/13)):

- `list --backend modal`과 `estimate --backend modal|all`의 Modal 안내에, Starter 플랜의 월 $30 크레딧은 결제 수단을
  등록해야 적용되고(없으면 월 $1, 사용 한도 $1 고정), 카드 등록 후 기본 사용 한도는 $42.50이며 청구액 $10이 결제되면
  저절로 올라간다는 점을 적고, 카드로 청구되지 않도록 한도를 $30으로 낮추라고 권합니다. `h on $X` 열에 쓰는 새 설정
  `modal_monthly_credit_usd`(기본 30).
- Modal에서 잰 시간(GPU 이름을 estimate의 Modal 행처럼, 예: `Modal L40S`)은 Modal 행에만 씁니다: 그 Modal GPU에서 잰
  결과당 초, Modal에서 잰 다운로드·시작 시간. RunPod 행은 이를 쓰지 않습니다.
- `dogfood/modal_klein4b/`: dogfood #10의 FLUX.2 [klein] 4B 실행을 같은 설정으로 Modal에서 반복하고 `timing import`
  파일을 만드는 벤치마크. 실행마다 사용자 승인이 필요합니다. *2026-12-23 실행: Modal L40S에서 웜 상태 이미지당
  1.30초(RunPod 1.31초). 결과와 2-3단계 결정은 ADR-0012에 있습니다.*
- Modal 가격표를 2026-12-23에 다시 확인: B300, RTX PRO 6000, T4 추가(T4는 bf16 작업에서 제외). Modal 안내에 Volume이
  월 1 TiB까지 무료라는 점을 추가.
- 도그푸드 가이드: "Modal first-time setup"(토큰은 사용자가, 결제 수단, 사용 한도 $30, Hugging Face 시크릿).

**0.2.3** (2026-12-14) — [이슈 19](https://github.com/reddol18/moni_pod/issues/19) 수정:

- `estimate`가 bf16 작업에 bf16을 지원하지 않는 GPU를 더 이상 추천하지 않습니다(FLUX.2 [klein]에 Tesla V100을
  추천했었음). 작업마다 정밀도(`dtype`: bf16·fp16·fp32, 출처 포함)를 적어 두며 `~/.moni_pod/workloads.json`에서도
  정할 수 있습니다(기본 bf16). bf16 작업이면 Volta·Turing·Pascal GPU(V100, T4, RTX 20xx, Quadro RTX, Tesla P 계열)를
  추천과 "가장 싼 선택" 안내에서 빼고, 표와 `--json`에 `no bf16 (Volta)`처럼 이유를 보여 줍니다. 규칙에 없는 GPU는
  `bf16 support unknown`으로 표시만 하고 빼지 않습니다. 아키텍처 표의 출처는 CUDA compute capability 기능표와 AMD
  ROCm 정밀도 지원 문서입니다.

**0.2.2** (2026-12-14) — 두 번째 실사용 세션([이슈 10](https://github.com/reddol18/moni_pod/issues/10))의 후속
([이슈 17](https://github.com/reddol18/moni_pod/issues/17), [이슈 18](https://github.com/reddol18/moni_pod/issues/18)):

- `estimate`가 결과물을 Pod에서 내려받는 시간(그동안에도 과금됨)을 셉니다: N × 결과당 MB ÷ MB/s를 총 시간·총
  비용·`$/res N`에 더하고(RunPod 행, `$/res w`는 그대로), `Retrieve:` 줄에 보여 주며, 총 시간의 25% 이상이면 안내를
  붙입니다. 작업마다 결과당 출력 크기 가정치가 있습니다(1024 px PNG 1.5 MB, 120초 WAV 21 MB — 실사용 #10·#9 실측).
  기본 속도는 0.56 MB/s(scp, #10에서 한 번 실측). 새 타이밍 단계 `retrieve`와 `--mb`(`timing add`, `timing import`의
  `mb`)를 추가했고, 실측 MB/s와 결과당 MB가 가정치를 대신합니다(ADR-0013).
- `estimate` 작업 `image-flux2-klein-4b-1024` 추가(FLUX.2 [klein] 4B, 1024px, 4 스텝, 게이트 없음. VRAM 13 GB 이상과
  diffusers 구성 15.98 GB 다운로드는 출처 있음. 공개된 이미지당 시간이 없어 측정 전까지 "no data").
- 실사용 가이드: 배치 전에 첫 이미지로 LoRA 확인, FLUX.2 [klein] LoRA 텐서 필터(어텐션·피드포워드 텐서만 로드),
  실행 폴더에 `pip freeze` 기록, 결과물을 한 아카이브로 묶고 압축 미리보기부터 받기, 내려받기 시간 기록.

**0.2.1** (2026-12-09) — 첫 실사용 세션([이슈 9](https://github.com/reddol18/moni_pod/issues/9))의 후속 수정
([이슈 14](https://github.com/reddol18/moni_pod/issues/14), [이슈 15](https://github.com/reddol18/moni_pod/issues/15)):

- `--session` 없이 실행한 `moni-pod status`도 `CLAUDE_CODE_SESSION_ID`(Claude Code가 셸 도구에 넣어 주는 값)로
  이 세션의 Pod를 표시합니다. 그래서 `status --json`과 `/moni-pod:gpu-stop` 목록이 같은 판단을 내립니다. JSON에는
  판단에 쓴 `session_id`가 나옵니다.
- Modal 잠금은 실제로 실행되는 부분만 봅니다. 따옴표 문자열, here-string, heredoc 안에 Modal 명령이 적혀 있을 뿐인
  경우(`gh issue comment --body @'...'@`, `git commit -m "..."`)는 더 이상 거부하거나 묻지 않습니다. `python -c`,
  `bash -c`, `ssh host "..."`에 넘긴 코드나 인터프리터로 파이프한 코드는 그대로 검사합니다. RunPod 규칙은 바뀌지 않았습니다.
- `reconcile` / `stop`은 청구 내역을 Pod의 생존 기간 전체에 걸쳐 일 단위로 조회합니다(이전에는 최근 31일만). RunPod의
  응답이 그 기간을 덮지 못하면 "no charge" 대신 "billing outside the lookup window"라고 표시합니다. 이미 마감된
  기록은 다시 열지 않습니다.
- `--hf-secret`: Pod가 토큰을 SSH 셸용으로 `~/.cache/huggingface/token`(권한 600)에도 저장합니다. 출력·로그에는
  남기지 않습니다(ADR-0010 결정 13).
- `estimate` 속도 표에 RTX 3070, 3080, 3080 Ti, 3090, 3090 Ti, 4070 Ti, 4080, 5080, RTX A4000, A4500, V100 SXM2,
  H100 NVL, H200 NVL, B200, B300 추가. 모두 NVIDIA 백서·데이터시트 수치이며 출처는 `assumptions.py`에 있습니다.
- 실사용 가이드: Pod를 켜기 전에 스크립트 시험하기, `HF_HUB_OFFLINE=1`로 미리 받은 폴더에서 불러오기
  (stable-audio-3 예시), WAV 대신 MP3 청취용 사본 가져오기.

**0.2.0** (2026-12-09) — 결과물당 비용과 모델 미리 받기 (아직 실제 Pod로 측정하지 않음. 실사용 세션
[이슈 9](https://github.com/reddol18/moni_pod/issues/9), [이슈 10](https://github.com/reddol18/moni_pod/issues/10)에서
측정 예정, [`docs/dogfood-guide.md`](docs/dogfood-guide.md) 참고):

- `moni-pod estimate` / `/moni-pod:gpu-estimate` (읽기 전용): 작업(FLUX.1-dev 이미지, Hunyuan3D-2 3D, Wan2.1 14B
  영상, MusicGen large 음악, Stable Audio Open 효과음, 또는 `~/.moni_pod/workloads.json`에 직접 넣은 작업)과 재고
  있는 GPU마다 결과물 1개당 초·요금, 첫 결과까지
  걸리는 시간, N개의 총 시간·총 비용을 보여 줍니다. `--max-wait`와 예산(`--budget`, 없으면 세션 예산. RunPod와 Modal
  행에 똑같이 적용)을 지키는 GPU 중 N개 총비용(콜드 스타트 포함)이 가장 싼 것을 추천합니다. 예산 안에 드는 것이 없으면
  가장 싼 선택지와 필요한 `--budget`을 알려 줍니다. 시간당 가장 싼 GPU가 같은 기준으로 가장 싸지 않으면 그렇다고 알립니다. 대화형 모드는 Pod를 켜 둔 채 기다리는 비용과
  다시 켜는 비용을 비교하고, `--sessions-per-month`는 모델을 매번 받는 것과 네트워크 볼륨에 두는 것을 비교합니다.
  모든 숫자에 측정값(`M`, `moni-pod timing add`로 기록한 실제 실행) 또는 가정값(`A`, 출처 포함) 표시가 붙습니다
  ([이슈 7](https://github.com/reddol18/moni_pod/issues/7), [ADR-0011](docs/adr/0011-estimate-cost-per-result.md)).
- `moni-pod timing add|import|list` / `/moni-pod:gpu-timing`: 콜드·웜 생성, 시작 준비, 다운로드 시간을 기록합니다.
  `import`는 타이밍 필드만 담긴 JSON Lines 파일을 읽습니다(프롬프트 같은 다른 키가 한 줄이라도 있으면 파일 전체를 거부).
- `/gpu-start ... --model <hf 저장소> --include "<패턴>" --hf-secret <RunPod 시크릿 이름>`: Pod가 켜지자마자 모델을
  백그라운드로 받습니다. 자동 정지에는 영향이 없습니다. 견적에 크기, 예상 다운로드 시간과 그동안 과금되는 금액, 같은 크기
  네트워크 볼륨의 월 요금이 함께 나오고, `moni-pod prefetch-status`가 실제 다운로드 시간을 기록합니다
  ([이슈 8](https://github.com/reddol18/moni_pod/issues/8), [ADR-0010](docs/adr/0010-model-prefetch.md)).
- Modal 0~1단계 ([이슈 4](https://github.com/reddol18/moni_pod/issues/4), [ADR-0012](docs/adr/0012-modal-backend.md)):
  `moni-pod list --backend modal`은 날짜가 적힌 고정 Modal GPU 가격표를 보여 줍니다(계정 불필요).
  `moni-pod estimate --backend modal|all`은 초 단위로 과금되는 Modal 행을 같은 세션 예산 기준으로 추가합니다. moni-pod에서
  Modal을 켜는 기능은 아직 없습니다. 에이전트(서브에이전트 포함)가 `modal run/deploy/serve/shell`이나 Modal을 호출하는
  인라인 Python을 실행하면 매번 사용자에게 묻고, Modal 볼륨 삭제와 Modal 토큰 파일(`~/.modal.toml`) 읽기·쓰기는 막습니다. 에이전트가 쓴 Modal
  코드의 시간 제한은 moni-pod가 강제할 수 없고, 파일 안에서 modal을 import하는 `python my_job.py`는 보이지 않습니다.
  Modal 워크스페이스 지출 한도를 moni-pod 세션 예산과 같게 설정하세요.

**0.1.1** (2026-11-21) — 실사용에서 나온 버그 수정. 모두 실제 Pod나 실제 Claude Code 실행으로 확인했습니다.

- Bash 도구를 막아 둔 환경(Git Bash가 설치된 Windows에서 흔함)에서 `/gpu-stop`, `/gpu-status`, `/gpu-extend`가
  시작하자마자 실패했습니다. 시작 전 상태 조회를 가능한 곳에서는 PowerShell로 실행하고, 읽기 전용 호출만 미리
  허용했습니다([이슈 5](https://github.com/reddol18/moni_pod/issues/5), [ADR-0008](docs/adr/0008-command-pre-run-permissions.md)).
- 스스로 정지한 Pod가 계속 켜진 것으로 보이고 추정 요금이 몇 시간씩 불어났습니다. 세션 시작 때 먼저 RunPod에
  조회합니다([이슈 6](https://github.com/reddol18/moni_pod/issues/6), [ADR-0009](docs/adr/0009-session-start-sync.md)).
- Pod 안의 `pkill -f curl`이 TTL 타이머를 죽였습니다. 타이머 스크립트를 환경변수로 넘깁니다
  ([이슈 6](https://github.com/reddol18/moni_pod/issues/6)).
- Windows에서 `/gpu-start` 인자에 한글이 있으면 승인 토큰이 발급되지 않았습니다. 훅이 실패하면 "승인 없음"이 아니라
  훅 실패로 알립니다([이슈 2](https://github.com/reddol18/moni_pod/issues/2)).
- RunPod의 Pod 목록 응답에 SSH 주소가 빠져 있어 `moni-pod status --json`에 주소가 나오지 않았습니다. SSH가 있는
  켜진 Pod는 하나씩 다시 조회합니다([이슈 3](https://github.com/reddol18/moni_pod/issues/3)).

## 개발

```
uv run pytest
```

테스트는 목(mock) RunPod 클라이언트를 쓰며 실제 API를 부르지 않습니다. 설계는 [`docs/PLAN.md`](docs/PLAN.md)와
[`docs/adr/`](docs/adr)에, 측정값이 담긴 마일스톤 보고는 [`docs/reports/`](docs/reports)에 있습니다.

## 라이선스

[MIT](LICENSE)
