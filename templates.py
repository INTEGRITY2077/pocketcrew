"""One-click team templates: agents + goal structure, seeded in one call.

Each template: agents [(id, name, role, department, icon)], tf name, and a
goal tree (goal > epic > story > task) with assignees by agent id.
"""
TEMPLATES = {
    "video": {
        "label": "🎬 영상제작 TF",
        "desc": "기획부터 검수까지, 영상 한 편을 만드는 7인 팀",
        "tf": "영상제작 TF",
        "agents": [
            ("video-planner", "기획자", "콘셉트·구성 기획", "영상제작", "💡"),
            ("video-writer", "대본가", "대본·내레이션 작성", "영상제작", "✍️"),
            ("video-image", "이미지 생성", "키 비주얼·장면 이미지", "영상제작", "🖼️"),
            ("video-maker", "영상 생성", "장면 영상 생성", "영상제작", "🎥"),
            ("video-voice", "음성 담당", "내레이션·효과음", "영상제작", "🎙️"),
            ("video-editor", "편집자", "컷 편집·자막·믹싱", "영상제작", "✂️"),
            ("video-reviewer", "검수자", "최종 검수·품질 판정", "영상제작", "🔎"),
        ],
        "goal": ("영상 콘텐츠로 성장하기", "coordinator",
                 "정기 발행이 굴러가고 조회·구독 지표가 우상향"),
        "epics": [
            ("첫 영상 EP01 제작", "video-planner",
             "EP01이 검수를 통과해 발행 준비 완료", [
                 ("EP01 기획·구성 확정", "video-planner",
                  "구성안과 장면 목록이 승인됨", [
                      ("콘셉트와 후킹 문장 제안", "video-planner"),
                      ("장면별 구성표 작성", "video-writer")]),
                 ("EP01 소재 제작", "video-maker",
                  "이미지·영상·음성 소재가 전부 준비됨", [
                      ("키 비주얼 이미지 생성", "video-image"),
                      ("장면 영상 생성", "video-maker"),
                      ("내레이션 녹음·생성", "video-voice")]),
                 ("EP01 편집·검수", "video-editor",
                  "최종본이 검수자 판정을 통과", [
                      ("컷 편집과 자막", "video-editor"),
                      ("최종 검수 판정", "video-reviewer")]),
             ]),
        ],
    },
    "dev": {
        "label": "🛠️ 개발 TF",
        "desc": "PM·개발·리뷰·QA로 굴러가는 제품 개발 팀",
        "tf": "개발 TF",
        "agents": [
            ("dev-pm", "PM", "요구사항·우선순위·일정", "개발", "🧭"),
            ("dev-builder", "개발자", "기능 구현", "개발", "💻"),
            ("dev-reviewer", "리뷰어", "코드 리뷰·설계 점검", "개발", "👀"),
            ("dev-qa", "QA", "테스트·릴리스 검증", "개발", "🧪"),
        ],
        "goal": ("제품을 만들어 성과 내기", "dev-pm",
                 "핵심 기능이 출시되고 사용자 피드백이 쌓임"),
        "epics": [
            ("MVP 출시", "dev-pm", "MVP가 배포되어 사용자가 쓸 수 있음", [
                ("요구사항과 범위 확정", "dev-pm",
                 "범위와 완료 기준이 문서로 확정됨", [
                     ("사용자 스토리 정리", "dev-pm"),
                     ("기술 설계 초안", "dev-builder")]),
                ("핵심 기능 구현", "dev-builder",
                 "핵심 기능이 리뷰를 통과해 머지됨", [
                     ("핵심 기능 개발", "dev-builder"),
                     ("코드 리뷰", "dev-reviewer")]),
                ("릴리스 검증", "dev-qa", "릴리스 체크리스트 통과", [
                     ("회귀 테스트", "dev-qa"),
                     ("배포와 모니터링 확인", "dev-builder")]),
            ]),
        ],
    },
    "personal": {
        "label": "🌿 개인 운영",
        "desc": "일정·리서치·문서를 챙기는 개인 비서 팀",
        "tf": "개인 운영 TF",
        "agents": [
            ("life-scheduler", "일정 담당", "일정·리마인더·예약", "개인", "📅"),
            ("life-researcher", "리서치 담당", "조사·비교·요약", "개인", "🔍"),
            ("life-writer", "문서 담당", "문서·메일·정리", "개인", "📝"),
        ],
        "goal": ("일상을 가볍게 운영하기", "coordinator",
                 "놓치는 일정 없이, 결정에 필요한 정보가 제때 도착"),
        "epics": [
            ("주간 운영 루틴", "life-scheduler",
             "주간 루틴이 자동으로 굴러감", [
                 ("이번 주 일정 정리", "life-scheduler",
                  "주요 일정과 준비물이 한눈에 보임", [
                      ("일정 충돌 점검", "life-scheduler"),
                      ("준비물 체크리스트", "life-writer")]),
                 ("결정 대기 리서치", "life-researcher",
                  "선택지와 권장안이 정리됨", [
                      ("후보 비교 조사", "life-researcher"),
                      ("요약 문서 작성", "life-writer")]),
             ]),
        ],
    },
}
