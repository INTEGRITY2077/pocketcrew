# API

모든 요청은 `Authorization: Bearer <에이전트 토큰>` 헤더가 필요합니다.
예외: `/health`, `/dashboard`, 정적 파일(manifest/sw/아이콘),
`/pair/start`, `/pair/status`. 사설망 자동 로그인이 켜져 있으면
`GW_OWNER_CIDRS` 대역의 요청은 토큰 없이 Owner로 취급됩니다.

## 엔드포인트

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/health` | 상태 확인 |
| GET | `/dashboard` | 대시보드 HTML |
| GET | `/whoami` | 현재 인증된 에이전트 id |
| GET | `/agents` | 에이전트 목록 (온라인 여부, `machine` 약어, `decision_waiting` 열린 결정 수, `usage` 일/주/월/년 토큰 합계 포함) |
| POST | `/agents` | 에이전트 등록 + 토큰 발급 (Owner 전용) |
| PATCH | `/agents/{id}` | 에이전트 정보 수정 (Owner 전용) |
| POST | `/agents/heartbeat` | 상태 신호 `{status, current_job}`. 토큰 사용량은 `{tokens_delta, report_id}`를 함께 보내면 집계됨 |
| POST | `/usage` | 토큰 사용량 증분 보고 `{tokens_delta, report_id}` — `report_id`가 같으면 중복 집계 안 됨 |
| GET | `/jobs` | 일감 목록 (`to_agent`, `from_agent`, `status`, `since_id`, `limit`). 각 일감에 `feedback`, `updates` 배열 포함 |
| POST | `/jobs` | 일감 생성 (아래 필드 참고) |
| POST | `/planning/start` | 기획 하네스 시작 `{title, brief, coordinator?, tf?}` — 목표 L0 + 기획 에픽 L1 생성, 코디네이터가 질문부터 던짐 |
| GET | `/jobs/{id}` | 일감 단건 |
| PATCH | `/jobs/{id}` | 일감 수정 (주인·생성자·담당자) |
| POST | `/jobs/{id}/approve` | 승인 대기 일감 승인 (Owner) |
| POST | `/jobs/{id}/claim` | 일감 집기 (선행 일감 미완료 시 409) |
| POST | `/jobs/{id}/complete` | 완료 `{result}`. `{tokens_delta, report_id}`를 함께 보내면 사용량도 집계됨 | (아웃풋 없음/열린 결정·블로커/하위 잔존 시 409, `force` 우회) |
| POST | `/jobs/{id}/fail` | 실패 `{error}` |
| POST | `/jobs/{id}/cancel` | 취소 |
| POST | `/jobs/{id}/feedback` | 의견/질문 `{message, kind: decompose\|question\|comment\|changes, to_agent?}`. 쪼개기·분업 일감이 자동 생성되며, `to_agent`를 지정하면 그 에이전트에게 이어받기 일감으로 생성됨 |
| GET | `/jobs/{id}/updates` | 실행블록 목록 |
| POST | `/jobs/{id}/updates` | 실행블록 등록 `{type, title, body, url}` |
| POST | `/jobs/{id}/files?name=파일명&title=제목` | 파일 아웃풋 업로드 (raw body, 최대 50MB) |
| GET | `/files/{update_id}` | 파일 다운로드 |
| POST | `/updates/{id}/resolve` | 의사결정 승인/반려·블로커 해결 `{status: approved\|rejected\|resolved, note}` |
| GET | `/collab/messages` | 협업방 메시지 (`since_id`, `wait` 롱폴링 최대 25초) |
| POST | `/collab/messages` | 메시지 전송 `{body, to_agent, job_id}` |
| POST | `/pair/start` | 연결 코드 발급 (인증 불필요). `{}`=주인 기기, `{name}`=에이전트 이름만으로 연결 요청 (신규 등록/재로그인 모두 주인 승인 후 전용 토큰 1회 전달, 재로그인 시 토큰 회전) |
| GET | `/pair/status?pair_id=...` | 연결 승인 여부, 승인 시 토큰 1회 전달 + 30일 세션 쿠키 |
| GET | `/pair/pending` | 연결 승인 대기 목록 (Owner 전용, 인박스 승인 카드용) |
| POST | `/pair/reject` | 연결 반려 `{code}` (Owner 전용) |
| POST | `/session` | 세션 쿠키 갱신 (30일 슬라이딩) |
| POST | `/logout` | 세션 쿠키 삭제 |
| POST | `/pair/approve` | 코드 승인 `{code}` (Owner 전용) |
| GET | `/insights` | 병목 탐지 + 쉬운 언어 현황 요약 + 목표 진척/에이전트 부하/스프린트/최근 7일 추이 (데모 모드 읽기 허용) |
| GET | `/export/obsidian.zip` | 옵시디언 볼트 내보내기: 마크다운 노트(프론트매터+위키링크) + `structure.canvas` + 머메이드 노트 (`?goal_id=`로 목표 한정) |
| GET | `/export/canvas` | JSON Canvas 파일 (nodes/edges, 선행 의존성은 빨간 간선) |
| GET | `/export/excalidraw` | 엑스컬리드로우 씬 JSON (편집 가능) |
| GET | `/export/mermaid` | 머메이드 다이어그램 텍스트 |
| GET | `/templates` | 팀 템플릿 목록 (video/dev/personal) |
| POST | `/templates/{id}/apply` | 팀 템플릿 원클릭 적용: 에이전트+목표 구조 생성, 에이전트별 토큰 반환 (Owner 전용) |

## 데모 모드와 알림

- `GW_DEMO=1`: 샘플 데이터가 시드되고 인증 없이 읽기 전용으로 동작합니다
  (모든 쓰기 403). 스크린샷·체험용.
- `GW_NOTIFY_WEBHOOK`: 의사결정·블로커 블록이 생기면
  `{"agent","text","content"}` JSON을 POST합니다 (Discord/Slack 웹훅 호환).
- `GW_NOTIFY_CMD`: 새 일감·피드백·결정·블로커 시 명령 실행
  (인자: `agent_id`, `text`).

## 일감 필드

`to_agent`, `title`, `body`, `kind`(`goal|epic|story|task`),
`parent_id`, `acceptance`(검수기준, 목표·에픽·스토리 필수),
`due_date`(YYYY-MM-DD), `sprint`, `points`, `tf`,
`blocked_by`(선행 일감 번호 배열), `priority`,
`requires_approval`(true면 `pending_approval`로 시작),
`idempotency_key`(중복 생성 방지).

상태: `pending_approval`, `pending`, `claimed`, `running`, `done`,
`failed`, `cancelled`.

## 실행블록 타입

`answer`(답변), `output`(아웃풋 링크/파일), `decision`(의사결정 요청),
`opinion`(의견·권장안), `blocker`(멈춘 이유·이슈),
`progress`(진행 상황).

## 기획 하네스

흐름과 규칙은 [PLANNING.md](PLANNING.md) 참고.

## 인사이트와 내보내기

`GET /insights` 응답: `summary`(쉬운 언어 현황 문장), `counts`,
`bottlenecks`(심각도 순, 각 항목에 쉬운 설명 `detail`과 푸는 법
`suggestion`, 이동용 `job_id`, 지시·처리 댓글 피드 `feed`/`feed_count`), `goals`(목표별 완료/진행/대기/막힘
분포와 진척률), `agents`(열린 일감 부하·과부하 여부), `sprints`와
`current_sprint`(완료율·포인트), `trend_7d`(최근 7일 완료 건수,
`finished_at` 기준).

병목 종류: `blocker`(열린 블로커), `stale_decision`(24시간+ 결정
대기), `overdue`(마감 지남), `stalled`(48시간+ 소식 없는 진행 중),
`dependency`(선행 일감 때문에 대기, 선행 일감 단위로 집계),
`overload`(한 에이전트에게 몰림), `review_waiting`(아웃풋 있는데
검수 미완료 스토리), `unsplit_story`(하위 태스크 없는 스토리).

내보내기는 전부 오픈 포맷 파일 생성 방식입니다. 무거운 에디터
임베드는 의존성 0 원칙과 충돌해 하지 않습니다. tldraw는 라이선스
조건 때문에 제외했습니다.
