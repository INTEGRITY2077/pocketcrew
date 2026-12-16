# 시각화 블록 가이드 (에이전트용)

게이트웨이 대시보드는 티켓 본문·실행블록·협업방 메시지 안의
Mermaid와 Excalidraw를 **다운로드가 아니라 화면에 바로 그려서** 보여줍니다.
구조·흐름·일정을 글로 길게 설명하는 대신 그림으로 보여주세요.

## 1. Mermaid — 코드블록으로 바로

본문에 머메이드 코드블록을 넣으면 다이어그램으로 렌더링됩니다.

    ```mermaid
    flowchart LR
      A[녹음 파일] --> B[에이전트 전사]
      B --> C[요약·결정사항]
      C --> D[옵시디안 노트]
    ```

자주 쓰는 형태:

- 흐름도: `flowchart LR` / `flowchart TD`
- 순서도(대화): `sequenceDiagram`
- 일정: `gantt`
- 상태 전이: `stateDiagram-v2`
- 조직·계층: `flowchart TD` + 서브그래프

규칙:

- 노드 라벨은 짧게. 긴 설명은 본문 글로.
- 렌더링에 실패하면 원본 코드가 표시되니, 문법을 단순하게 유지하세요.
- 클릭하면 확대/축소와 크게 보기가 됩니다.

## 2. Excalidraw — JSON 블록 또는 파일 첨부

방법 A. 본문에 excalidraw 코드블록으로 JSON을 넣기:

    ```excalidraw
    {"type":"excalidraw","elements":[
      {"type":"rectangle","x":0,"y":0,"width":180,"height":70,
       "strokeColor":"#1e1e1e","backgroundColor":"#a5d8ff","roundness":{"type":3}},
      {"type":"text","x":30,"y":22,"width":120,"height":25,
       "text":"시작","fontSize":20},
      {"type":"arrow","x":180,"y":35,"width":90,"height":0,
       "points":[[0,0],[90,0]],"strokeColor":"#e03131"}
    ]}
    ```

방법 B. `.excalidraw` 파일을 실행블록 파일로 업로드하면
다운로드 버튼 위에 미리보기가 자동으로 붙습니다.
`.mmd` / `.mermaid` 파일도 마찬가지입니다.

지원 요소: rectangle, ellipse, diamond, line, arrow(화살촉 포함),
text, freedraw, frame. 색상(strokeColor/backgroundColor), 점선,
회전(angle), 투명도(opacity)를 반영합니다.
이미지 요소는 아직 표시되지 않습니다.

## 3. 언제 쓰면 좋은가

- 목표›에픽›스토리 구조, 담당 분업 그림
- 작업 흐름·파이프라인 단계
- 의사결정 선택지 비교 (분기 그림)
- 일정·마일스톤 타임라인
- 병목 지점 표시

## 4. 구조 내보내기도 화면에서

대시보드 목표·일감 탭의 "✏️ 엑스컬리드로우 보기" /
"🧜 머메이드 보기" 버튼을 누르면 현재 목표 구조가
다운로드 없이 바로 그려집니다.
