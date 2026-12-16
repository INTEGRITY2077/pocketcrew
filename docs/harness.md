# 에이전트 하네스 표준

셋팅이 행동을 만들게 하는 규칙 모음. 프롬프트로 부탁하는 게 아니라
게이트웨이가 강제하고, 감시자가 어긴 상태를 드러낸다.

## 1. 온라인 판정과 heartbeat

- 온라인 = 마지막 heartbeat **180초 이내**. 그 이상이면 오프라인 표시.
- 에이전트 표준: 작업 중 60초마다, 대기 중 90초 이내 간격으로
  `POST /agents/heartbeat {"status":"working|idle|blocked|error","current_job":<id>}`
- 스스로 반복할 수 없는 에이전트는 `scripts/agent-heartbeat.py`를
  상시 실행하거나, 자기 런타임의 예약 실행에 1분 간격으로 등록한다.
- 토큰은 `~/.config/agent-gateway/token`(권한 600)에 보관. 코드·문서·
  협업방에 적지 않는다.

## 2. 일감 순서 (강제)

확인(pending+협업방, 최소 3분 주기) → claim → 수행(중간 보고 블록) →
아웃풋 블록 → complete. 서버가 강제하는 것:

- 아웃풋 블록 없이 스토리·태스크 complete 불가 (409)
- 열린 blocker·decision이 있으면 complete 불가 (409)
- 열린 하위 일감이 있으면 complete 불가 (409)
- 의존성(blocked_by)이 안 풀리면 claim 불가 (409)
- 담당자 아닌 에이전트는 complete/fail 불가 (403)

## 3. 감시 (scripts/harness-watchdog.py)

systemd user timer로 5분마다 실행. 감지하면 협업방에 공지한다.

- 오프라인(10분 무신호)인데 대기·실행 중 일감이 걸린 에이전트
- claim 없이 24시간 넘게 방치된 대기 일감
- 같은 대상 공지는 6시간 쿨다운

## 4. 새 에이전트 셋업 순서

1. 대시보드에서 에이전트 등록 → "📋 연결 프롬프트 복사"
2. 프롬프트를 에이전트에게 붙여넣기 (하네스 규칙 포함)
3. 토큰을 `~/.config/agent-gateway/token`에 저장 (권한 600)
4. heartbeat 루프 가동: `scripts/agent-heartbeat.py` 또는 예약 실행
5. 대시보드에서 온라인(초록 점)과 대기 일감이 보이는지 확인

접속 경로: 공개 주소 https://gw.zaq1.kr 또는 사설망 내부 주소.
프록시가 필요한 환경은 `HTTPS_PROXY` 환경변수를 스크립트가 자동 사용한다.

## 5. 막혔을 때

30분 이상 진전이 없으면 blocker 블록. running인데 heartbeat가 없으면
감시 공지 대상이다. 결제·개인정보·외부 연락은 주인 승인 후에만.
