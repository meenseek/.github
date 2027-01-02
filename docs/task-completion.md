# 작업 정리의 실행과 확인

이 도구는 기존 소유자의 승인·판단을 바탕으로 정리의 현재 상태를 읽기 전용으로 확인한다.
작업 실행, Git 변경, 배포와 제품 파일 삭제는 해당 소유자의 기존 도구가 수행한다.
직접 완료 명령은 아래에서 명시적으로 검토한 작업 전용 기록만 삭제할 수 있다.
저장소 변경 작업과 `정리` 요청의 범위·완료 조건은 현재 사용자 지시와 적용되는 원래 규칙이 소유한다.
이 문서는 private native 정책의 복사본이나 새 실행 권한이 아니다.

## 실행 경계

[check_completion.py](../scripts/check_completion.py)는 모델·상주 서버 없이 실행한다.
[operations](../../operations/README.md)의 모든 새 `finish --status completed` 호출은
고정한 범위와 실제 검사 결과가 없으면 거부된다. 직접 함수 호출에도 같은 검사가 적용된다.
`blocked`, `cancelled` 전이와 기존 완료 이력은 소급 변경하지 않는다. 고정 범위가 없는
이전 요청은 완료 근거를 조작하거나 원래 요청을 바꿔 통과시키지 않는다. 기존 중단 작업 재개
절차로 남은 작업과 필요한 새 승인을 판단한다.

[completion_hook.py](../scripts/completion_hook.py)는 Codex 채팅의 얇은 어댑터다.
`SessionStart`와 `UserPromptSubmit`에서 준비를 안내하고, `Stop`에서 연결된 정리 작업을
검사한다. 처음 실패하면 continuation을 요청한다. 이미 한 번 이어진 턴에서는 무한 반복을
만들지 않고 미완료를 알린다. 원래 승인된 작업을 계속하거나 구체적인 중단 근거를 남긴다.

**큐 전이는 강제 검사이고 채팅 훅은 보조 장치다.** 미연결 세션, 호출 누락, 호스트 오류,
신뢰 검토 미통과, 다른 훅의 `continue:false`는 이 도구가 강제할 수 없다. transcript나
모델의 마지막 문장에서 의도를 추측하지 않는다. 일반 채팅 전체의 누락 방지가 필요하면
호스트의 최종 완료 전이를 이 검사에 연결해야 한다. 현재 Codex 훅만으로 보장하지 않는다.

연결 파일을 해제한 뒤의 `Stop`은 현재 세션과 실행 ID가 원장에 명시 연결되고 같은 업무가
정리 완료됐을 때만 미연결 안내를 생략한다. 변경 작업은 연결 해제 확인까지 필요하고,
읽기 전용 작업은 해당 종료 절차를 통과해야 한다. 새 실행·재개된 업무·정산 대기에는 이전
완료를 사용하지 않는다. 연결 파일이 남아 있으면 기존 범위 검사를 따르며 원장 오류는 알린다.

## 상태와 조치의 표현

LLM 작업 관측을 설치한 환경에서는 연결을 해제하거나 임시 기록을 삭제하기 전에 원장에
정리 정보(handoff)를 저장한다. 원장을 열거나 저장하는 데 실패하면 연결과 남은 기록을 유지한다.
관측기를 설치하지 않은 환경에서는 기존 정리 검사를 수행한다.

Ubuntu에서 자동 복구를 사용하려면 검토한 관측기를 설치하고 이 저장소의
`systemd/codex-ledger-recovery.service`와 같은 이름의 `.timer`를
`~/.config/systemd/user/`에 설치한다. 기본 경로는 `~/Desktop/.github`와
`~/.local/bin/gh`이다. `systemctl --user daemon-reload` 후
`systemctl --user enable --now codex-ledger-recovery.timer`로 시작한다.
독립 감시기를 설치한 경우에는 아래 유지보수 절차를 먼저 따른다.
복구 타이머만 사용하는 환경에서는 `systemctl --user disable --now codex-ledger-recovery.timer`로 중지한다.
보류 기록은 다음 시작 때 다시 처리하므로 임의로 지우지 않는다.

기본 대화 훅에서 원본 읽기·원장 저장이 실패하거나 검토된 정리의 원장 인계가 실패하면
비공개 `.completion/ledger-retry/`에 재시도에 필요한 세션·실행 식별자, 원본 위치와
파일 식별 정보 또는 작업·범위·연결 상태의 식별 정보만 남긴다. 대화 본문과 원장을 복사하지 않는다.
로그인한 동안 약 30초 간격으로 대기 파일이 있을 때만 `recover-ledger`를 실행한다.
새 대화가 없어도 원래 관측기와 쓰기 상태를 확인하고 해당 원본의 마지막 처리 위치부터 이어 읽는다.
이미 승인한 정리만 같은 연결과 범위에서 다시 검사한다. 해제 후 전달이 끊겼으면 원장에 저장한
handoff를 정산한다. 검증 대기나 미승인 업무의 완료를 대신 결정하지 않는다.
재시도에 대상 실행이 지정되면 그 실행을 모두 확인한다. 다른 실행의 미연결 기록은 조회와
분류를 위해 보존하고 해당 재시도에서 제외한다. 실행 번호가 없는 요청은 후속 요청과 합쳐도
세션 전체의 미연결 여부를 확인한다. 사용자 접수가 없는 예약 실행과 앱이 기존 대화에
전달한 메시지는 지정된 실행의 시작·종료와 독립된 사용량을 확인하면 해당 수집 대기에서 제외한다.
중단 후 자동 재개는 빈 행 뒤의 재개 표시 또는 끊긴 도구 입력 뒤의 설정과 새 시작을
원장과 다시 대조한다. 첫 대상의 실행 ID·시각이 일치하고 같은 사용량 검사를 통과해야 한다.
이때 수집 요청 하나에 한해 재개 전에 끝난 이력과 읽기 위치 복구로 확인된 직전 중단 실행을
수집 대기에서 구분한다. 기존 미연결과 확인하지 못한 하위 실행은 그대로 남긴다.
재개 이후의 미연결, 불명확한 시점, 귀속 충돌과 정리 인계에는 이 예외를 적용하지 않는다.

복구 중에 새 예약 실행이 끝나면 이전 수집 대상 전부를 확인한 뒤 가장 늦은 종료 시각과
비교한다. 그 뒤에 시작한 예약에 사용자 접수나 귀속 충돌이 없고 자체 사용량과 실행 구간 내
종료 훅이 확인되면 기존 수집 대기를 마칠 수 있다. 새 예약만 진행 중이면 시작 후 3분까지
다음 주기에 다시 확인한다. 예약의 업무 연결 상태는 유지한다.

수동 입력의 원본 수집 한 건에서 지정된 모든 실행의 접수·시작·완료·사용량과 원래 업무의
명시 연결을 확인하면 세션 전체 검사에서 두 종류의 이력을 구분한다. 첫 대상 전에 끝난
사용자 접수 없는 이력과 마지막 대상 이후 새로 접수되어 아직 실행 중인 요청이다.
각각 독립된 사용량과 시각을 확인한 경우에만 해당 수집 대기에서 제외하고 업무 미연결은
그대로 남긴다. 대상 중간의 미연결이나 종료된 수동 요청, 불명확한 근거는 계속 보류한다.
같은 범위의 정리 요청이 교체되면 이전에만 지정된 실행은 원래 업무 연결을 대조할 때만
사용한다. 연결이 빠졌거나 다른 업무에 속하면 정리를 보류하며 임의로 다시 귀속하지 않는다.

입력·종료 훅의 원장 기록에 실패하면 해당 턴의 원본 재시도에 실제 수신 시각을 남긴다.
종료 훅은 당시 확인한 실행기 식별자도 남긴다. 여러 턴의 정보를 보존하고 같은 턴의
원본 시작과 대조해 빈 값만 채운다. [관측 기준](../../operations/docs/work-observation.md#codex-앱-업데이트-확인)에
따라 수신하지 않은 근거를 만들거나 정상 기록을 덮어쓰지 않는다.

복구 대기 중 같은 장치에서 파일 번호가 바뀌면 이전 번호와 각 파일의 확인 크기를
요청에 보존한다. 수집기가 이전 기록을 대조한 교체 이력을 최신 파일부터 거슬러 확인한다.
이전 요청의 크기가 대조한 구간을 넘거나 어느 한 교체라도 확인할 수 없으면 보류한다.
다른 장치로 이동하거나 파일이 짧아지면 기존 요청을 대체하지 않는다.

파일 식별 정보까지 저장한 원본 재시도는 다음 복구 검사에서 보류 여부를 알린다.
그 밖의 기록 오류와 정리 보류, 해제 후 반영 대기는 종류별로 5분간 묶는다. 원본 해석 오류나
식별자·수집 위치 오류는 같은 대화·파일·원인으로 묶는다. 후속 실행은 모두 저장하되 같은
오류로 다시 알리지 않는다. 업무 귀속은 실행별로 검사한다. 비공개 재시도 폴더에는 알림 판정용
해시를 남겨 새 대상·원인이나 해소 뒤 재발을 알린다. 독립 감시기의 원본 대조와 장기 대기도
새 문제가 추가될 때와 정상화 때 알린다. 장기 대기는 각 요청을 처음 관측한 뒤 15분이
지났는지 따로 확인한다. 타이머가 차단되거나 서비스 조회·시작이 실패해도 이 시간은 유지한다.
서비스 오류는 복구 실행 경고로 관리하며 타이머 판정과 각각 한 번씩 갱신한다.
전송 실패는 수락될 때까지 재시도한다.
수집 한도에 도달하거나 쓰는 중인 행이 남아 있으면 다음 주기에 이어 읽는다. 판단이
끝나기 전에는 이전 보류를 유지하고, 이 대기만으로 새 보류나 복구를 알리지 않는다.
재시도 중 기록 오류·정리 보류·반영 대기·복구 보류 중 하나가 알림으로 접수되면
비공개 재시도 폴더의 `.alerted`에 내용 없는 표식을 남긴다. 겹친 요청이 모두 해소되면
복구 완료를 한 번 알리고 표식을 지운다. 실행과 업무가 전혀 없는 직접 정리는 원래 업무와
범위, 완료·검토 및 기록 제거와 연결 해제가 모두 입증되면 미계측으로 구분한다. 인계 증빙은
그대로 두고 해제 뒤의 해당 재시도만 끝낸다. 새 업무 연결은 수정하지 않는다. 원래 연결이나
기록이 여전히 있거나 턴·세션 재검사·충돌이 남으면 보류한다. 일부만 처리됐거나 완료 알림 접수가 실패하면
표식을 유지한다. 경고 없이 끝난 짧은 경합과 일반 정리 인계는 조용히 처리한다.
기본 로컬 경로는 데스크톱 알림이 수락할 때까지 대기 파일을 유지한다. 독립 감시기가 설치된 환경에서는
Slack 전송 대기 파일을 먼저 저장하고 수락 응답이 올 때까지 유지한다.
전송 전에 다시 장애가 발생하면 중간 복구 알림을 새 경고에 합쳐 아직 해결되지 않은 상태를 전달한다.
알림에는 작업명·경로·오류 원문을 넣지 않는다.
원본·연결이 바뀌거나 업무 귀속을 확인할 수 없으면 확인 요청을 보낸다. 이때
`pending --session SESSION`으로 미연결 실행을 확인하고 근거가 있는 실행만 `bind`한다.
수동으로 정리를 재개할 때는 현재 pointer SHA와 해당 업무의 `--work-turn`을 지정한다.
해제 후 반영 대기는 명령 결과의 `work_measurement.recorded`가 `false`이고 `warning`에 안내가 나온다.

세션 시작·입력·종료 훅에서 처음 5초 안에 SQLite 잠금 오류가 나면 새 연결로 한 번 더 시도한다.
경합이 계속되면 저장된 요청은 다음 복구 주기에 재시도한다. 독립 감시기는 첫 경합에서
30초 이상 지나 재확인한 잠금을 원장 장애로 알린다.
수집·인계 등 원장 점검이 끝나면 경합 시각을 지운다. 저장 실패, 읽기 전용과 입출력 오류는 바로 알린다.

원본 읽기에 실패해도 사용자 요청의 세션과 실행 ID를 확인할 수 있으면 업무 연결 안내를 유지한다.
Desktop에서 사용자 접수와 시작을 확인한 상위 실행에 업무가 없으면 종료 전에
그 세션과 실행 ID를 지정해 연결을 요청한다. 기존 정리 작업의 대기·보류 안내나
검사 결과도 함께 전달한다. 정리 작업의 ID를 현재 실행의 소유자로 추정하지 않는다.
같은 실행의 첫 요청만 원장에 표시한다. 중복 종료나 이미 이어진 실행에서는 연결을
다시 요청하지 않는다. 기존 정리 검사와 자동 실행·하위 실행·귀속 충돌의 판정은 유지한다.
확인 근거가 없으면 미연결 상태를 유지한다. 같은 종류의 알림이 이미 대기 중이거나
전송 간격 안에 있으면 감시 서비스를 다시 깨우지 않는다.

### 독립 감시와 운영알림

기존 복구 타이머는 대기 파일이 있어야 실행된다. 훅 미실행이나 타이머 중지는 별도 사용자
타이머에서 매분 점검한다. 상주 프로세스 없이 로그인한 사용자의 권한으로 실행한다.
`scripts/ledger_watchdog.py`의 검토본을 `~/.local/bin/codex-ledger-watchdog.py`로,
`systemd/codex-ledger-watchdog.{timer,service}`를 `~/.config/systemd/user/`에 설치한다.
기존 운영알림 연결을 확인한 뒤 `systemctl --user daemon-reload`와
`systemctl --user enable --now codex-ledger-watchdog.timer`를 실행한다.
첫 실행이 만드는 비공개 `.completion/ledger-watch/`가 Slack 선택 표시다.
유지보수로 중지할 때는 먼저 감시 타이머를 끄고 서비스 시작도 차단한다.
`systemctl --user disable --now codex-ledger-watchdog.timer` 후
`systemctl --user mask --runtime --now codex-ledger-watchdog.service`를 사용한다.
재개할 때는 마스크를 해제하고 타이머를 다시 활성화한다. 임의로 대기 파일을 지우지 않는다.

- 복구 유닛과 소유 원본이 일치할 때 멈춘 복구 타이머를 다시 시작하고 활성 상태를 확인한다.
  복구 서비스가 실패했거나 대기가 2분을 넘고 최근 2분간 실행을 마친 기록이 없을 때
  실행 중이 아닌 서비스에 추가 시작을 요청한다.
  대화 훅과 감시기는 한 번의 관측에서 같은 설치본을 사용한다. 설치기는 진행 중인 감시가
  끝난 뒤 소스를 교체한다. 다른 앱의 훅은 별도로 집계한다. 누락 자동 복원은 승인된
  소유 항목만 후보로 쓰고 전체 설정의 기존 설치 해시까지 정확히 재현할 때만 적용한다.
  코드·권한·신뢰 변경은 자동 승인하지 않는다. 감시 응답이 4분 넘게 없으면 다음 대화 훅에서도
  감시 실행을 요청하고 안내한다. 사용자 서비스 전체가 종료된 동안에는 재개까지 감시가 지연된다.
- 원장의 기존 원본 위치와 설치 후 갱신된 세션 파일을 비교한다. 마지막 처리 위치가 뒤처진
  원본을 순차적으로 다시 읽고, 기록 위치가 끝인 원본도 순환하며 최근 최대 8 MiB의 사용량
  응답 ID를 대조한다. 대조 오류가 남은 원본은 일반 순환과 별도로 점검마다 최대 한 개씩
  재확인한다. 큰 원본에서 이미 지난 기록이 비어 있으면 기존 위치를 되감지 않고
  확인을 요청한다. 수집된 실행은 원래 명시 연결이나 검증된 부모 관계에만 귀속한다.
  원본 보관 종료만으로 누락을 단정하지 않는다. 미수집분이 있는 원본이 사라지면 그 원본만
  확인 대상으로 남긴다. 마지막으로 확인한 크기보다 짧은 파일은 복구로 판정하지 않는다.
  기록 도착과 업무 분류는 구분한다.
- 중첩 실행에서 부모 기록이 아직 없으면 원본별로 처음 확인한 시각부터 3분간 알림을 유예한다.
  그 사이 원본이 사라져도 대조가 끝날 때까지 미해결로 남긴다. 실행 식별 정보의 불일치는
  즉시 알린다. 이 두 원인은 각각 처음 알린 뒤 같은 원인이 다른 원본에서 이어져도 다시 알리지
  않는다. 그 밖의 오류는 원본과 검사 종류별로 구분한다. 모든 원본을 다시 확인해 문제가
  해소됐을 때만 정상화를 알리고, 해소 뒤 재발은 새로 알린다.
- 비공개 `ledger-watch/health.json`의 `problems`에는 검사 종류와 경로를 합친 해시를,
  `source_causes`에는 해당 해시별 중첩 실행 오류 유형을 남긴다. 원장 점검의 마지막 오류는
  복구 뒤에도 `last_ledger_error`에 남는다. 시각·검사 단계·오류 분류와 확인된 SQLite
  확장 오류 코드 또는 운영체제 오류 번호만 저장한다. 현재 장애 여부는 `incidents`에서 확인한다.
- 종료되지 않은 자식 원본의 NUL 구간과 사용량이 있으나 명시적 배정 근거가 없는 완료 실행은
  각각 원본과 원장에 미확인으로 남는다. `health.json`의 `reviewable`에는 검토 가능한
  구간과 직접 입력·자동 재개의 비식별 해시만 둔다. 자식 원본은 파일 식별자·변경 시각·위치·
  길이·부모를, 귀속은 세션·턴·관측 내용·사용량 기록 전부를 대조한다.
  담당자가 원본과 부모 중단·재개, 귀속 근거 부재를 개별 검토한 경우에만 감시기의
  `checking.lock`을 잡고 최신 후보와 일치하는 해시를 같은 유형의 `reviewed`에 반영한다.
  전송 없이 사본에서 재검사해 인계 확인까지 끝나고 같은 유형에 다른 문제가 없는 경우에만
  검토 근거와 해당 `incidents` 시각·`*_notified` 키를 같은 상태의 `history`로 옮긴다.
  이때 기존 상태와 일치하는지 재확인해 한 번에 교체한다. 미확인 인계·다른 문제·전송 대기가
  있으면 그 경보를 유지한다. 검토 이관은 정상 복구로 통지하지 않는다.
  실제 미수집량·미귀속은 유지한다. 조건이 사라지거나 바뀌면
  해당 예외는 만료하고 새 누락은 다시 경고한다. 날짜나 세션 전체를 제외하지 않는다.
- [관측기에서 확인한 실행 종류](../../operations/docs/work-observation.md#codex-앱-업데이트-확인)에
  따라 사용자 접수가 없는 반복·정시 예약, 자동 재개, 앱 도구의 대화 생성과 메시지 전달은
  같은 턴의 사용량을 확인한다.
  진행 중이거나 중단된 실행도 이 두 근거가 있으면 사용자 입력 신호를 요구하지 않는다.
  실행이 완료되면 세션의 최근 종료 훅 시각을 확인한다. 이후 턴이 같은 세션의 종료 시각을
  갱신할 수 있어 개별 종료 훅의 수신을 모두 입증하지는 못한다. 별도의 사용자 입력 훅을 기대하거나 일반 업무
  귀속을 요구하지 않는 대상은 예약과 기존 대화에 전달된 앱 메시지다. 자동 재개·앱 생성·목표 계속 실행은 사용자 입력 신호만 구분하며 업무 연결과
  중단 경계 대조는 유지한다. 수동 입력, 사용량이 빠진 실행과 종료 신호 누락은 계속 점검한다.
  관측기가 [원본 대조 기준](../../operations/docs/work-observation.md)에 따라 확정한 정시·반복 예약 및
  안드로이드 입력의 응답 전 한도 거절은 `quota_rejected`로 집계한다. 단일 비대화형
  실행은 `exec_response`와 `exec_failed`로 구분한다. 실제 사용량을 유지하며 이 세 유형은
  훅 검증 성공으로 세지 않는다. 뒤늦게 다른 실행 근거가 나타나면 다시 검사한다.
  감시기는 원본에서 직접 확인한 한도 거절의 해시만 감시 상태의 `quota_rejections`에 남긴다.
  실행 점검과 앱 호환성 점검은 [같은 원본 대조 기준](../../operations/docs/work-observation.md)을
  적용한다. 확인한 실행의 원본 보관이 끝났다는 이유만으로 훅 누락·미배정·호환성 경고를
  보내지 않는다. 원본 대조가 끝나지 않은 기록과 실제 복구 대기는 별도로 점검한다.
  대기 중인 정리 인계는 다른 업무 ID를 가리키는 경우에도 원래 턴과 범위의 명시 결속이
  확인되면 기존 완료 절차로 정산한다. 원래 업무나 범위 근거가 없으면 인계를 보존한다.
  인계 충돌은 업무 연결 경고로 남기고 다음 인계와 원본 수집은 계속한다. 잠금 경합으로
  인계 확인을 건너뛰면 기존 경고를 유지한다.
- 설치 검토와 원장 연결이 정상일 때 기존 점검 안에서 앱 업데이트와 실제 사용 기록을 대조한다.
  호환성 점검에서 SQLite 읽기 전용 오류 `SQLITE_READONLY_ROLLBACK`(776)이 발생하면
  진단을 남기고 50밀리초 뒤 새 읽기 전용 연결로 이 점검만 한 번 더 수행한다.
  같은 오류가 이어지면 즉시 알린다. 그 밖의 읽기 전용 오류와 입출력 오류는 첫 실패 때 알린다.
  이전 관측 구간의 새 실패만 발견하면 이전 실행 재검사로 알린다. 같은 유형이라도
  현재 구간에서 새로 실패하면 별도로 알린다. 검사 자체가 실패한 동안에는 기존 원인을
  유지한다. 모든 원인이 해소되면 한 번 정상화를 알린다. 상태는 `ledger-watch/health.json`의
  `compatibility`와 `compatibility_notified`에 남는다. 설정 조회와 실제 사용 확인은 분리하며
  검증되지 않은 신뢰·권한 변경을 승인하지 않는다.
- `#운영알림`에 [하네스]로 장애·누락·조치·복구를 구분한다. 정상 점검과 정기 요약은
  보내지 않는다. 훅 실행 미확인은 유형이 처음 열릴 때, 업무 연결 확인 필요는 새 미배정 실행이
  추가되거나 인계 문제 유형이 처음 열릴 때 알린다.
  단, 원본이 확인된 `orca_desktop`의 사용자 대화에서 첫 실행의 시작 유형이 명시적으로
  비어 있고 종료 실행기 정보가 없으며
  접수·종료 시각과 사용량이 정상인 미배정 실행이 몰리면 첫 알림부터 15분간 한 번만 알린다.
  최초 시각과 해당 실행 해시는 `assignment_batch`에 둔다. 각 실행은 별도로 대조하고
  `assignment_notified`에 남긴다. 이전 묶음이 모두 해소되거나 근거가 바뀌면 즉시 다시
  판정한다. 다른 실행, 사용량 이상, 인계 문제는 묶지 않는다.
  열린 상태에서는 시간이 지나거나 미해결 수가 줄어도
  반복하지 않고, 정상화 뒤 재발은 새로 알린다.
  다른 장애 유형의 기존 재알림 주기는 바꾸지 않는다.
  기존 운영알림 전용 연결만 사용하고 정상 일일보고 연결은 사용하지 않는다.
  Slack 접수 실패 시 대기 파일을 보존하고 재시도하며 대화 훅에도 전달 지연을 표시한다.
  확인 전 연결이 끊기면 같은 알림이 다시 전달될 수 있다. 호스트나 네트워크가 끊긴 동안
  실시간 외부 통지는 보장되지 않는다. 장애 대응 시 사용자 서비스의 상태, 마지막 실행과
  `ledger-watch/health.json`의 미해결 항목을 확인한다.

사용량·분류·실험은 [operations의 관측 계약](../../operations/docs/work-improvement.md#업무별-자동-관측)이
소유한다. `Stop`이나 계측 성공만으로 정리 완료를 선언하지 않는다.
정리 명령에는 현재 목표의 `--work-turn TURN`을 함께 전달한다. 여러 턴은 반복 지정하며
이전 연결만 보고 새 요청을 같은 업무로 추정하지 않는다. 성공한 정리가 마지막 실행과
최소 검증 근거를 자동 결속하고, 마지막 응답의 사용량은 종료 훅에서 정산한다. 분류가
빠졌으면 handoff를 보존해 후속 `bind`에서 회수하며 원래 작업의 정리를 막지 않는다.
턴을 생략한 기존 호출도 이미 결속된 실행과 정리 결과는 자동 보존한다. 확인되지 않은
새 실행을 이전 목표에 추정해 합치지 않는다.

필수 owner 조건은 작업 기록을 삭제하는 공통 경로에서 검사한다. 삭제가 중단된 뒤
`complete/unbind/release`를 재시도해도 현재 `--work-turn`을 전달하고 같은 삭제 전 검사를
다시 수행한다. 필수 조건이 미완료이면 남은 기록과 세션 연결을 보존한다.

`waiting`은 해당 작업의 종료 조건이 남았다는 뜻이다. 승인 범위에서 실행할 수 있는
병합·적용·정리는 종료 보고 전에 마친다. 다른 세션의 작업은 담당과 현재 실행 상태를
확인한 뒤 [기존 인수·인계 절차](#새-프로세스와-세션에서-이어가기)에 따라 원래 작업을
이어간다. 인계한 경우에는 받을 작업이나 세션과 실제 접수 결과를 원래 작업 기록에 남긴다.

지금 해결할 수 없는 항목마다 `outcome`의 상태 근거와 종료 보고에 마지막 확인 결과,
남은 조치, 멈춘 구체적인 이유와 확인 근거, 담당 작업이나 세션, 재개 조건과 그다음 행동을
남긴다. 승인이 필요한 경우에는 기존 승인을 확인하고, 새로 결정할 대상과 행동을 적는다.
인계 접수가 미확인이면 그 상태와 다음 확인 방법을 적는다. 세션을 닫을 수 있는지와
연결된 작업의 완료 여부는 각각 판단한다.

`waiting`이나 검사 오류만으로 파일 손상·유실을 판단하지 않는다.

| 필요한 조치 | 설명에 사용할 표현 |
| --- | --- |
| 중단된 실행을 이어감 | 작업 재개 |
| 다른 작업이 바꾼 소유 계약을 검토함 (`recover-owner`) | 변경된 소유 계약 재확인 |
| 경로의 장치 식별자가 달라져 검사 조건을 확인함 (`recover-filesystem`) | 식별자 재확인 |
| 적용 결과가 불명확한 실행을 조회함 | 처리 결과 확인 |
| 확인된 파일 손상·유실을 원본이나 백업으로 되돌림 | 파일 복원 |

손상·유실이 확인된 경우에는 해당 파일과 확인 근거를 밝힌다. 내부 `recovery` 범주와
`recover-*` 명령명은 중단·조건 변경 처리도 포함하므로, 그대로 '파일 복구 대기'로 옮기지 않는다.
상태 설명을 위해 완료된 산출물의 내용 검토를 다시 시작하지 않는다.

`recover-filesystem`은 같은 경로·inode에서 장치 번호(device)만 달라진 경우의 재확인이다.
원래 scope, 변경 목록, 현재 요청, 이전 pointer와 독립 검토를 결합하며, 이미
`filesystem_recovery`가 연결된 작업에는 다시 추가할 수 없다.
기존 owner 재확인과 `source_preservation`은 원래 근거·검사를 보존한 채 함께 사용할 수 있다. owner bytes도 추가로 바뀌었으면
이전 evidence/review를 보존한 최신 owner 연결을 먼저 검토한다. 경로·inode나 원래 scope를
바꾸는 우회는 허용하지 않으며 각 연결의 현재 검사도 모두 통과해야 한다.
재확인할 identity 목록은 scope뿐 아니라 기존 owner evidence의 repository·remote binding도
포함하며 누적 자원의 remote binding도 같은 목록으로 대조한다. 검토된 device 변경만 scope와 자원 관측의 메모리에 함께 투영하며 기존 evidence/review bytes를
다시 쓰지 않는다. 이미 현재 identity인 항목과 과거 identity인 항목도 같은 검토로 대조한다.
추가 owner 연결 뒤에도 `previous`의 identity 계보를 보존하고, 저장할 새 연결을 포함한
상태로 먼저 검사한다. 업무 저장소 목록 밖 owner의 기존 device 근거도 누락하지 않는다.
파일 내용을 쓰거나 복원하지 않고, 완료·삭제를 수행하지 않으며 기존 검사를 유지한다.
입력은 `completion_hook.py recover-filesystem --help`와 현재 검사 계약을 따른다.
owner bytes도 동시에 바뀌어 두 재확인이 서로 먼저 필요하면, `--owner-recovery`와
`--owner-recovery-sha256`으로 기존 형식의 독립 검토된 `{evidence,review}` binding을
함께 전달한다. 원 pointer SHA와 이전 owner binding을 유지하고 두 근거·현재 owner·
filesystem 검증을 같은 proposed state에서 모두 통과한 뒤 한 CAS로만 반영한다.
한쪽 실패는 기존 pointer를 바꾸지 않으며 완료·품질 의무를 줄이지 않는다.

## 범위를 먼저 고정하기

저장소 변경 작업은 별도 `정리` 요청이 없어도 이 계약에 연결한다. 명시적인 정리 요청도
같은 절차를 따른다. 현재 `session_id`와 작업 ID로 첫 변경·작업 branch/worktree 생성 전에
`arm`을 실행한다. 읽기 전용 조사·리뷰와 단순 질문만 하는 작업에는 새 변경 범위를 만들지 않는다.
반환되는 pointer 경로와 SHA를 현재 작업 기록에 참조한다. 세션 ID는 훅의 추가 문맥 또는
현재 실행 호스트의 식별자를 사용하며 임의의 다른 세션을 지정하지 않는다.

완료 순서는 변경에 필요한 검증·독립 리뷰, 승인된 main·원격 반영, 필요한 실제 사용본 갱신,
이번 작업의 branch/worktree·임시 자원 정리, 최종 현재 상태 검사로 잇는다. 충돌·검증 실패나
승인 제한으로 남은 단계는 변경을 보존하고 미완료 근거로 남긴다. 다른 작업의 자원은 건드리지 않는다.

훅은 Desktop 안의 경로와 Git common-dir가 Desktop인 외부 worktree에도 같은 안내를
전달한다. 위치 확인은 해당 경로의 읽기 전용 Git 조회만 사용하며, 연결된 작업이 없는
채팅을 자동으로 arm하거나 임의로 병합·삭제하지 않는다.

```sh
python3 scripts/completion_hook.py arm --session SESSION_ID --task-id TASK_ID
python3 scripts/check_completion.py prepare --seed /absolute/seed.json --output /absolute/scope.json
```

구체적인 CLI 입력은 각 명령의 `--help`와 [검증 계약](../scripts/check_completion.py)을
따른다. JSON에는 실행할 shell 명령을 넣지 않는다. seed는 다음을 묶는다.

- 원래 사용자 요청·승인 근거의 경로와 SHA, 작업·세션 식별자, 현재 소유 계약의 경로와 SHA.
- 모든 완료 범주와 고정된 obligation ID. 적용하지 않는 범주는 이유와 고정된 소유 계약 근거.
- 대상 저장소, 필요한 제한된 산출물 경로, `arm`이 반환한 state 경로와 실행 workspace.
- 큐에서는 `ops.py request-digest --request /absolute/request.json`의 정규화한 요청 SHA.
  이 SHA는 `completion` 필드만 제외하므로 서로를 hash하는 순환을 만들지 않는다.
  직접 채팅에서는 원래 요청 바이트의 SHA를 사용한다.

직접 작업의 요청·seed·scope·관측·result·리뷰는 저장소 밖의 전용 임시 폴더에 모으고
seed의 `record_root`에는 `arm`이 반환한 절대경로를 지정한다. 기본 상위 경로는 `.github`
체크아웃과 같은 디렉터리의 비공개 `.completion-records`다. 호스트에서
`CODEX_COMPLETION_RECORD_PARENT`를 지정하면 Git 체크아웃 밖의 다른 비공개 지속 경로를
쓸 수 있다. 해당 경로는 `arm`부터 `complete`까지 실제 실행 경계에서 쓰기 가능해야 한다.
`prepare`는 할당된 폴더의 device/inode를 고정한다.
`bind` 전에 폴더가 실제로 없어졌고 원래 파일시스템을 확인할 수 있으면, 같은 session과 task에
`arm --expected-sha256`으로 현재 pointer SHA를 지정해 새 폴더를 할당할 수 있다. 이미 접수한
예약과 근거는 유지하며, 원래 기록의 현재 부재와 정확한 pointer를 다시 확인한다.
이 폴더는 제품 산출물이나 영구 기록이 아니며 Git ignore 여부로 보존하지 않는다.
`bind`는 선택한 요청·범위·리뷰와 재발 방지 계획·사례의 정확한 바이트를 기존 private
작업 상태에 함께 저장한다. 참조의 path/SHA는 출처와 원문 식별이며, 게시된 통제 입력을
다시 읽기 위해 임시 파일이 계속 남아 있을 필요는 없다. 이후 자원·상태 근거, 최종 기대값·
리뷰와 선택한 과거 관측도 같은 lock/CAS에 결합한다. 현재 소스·owner·산출물·설치본은
계속 실제 파일과 원격 상태에서 검사한다. 원래 owner의 명시된 시작 사본은 과거 입력이다.
무관한 로그·seed·wheel을 통째로 저장하지 않는다. 통제 원문과 누적 기록에 임의의 개수·용량
상한을 두지 않는다. 형식·중복·정확한 digest·경로·소유권 검사를 유지하며 유효하지 않은 입력은
기존 상태를 보존하고 거절한다.
실제 장기 작업의 state는 기본 `.completion/`에 두며 `--bindings`를 휘발성 폴더로 옮기지 않는다.

소스·사용본·소유 계약·workspace·자원 목록과 겹치는 경로는 거부한다. 최종 리뷰는
scope/result SHA와 함께 `record_inventory_sha256`을 묶는다. 값은
`check_completion.reviewed_record_inventory(scope["record_root"], final_review_path)`로 구한다.
리뷰 자신의 파일은 목록에서 제외하고 호출자가 전달한 최종 리뷰 SHA로 별도 결속한다.
리뷰는 다른 파일과 하위 폴더의 정확한 목록·bytes·identity가 모두 폐기 가능한지 확인한다.
이미 정식 작업 기록에 필요한 결과가 있으면 완료 receipt나 별도 보고 파일을 추가하지 않는다.

`prepare`는 시작 Git ref·worktree·dirty bytes·stash와 산출물 bytes, 저장소 common-dir
identity, 허용된 원격 identity, 실제 검사 바이너리·환경을 고정한다. 불필요한 전체 Desktop
스캔 대신 작업 소유 위치만 지정한다. baseline 이전 자원은 자동으로 이번 작업 소유가 되지 않는다.
dirty bytes에는 stage된 파일의 index mode·blob·stage와 작업 파일 bytes를 각각 포함한다.
같은 상태 문자열로 다시 stage해도 기존 변경의 손실을 구분한다.

수정할 소유 문서는 처음부터 `git_source`의 파일 목록에 선언한다. `prepare`는 현재 owner
bytes가 HEAD에 보존된 경우 원래 계약의 repository identity·revision·파일·SHA를
`owners[].original`에 고정한다. 최종 result의 `owner_updates`는 그 정확한 owner 경로와
검토된 최종 SHA를 담고, 승인된 삭제는 `null`로 명시한다. `git_source`의 같은 파일 기대값도
`null`로 두며 로컬·원격 기준 커밋과 작업 경로 모두에서 부재를 확인한다. 삭제 표기는 처음부터
수정 대상으로 선언된 owner에만 허용하고 일반 소스 누락·조회 오류는 실패한다.
최종 독립 리뷰가 이 정확한 기대값을 result와 함께 검토한다. 원래 계약·요청·의무를
바꾸지 않으며 선언하지 않은 owner 변경과 예상하지 않은 현재 bytes는 거부한다.
N/A 근거는 고정한 원래 owner를 가리키고, 변경 뒤 타당성도 최종 리뷰에서 확인한다.
Git에 원래 bytes가 없는 기존 dirty owner는 첫 수정 전에 원본 bytes를 대상 저장소 밖의
별도 일반 파일에 보존하고 seed의 `owner_snapshots`에 정확한 owner 경로별 사본 참조를
명시할 수 있다. 사본은 symlink·hardlink가 아닌 일반 파일이며, 현재 owner와 같은
SHA여야 한다. 해당 owner는 여전히 `git_source`에 선언해야 한다.

```json
{
  "owner_snapshots": {
    "/absolute/repository/README.md": {
      "path": "/absolute/retained-originals/README.md",
      "sha256": "SAME_SHA256_AS_THE_CURRENT_OWNER"
    }
  }
}
```

`prepare`는 이 참조를 repository identity·상대 파일 경로와 함께 `owners[].original.snapshot`에
고정한다. Git revision과 사본 중 하나만 원본으로 사용하며 묵시적인 대체는 하지 않는다.
준비·검사는 원본을 쓰거나 Git index를 바꾸지 않는다. 범위 리뷰는 인계·수정 승인과 원본
보존을 확인하고, 이후 `owner_updates`·최종 독립 리뷰·canonical source·baseline/index 보존
검사는 그대로 적용한다. 사본은 매 검사 전후에 다시 확인하므로 삭제·변조하면 실패한다.
사본은 임시 정리 대상으로 예약하지 않고, 원래 scope의 검사·작업 재개가 의존하는 동안 해당
작업 소유자의 근거로 보존한다. 사본 없이 dirty owner를 수정 대상으로 묶는 것은 계속 거부한다.
미변경 계약은 현재 SHA를 계속 대조하며, 이미 고정된 scope에 이 근거를 소급 추가하지 않는다.

독립 검토자가 실제 요청·승인·소유 계약과 이 정확한 범위 파일을 확인한다. 통과 후
`scope_sha256`와 `status: No Findings`를 담은 검토 참조를 `bind`에 전달한다. 이 참조의
형식·hash는 대상 일치만 확인하며, 실제 독립 검토와 의미 판단은 대체하지 않는다.
고정 범위를 바꾸어 실패를 지우지 않는다. 범위 변경이나 작업 재개가 필요하면 원래 근거를 유지하고
소유자의 재검토를 받는다.

## 고정 이후 변경된 소유 계약 재확인

다른 작업이 수정한 소유 계약 때문에 기존 waiting 세션의 현재 hash 검사가 막혔으면
원래 scope·요청·baseline·의무·예약 자원을 유지한 채 `recover-owner`를 사용한다.
변경된 기존 owner의 정확한 목록을 한 evidence에 고정하고 중복·새 owner를 거부한다.
각 변경 전 bytes와 독립 검토한 현재 bytes를 같은 Git repository identity·정확한 owner 파일의
전체 revision·SHA에 묶는다. 근거는 scope SHA·task/session, 승인 참조, 현재 canonical
main/remote의 `git_source` definition/expected를 포함하고 source 파일 목록에 owner를 넣는다.
독립 리뷰는 scope SHA·recovery evidence SHA·`No Findings`를 정확히 묶는다.

```sh
python3 scripts/completion_hook.py recover-owner --session SESSION_ID --expected-sha256 POINTER_SHA --evidence /absolute/recovery.json --evidence-sha256 RECOVERY_SHA --review /absolute/recovery-review.json --review-sha256 REVIEW_SHA
```

이 명령은 기존 waiting pointer에 그 목록의 evidence/review 참조 한 쌍만 CAS로 추가한다.
원래 scope에 있고 planned-edit `original`이 없는 owner에만 적용하며 scope를 재고정하거나
`owner_updates` 허용 경로를 늘리지 않는다. 상태 근거와 이전 리뷰도 보존하고 재개는
별도 `outcome working`으로 한다. 추가 drift는 새 evidence의 `previous`에 현재
`{evidence, review}`를 그대로 결속해 이어간다. 기존 근거 파일을 덮어쓰거나 이전 연결을
생략하지 않는다. 새 목록은 이전 owner를 모두 포함하며 각 원래 bytes부터 현재 bytes까지
대조한다. 연결 수에 임의 상한을 두지 않으며 순환·동일 bytes 재연결을 거부한다. 과거 연결은 고정 Git
bytes·identity·리뷰를 확인하고, 최신 연결만 현재 canonical source와 대조한다.
최종 리뷰는 기존 scope/result SHA와 추가 `owner_recovery_sha256`를 묶는다.
검사 전후에 원래 owner의 Git bytes, 현재 owner·canonical source와 변경 재확인 리뷰를 다시
확인한다. 다른 owner 변경, 새 drift, 원래 의무 실패·살아 있는 임시 자원은 계속 거부한다.
이 hash 형식이 승인·독립 검토의 의미를 대신하지 않으며 선언 안 된 임의 작업을 허용하지 않는다.

원래 owner가 `original` 없는 path/SHA 참조라면 Git 이력 대신 확보된 원문 사본을
명시적으로 결속할 수 있다. owner 항목은 `owner_path`와
`snapshots: {original: {path, sha256}, current: {path, sha256}}`만 담는다.
original 사본의 SHA는 고정 scope의 원래 SHA와 같아야 하고, current 사본의 SHA는
동일 owner 경로의 실제 현재 bytes와 같아야 한다. 두 사본은 owner 경로와 별개인
보존 파일이며 일반 입력의 크기·symlink·hardlink 검사를 그대로 받는다.
원문을 추측하거나 Git 검증 실패 뒤 자동 대체하지 않는다. planned edit은 이 형식을
사용할 수 없다. 기존 scope·권한 근거·독립 리뷰·waiting/CAS·최종 재대조는 유지한다.

## 같은 파일의 타 소유 구간 보존

`git_source`의 기본 검사는 게시된 local/remote main과 작업 파일의 전체 SHA를 대조한다.
동일 파일의 독립된 타 작업 구간을 미커밋 상태로 보존해야 하면, 이를 타 작업의 완료
조건으로 바꾸거나 파일 전체 검사를 끄지 않는다. 원래 `owner_snapshots`와 시작 main에
이미 있던 차이 중 보존할 구간만 별도 evidence와 독립 리뷰로 고정한다.

`preserve-source`는 기존 waiting pointer에 `source_preservation` evidence/review 한 쌍을
CAS로 한 번만 추가한다. 원래 scope·요청·범위 리뷰·상태 근거·자원을 덮어쓰지 않는다.
evidence는 `scope_sha256`, `task_id`, `session_id`, 바로 이전 pointer의
`previous_state_sha256`, `authorization` 경로/SHA, 변경 `reason`, `files`를 담는다.
각 file은 기존 `git_source`의 `check_id`와 `file`, 보존 구간의 타 소유 `owner`·`basis`
경로/SHA 목록, `ranges`를 명시한다. 새 파일이나 의무 누락은 허용하지 않는다.

```json
{
  "check_id": "owned-source",
  "file": "README.md",
  "owner": "the existing independent task",
  "basis": [{"path": "/absolute/ownership-evidence.json", "sha256": "EVIDENCE_SHA256"}],
  "ranges": [{"base": [10, 30], "snapshot": [10, 45]}]
}
```

`base`는 baseline에 고정한 main의 파일, `snapshot`은 해당 owner의 기존 원본 사본을
가리킨다. 구간은 UTF-8 문자나 행 번호가 아닌 **0부터 시작하는 byte 위치 `[시작, 끝)`**다.
변경 부분과 함께 각 파일에서 한 번만 나타나는 정확한 문맥을 포함한다. 구간은 각 원본에서
순서대로 겹침 없이 선언하며, 비어 있거나 모호한 문맥은 거부한다. 소유권은 문맥으로
추정하지 않는다. 기존 승인·소유 근거와 독립 검토가 타 소유 구간의 경계를 판단한다.

독립 리뷰는 정확히 `scope_sha256`, `source_preservation_sha256`, `status: No Findings`를
묶는다. 다음 명령은 evidence가 기록한 바로 이전 pointer SHA를 요구한다.

```sh
python3 scripts/completion_hook.py preserve-source --session SESSION_ID --expected-sha256 POINTER_SHA --evidence /absolute/preservation.json --evidence-sha256 PRESERVATION_SHA --review /absolute/preservation-review.json --review-sha256 REVIEW_SHA
```

재개는 기존 `outcome working`으로 별도 수행한다. 선언을 교체하거나 scope를 다시 bind하지
않는다. 최종 리뷰는 기존 scope/result SHA에 `source_preservation_sha256`도 묶는다.
`owner_recovery`가 함께 있으면 그 SHA도 계속 요구한다.

검사는 게시된 local/remote main의 전체 SHA를 유지하고, 검토된 게시본의 정확한 문맥에만
원래 사본의 보존 구간을 다시 넣어 작업 파일 전체를 대조한다. fuzzy 적용은 하지 않는다.
자기 변경이 미게시 상태이거나, 미등록 차이·타인 구간 손실·문맥 변경·파일 삭제가 있으면
실패한다. baseline의 원래 index blob으로 각 보존 구간의 staged 여부도 확인한다. 시작 main에
선언한 staged 구간을 적용한 bytes가 원래 index 전체와 같아야 한다. 그 밖의 초기 staged 변경은
자기 변경이라도 이 계약에서 묵시적으로 인수하지 않고 정정 연결 전에 거부한다. 현재 index는
게시본에 원래 staged였던 타 소유 구간만 적용한 bytes와 원래 mode를 유지해야 한다.
부분 stage·충돌·모호한 문맥·원래 blob 부재는 거부한다. 같은 파일의 내용 예외로도 타 소유
stage 손실이나 새 stage를 숨길 수 없다. 사본·승인·소유 근거·보존 리뷰는 검사 전후 재확인한다.
이 연결은 baseline/index 변경의 예외를 자동 부여하지 않는다. 기존 정확한 분류·최종 리뷰·
자원·CAS 검사도 유지한다.

## 완료 범주

업무별 검증은 원래 owner가 실제 도구로 만든 JSON 관측을 기존 `evidence` 검사에 연결한다.
`target`은 `path`와 선택적 `assertions: [{path: ["checks", "playable"], equals: true}]`를 받는다.
assertion 경로와 기대값은 scope에서 미리 고정한다. 누락 값, 실패 값과 boolean/숫자의
혼용은 완료를 거부하며, 최종 단계에서 관측 바이트와 조건을 다시 검사한다.
코드의 정상·실패·동시 실행, 글·지원서의 원문 근거와 필수 내용, 영상의 실제 재생·음성·
화면 검수, 운영의 실제 인수·실행·적용 중 해당 업무에 필요한 조건을 원래 계약에서 고른다.
이 목록은 새 도메인 기준이나 공통 점수를 정의하지 않는다. JSON의 참과 hash만으로 실행과
의미 품질을 입증할 수 없으므로, 실제 도구 출력·정확한 산출물·검토 근거도 owner가 대조한다.

operations에 명시적으로 연결한 원래 수정이 미완료이면 입력 삭제 전에 완료를 거부한다.
이 거부는 선택적 계측 장애와 구분한다. 계측 모듈의 부재·접근 실패는 기존 대기 경계를
유지하며, scope에 고정한 필수 `improvement`·업무별 검사는 공통 검사기가 직접 수행한다.
Stop의 1회 continuation은 현재 실행 중인 승인 업무의 미완료를 같은 에이전트에 돌려준다.
실제 호스트 continuation과 직접 함수·CLI 시험을 구분하고, 종료된 채팅의 무인 깨움·
재개 성공으로 표시하지 않는다.

### 재발 방지 검증

실패를 고치거나 재발 방지를 요청받은 작업은 범위 리뷰에서 `quality`에 `improvement`
검사를 연결한다. “주의하겠다”, 규칙 추가나 파일의 존재만으로 해결을 판정하지 않는다.
개선 요청인데 이 검사가 빠진 범위는 독립 범위 리뷰에서 수정한다. 자연어 의도의 판별과
기준·표본의 적절성은 그 리뷰의 책임이며, 검사기는 선언하지 않은 임의 채팅을 감지하지 않는다.

[check_improvement.py](../scripts/check_improvement.py)는 사전 고정한 JSON 관측의 값과
정확한 입력·후보·실제 사용 파일을 대조한다. 명령·모델·배포를 실행하거나 새 원장을 만들지
않는다. 관측 생성은 원래 도메인의 실행 도구가, 의미·실행의 진실성과 독립성은 기존 리뷰가
담당한다. 결과 파일의 `passed: true` 자기신고를 읽는 방식으로 대체하지 않는다.

1. 기존 작업 기록에서 관측된 문제, 판정 기준과 근거, 수정 전 구현 SHA, 서로 다른 재현·전이
   입력과 수정 전 관측을 준비한다. 기준이 없으면 원래 소유 위치에서 기준을 수립·검토하고
   고정한다. 기준이 없는 채로 완료하거나, 실패한 후보에 맞춰 기대값을 고치지 않는다.
2. 아래 계획을 확인한 뒤 그 정확한 path/SHA를 scope에 묶는다. 재현 사례에서 실제 기준
   위반이 하나 이상 확인돼야 하며, 별도 입력의 전이 사례도 있어야 한다. 실제 도메인 실행이
   없으면 합성 사례라고 밝히며 채용·시청 성과로 표시하지 않는다.
3. 승인된 후보를 원래 도구로 실행해 같은 입력의 수정 후 관측을 만든다. 사례 전체의 고정
   기대값을 통과하고 검토한 후보가 실제 사용 경로와 일치해야 한다. 후보 실패는 기각한다.
4. 최종 완료 리뷰에서 정확한 계획·관측·후보·적용 및 남은 실제 성과 관측 조건을 함께 확인한다.
   다음 실제 관측에서 재발과 결과를 기존 owner 기록에 누적한다. 검증된 수정과 미래 성과
   관측 대기는 구분하며, 예정되지 않은 자동 확인을 약속하지 않는다.

계획의 필수 필드는 `task_id`, `problem`, `criterion`, `basis`(기존 owner 근거 path/SHA),
`baseline_sha256`, `cases`다. basis가 처음부터 수정 대상으로 선언한 owner의 정확한
path/SHA와 일치하면 기존 `owners[].original`의 Git 원문 또는 외부 사본을 검증한다.
현재 owner의 검토된 `owner_updates`와 source 검사는 그대로 유지한다. 선언하지 않은
근거의 변경은 거부한다. 완료 검사는 고정 scope의 owner 연결을 전달하며, 독립 CLI는 현재 근거를
계속 대조한다. 계획·기준·기대값을 수정한 문서로 바꾸지 않는다. 각 case는 `id`, `phase` (`reproduction` 또는 `transfer`),
`input`과 `baseline`(각 path/SHA), `assertions`를 가진다. assertion은 JSON object의 key
경로 `path: ["complete"]`와 고정한 `equals: false` 같은 값 비교다. case·assertion·key 경로에 임의 수량 상한을 두지 않으며 입력 bytes와 path는 사례 사이에
중복하지 않는다.

각 수정 전후 관측은 `case_id`, `input_sha256`, `implementation_sha256`, `result`를 가진다.
수정 전 implementation은 계획의 baseline SHA, 수정 후는 아래 candidate 참조 목록의
canonical JSON (`sort_keys=True`, separators `(',', ':')`, UTF-8, 추가 newline 없음)의 SHA다.
`result`에는 원래 도구가 실제로 관측한 JSON 값을 넣으며 checker가 assertion을 직접 비교한다.

최종 record는 `plan_sha256`, `candidate`(정확한 source path/SHA 목록), 계획 순서의
`cases: [{"id": "…", "after": {"path": "…", "sha256": "…"}}]`, candidate와 같은 순서의
`application: [{"source": {"path": "…", "sha256": "…"}, "installed_path": "…"}]`를 가진다.
설치 없이 원본 경로를 직접 사용하는 도구는 그 실제 파일 경로를 `installed_path`로 쓴다.
관측과 참조는 일반 UTF-8 JSON 파일이며 원문 값·비밀정보를 공개 Git에 넣지 않는다.

```sh
python3 scripts/check_improvement.py --plan /absolute/plan.json --plan-sha256 PLAN_SHA --task-id TASK_ID
python3 scripts/check_improvement.py --plan /absolute/plan.json --plan-sha256 PLAN_SHA --task-id TASK_ID --record /absolute/record.json --record-sha256 RECORD_SHA
```

첫 명령은 수정 전 계획 검증일 뿐 개선 완료가 아니다. 다음 검사를 범위의 `checks`에 넣는다.

```json
{
  "id": "prevention",
  "category": "quality",
  "kind": "improvement",
  "target": {
    "path": "/absolute/record.json",
    "plan": {"path": "/absolute/plan.json", "sha256": "PLAN_SHA"}
  }
}
```

최종 result의 같은 ID는 `{"sha256": "RECORD_SHA"}`다. 계획·입력·관측의 누락/변조,
재현 실패 부재, 수정 후 실패·전이 회귀, 적용본 불일치나 고정한 검사 result 누락은 완료를
거부한다. 검사 후에도 참조와 적용본을 재대조한다. 값·hash의 일치는 실제 실행·의미 품질,
원인 해결의 일반성이나 미래 성과를 증명하지 않는다. 관측된 사례에서의 통과만 보고한다.

| 범주 | 확인할 결과 |
| --- | --- |
| source | 승인된 변경의 commit, main 반영, 허용된 원격의 현재 ref 및 정확한 변경 파일 보존 |
| usage | 실제 사용하는 설치·링크·빌드·실행본 갱신, 실제 진입점 호출과 필요한 동작 |
| deployment | 운영 배포 필요 여부와 근거; 필요하면 승인 범위·배포본 revision·health·마이그레이션·문제 발생 시 되돌릴 조건 |
| quality | 변경 위험에 맞는 검증, 현재 정확한 산출물의 독립 코드·문서 리뷰 |
| artifacts | 최종 산출물의 소유 위치와 보존 확인, 임시 복사·payload·log의 정리 |
| git_resources | task local/remote branch, worktree·점유·앱 attachment, stash·미커밋 변경 |
| temporary_resources | 작업이 만든 파일·프로세스 및 자식·탭·서버·세션 자원의 현재 소유 상태 |
| recovery | 중단 작업 재개, 취소·외부 side effect·pending apply의 처리 결과 확인 또는 근거를 갖춘 미완료 상태 |

배포가 필요하지 않은 로컬 도구도 배포 범주를 빠뜨리지 않고 소유 계약에 따른 N/A 결정을
검토받는다. main merge만으로 설치·실행·운영 반영을 완료로 인정하지 않는다. 최종 서비스를
작업 임시 서버로 분류해 종료하지 않는다. 보존 예외는 자동 기본값이 아니며 소유자·이유·
범위·제거 조건·현재 근거를 포함하고 최종 보고에 나타난다.

[다음 변경의 검증과 배포](repository-rules.md#다음-변경의-검증과-배포)에서 운영 반영이 범위에
있으면 `deployment`에 승인된 리비전과 실제 제공 경로의 대조를 고정한다. 운영 JSON 진입점은
`http_json`으로 리비전과 상태를 함께 확인하고, 제공자 조회가 필요한 경우 해당 소유 도구의
현재 운영 연결과 리비전 관측을 `evidence`로 확인한다. 후속 배포·검증 경로를 만들거나 바꾸는
작업은 그 경로의 현재 진입점·승인·트리거 및 성공·실패 검증을 별도 의무로 고정한다.

## 진행 중 자원을 놓치지 않기

고정 scope는 현재 pointer 경로를 묶고, 앞으로 생길 모든 ID를 미리 나열하지 않는다.
새 **임시 자원**을 만들기 전에 `reserve`하고, 생성한 뒤 `attach`로 실제 도구가 반환한 경로,
PID와 시작 identity, host handle의 근거를 연결한다. 각 변경 명령은 직전 pointer SHA를
`--expected-sha256`로 받고 잠금 아래 CAS한다. 중복 ID, stale SHA, 예약 없는 attach는 거부된다.

`reserve`/`attach`는 실행·삭제를 하지 않는다. 미해결 예약은 완료를 막는다. 프로세스의
argv가 바뀌어도 같은 시작 시각이면 살아 있는 프로세스로 판단한다. PID 번호만 보고
다른 프로세스를 종료하지 않는다. pointer는 기존 작업 기록에 대한 참조와 현재 handles만
담는다. 선택한 과거 통제 원문 외의 소스·미디어·무관한 로그·자격증명은 복제하지 않는다.
private `.completion/`은 Git에서 제외하며 기존 private 권한을 유지한다.

도구가 **실제 dispatch 전에 요청을 거부하여 생성되지 않았음이 확인된 경우**에는
`resolve-reservation` 전용 전이를 사용한다. 원래 `reserved` 항목과 basis는 바꾸거나
삭제하지 않고 `reservation_resolutions`에 근거·독립 리뷰를 추가한다. 응답 없는 요청,
timeout, dispatch 뒤의 취소·불명확한 종료는 이 경로로 해소하지 않는다.

근거 JSON은 정확히 `task_id`, `session_id`(원래 scope의 세션), `request_digest`,
`scope_sha256`, `resource`(원래 예약 객체 전체), `previous_state_sha256`,
`disposition: not_created`, `dispatch_status: rejected_before_dispatch`, `created: false`,
`source_tool`, `source_call_id`, `source: {path, sha256}`, `reason`을 가진다.
`source`에는 해당 호출의 실제 거부 결과 원문만 연결한다. 다른 채팅 원문·자격증명·무관한
로그를 복제하지 않는다. 독립 리뷰는 실제 호출과 거부 결과가 정확한 예약에 해당하고,
실행 전 거부였음을 확인한 뒤 정확히 `scope_sha256`, `evidence_sha256`,
`resource_sha256`(원래 예약 객체의 canonical JSON digest), `previous_state_sha256`,
`status: No Findings`를 결속한다. 도구는 이 고정 구조·digest·리뷰를 검사하며,
실제 생성 여부를 임의로 추론하거나 리뷰의 사실 확인을 대신하지 않는다.

```sh
python3 scripts/completion_hook.py resolve-reservation --session SESSION_ID --expected-sha256 POINTER_SHA --id RESERVED_ID --evidence /absolute/denial.json --evidence-sha256 DENIAL_SHA --review /absolute/denial-review.json --review-sha256 REVIEW_SHA
```

전이는 최신 pointer의 CAS를 요구하고 원래 목표·범위·자원·통제 기록을 유지한다.
근거·리뷰·거부 원문은 기존 통제 원문 보존 경로로 함께 저장한다. 해소한 예약은 다시
`attach`할 수 없으며 일반 게시로 해소 이력을 추가·변경·삭제할 수 없다. 후속 범위 확장도
원래 해소 이력을 유지한다. 최종 리뷰는 `reservation_resolutions_sha256`도 결속하며,
이 필드가 없는 이전 리뷰로 완료할 수 없다. 해소되지 않은 나머지 예약은 계속 완료를 막는다.

기록 폴더는 `complete`의 검토된 삭제 절차가 소유한다. `absent`·`worktree_absent`에
그 폴더·하위 경로나 이를 포함하는 상위 폴더를 등록하지 않는다. `prepare`는 고정 검사를,
`bind`는 기존 누적 자원까지 새 scope와 대조하고, `attach`는 새 자원 등록을 검사한다.
기록 폴더 없는 기존 범위의 요청·scope·리뷰·
pointer도 보호한다. 나중에 result·최종 리뷰·상태 근거를 연결할 때도 저장 전 다시 대조한다.
등록 거절은 현재 pointer를 바꾸지 않는다. 임의의 외부 삭제를 막거나
이미 없어진 원본을 복원하는 기능은 아니다.

최종 관찰은 새 등록과 구분한다. 이미 누적된 원문 `absent`가 기록 폴더 자신을 제외한
하위 경로이고 실제로 없으면, 그 자원을 삭제 대상으로 바꾸지 않고 부재만 확인할 수 있다.
폴더 자체·상위 경로, `worktree_absent`, 통제 입력·누적 근거·저장된 원문과의 겹침은
계속 거부한다. 경로·조상의 symlink, 고정한 폴더 식별자 변경과 기존 기록 목록에 흡수된 대상도
거부한다. 최종 입력 저장 전후, 관측 종료 뒤와 기록 삭제 직전에 다시 확인하며,
중간에 경로가 생기면 그 경로와 기존 기록을 보존한 채 종료를 거부한다.
이 관찰 경로는 고정 scope의 검사나 새 자원 등록에 적용하지 않는다.
최종 입력은 이미 결속된 동일 scope에만 게시하며, 새 scope 연결은 먼저 엄격한 등록 검사를 받는다.
공유 게시 경계는 디스크의 직전 CAS 상태를 기준으로 새 시작, 예약 추가·연결,
검토된 최종 입력 쌍의 갱신만 받는다. 기존 통제 원문과 capture 전 기록 목록은 그대로
보존하며, 목표·세션·소유권·상태·복구 이력의 변경과 cleanup은 각 전용 owner 명령을 따른다.
진행 중 통제 입력 저장은 기존 자원의 삭제나 재등록이 아니다. 이미 누적된 원문을
보존하면서 무관한 자원을 예약·연결할 수 있으며, 새 자원과 새 scope는 기존의 엄격한
등록 검사를 통과해야 한다. 저장할 새 근거와 기존 통제 입력의 겹침도 계속 거부한다.

pointer는 임시 파일, exact branch ref, 로컬 `refs/stash`, worktree 경로, PID 시작 identity의 부재만 지원한다.
stash는 현재 Git ref를 확인하므로 packed ref와 reflog 없는 ref도 남아 있으면 거부한다.
그 밖의 ref는 범위 준비와 자원 연결 단계에서 거부하며 원격 stash 검사는 지원하지 않는다.
최종 산출물과 유지할 제품 runtime은 pointer에 예약하지 않고, 생성 전 고정 scope의 보존·
설치·health 검사 및 제한된 artifact root로 연결한다. 소유권 이전으로 임시 자원을 유지하려면
기존 예약을 지워 통과시키지 않고 중단 후 정확한 소유자·후속 범위의 재검토를 받는다.
브라우저 탭·managed attachment·authoritative child·native pending apply를 범용 콜백에서
자동 포착했다고 주장하지 않는다. 해당 소유 도구의 실제 조회·검증을 scope의 근거 검사와
독립 검토에 연결해야 한다. pointer에 지원하지 않는 handle을 붙이거나 관측이 불가능하면
미완료다. 읽기 전용 Git 및 제한된 artifact inventory는 새 잔여물뿐 아니라 기존 다른 작업의
삭제·내용 손실도 검출한다. 승인된 변화에는 정확한 resource key의 근거 있는 예외가 필요하다.

## 검증과 종료

### 진행 중 확인된 후속 범위 연결

이미 고정된 작업에서 사용자가 추가 수정을 승인하면 `extend`로 새 범위를 연결한다.
원래 task/session/request/digest, 실행 환경과 기록 폴더를 유지하며, 기존 검사·owner·저장소·
산출물 루트와 시작 inventory는 그대로 보존한다. 새 항목만 뒤에 추가하고 category의 검사
목록을 재계산한다. 원래 검사를 삭제·수정하거나 시작 상태를 최신 상태로 덮어쓰지 않는다.

기존 `waiting` pointer의 최신 SHA, 새 범위와 일반 범위 리뷰, 추가 지시 원문,
독립 delta 리뷰를 함께 전달한다. delta 리뷰는 `previous_scope_sha256`, `scope_sha256`,
`authorization_sha256`, `previous_state_sha256`, `status: No Findings`를 정확히 묶는다.
파일시스템이나 관측기 복구가 결속돼 있으면 기존 복구 경계를 먼저 처리한다.
기록 manifest가 고정됐거나 cleanup이 시작됐으면 해당 종료 경계를 먼저 마치며,
`extend`로 기록 검토를 초기화하지 않는다. 검토가 결속된 `owner_recovery`와 아래의
`source_preservation`은 기존 근거를 유지한 채 승계할 수 있다.

```sh
python3 scripts/completion_hook.py extend --session SESSION --expected-sha256 POINTER_SHA \
  --scope NEW_SCOPE --scope-sha256 NEW_SCOPE_SHA \
  --review SCOPE_REVIEW --review-sha256 SCOPE_REVIEW_SHA \
  --authorization USER_REQUEST --authorization-sha256 USER_REQUEST_SHA \
  --delta-review DELTA_REVIEW --delta-review-sha256 DELTA_REVIEW_SHA
```

이 전이는 원래 scope/review와 추가 지시·delta 리뷰를 `scope_history`에 누적한다.
기존 최종 결과·리뷰도 원문으로 보존하지만 새 범위의 완료 판정에는 재사용하지 않는다.
현재 자원과 미해결 예약·상태는 그대로 남고, 재개는 별도 `outcome working`으로 수행한다.
최종 리뷰는 새 scope/result와 함께 전체 `scope_history_sha256`도 묶는다.
`bind` 교체나 일반 publication으로 이 연결을 대신하지 않는다.

`source_preservation`이 결속돼 있으면 일반 범위 리뷰와 delta 리뷰에 모두 원래 evidence의
`source_preservation_sha256`를 넣는다. 기존 evidence/review 참조는 각 확장에 그대로
남고, 검사기는 이력을 따라 첫 승계 직전의 범위에서 검사·owner·시작 관측과 증빙을 대조한다.
증빙, 원래 사본, 승인과 소유 근거의 정확한 bytes를 확인하며 확장 도중 파일이 생기거나
사라져도 거부한다. 최신 범위의 최종 리뷰는
`scope_history_sha256`와 원래 `source_preservation_sha256`를 함께 묶는다.

작업 소유 도구로 승인된 적용·배포·정리를 수행한다. 원격 branch 삭제는 현재 OID lease,
worktree 정리는 점유·보존 확인과 해당 앱의 archive 경계를 따른다. 다른 작업의 브랜치,
dirty bytes, 산출물을 이 정리의 이름으로 삭제하거나 publish하지 않는다.

Codex가 managed worktree를 채팅의 기본 checkout으로 사용하면 `archive_worktree`는
`The task's primary checkout cannot be removed.`로 거절할 수 있다. 이 경우 정상 handoff로
로컬 checkout에서 이어간 뒤, 반환된 대상 채팅·작업 경로와 변경 보존을 확인하고 그 채팅의
`list_artifacts`에서 남은 attachment를 조회해 archive한다. 기본 checkout 보호를 해제하거나
Git·파일 삭제로 우회하지 않는다. Handoff가 새 대상 채팅을 반환할 수 있으므로 원래 채팅의
경로나 ID가 바뀌었다고 가정하지 않는다.
목적지의 기존 변경이 이전을 막으면 정확한 대상 파일과 index·작업 bytes를 먼저 고정한다.
한시적 보관이 필요하면 그 경로만 보관하고, 같은 HEAD에서 index까지 복원·대조한 뒤
이번 보관본만 정확한 OID로 정리한다. 임시 보관본도 reserve/attach로 연결한다.
현재 채팅은 자신을 handoff할 수 없으며, 다른 채팅으로 지시를 보내려면 해당 도구의
명시적 사용자 승인을 따른다. 이 조건이 남았으면 필요한 이전·archive 단계를 구체적으로
보고하고, 워크트리 부재나 정리 완료로 대신하지 않는다.

최종 result는 고정 scope SHA, 모든 obligation ID의 실제 기대값, 정확한 예외만 담는다.

여러 자원이 같은 보존 판단을 공유하면 optional `exception_groups`에
`{items: [정확한 resource key, ...], classification: 기존 예외 판단}`을 기록한다.
`exceptions`는 기존 개별 예외를 담는다. 각 그룹의 classification은 기존과 같은
owner·reason·scope·removal_condition·basis를 모두 가져야 하며, items는 비어 있지 않은
명시 목록이다. 그룹 안·그룹 사이·개별 예외와의 중복을 거부하고 wildcard나 prefix를
해석하지 않는다. 실제 변경 자원 중 어느 쪽에도 없는 key는 계속 실패한다.
사용되지 않는 명시 key의 처리는 기존 개별 예외와 같다. exact result SHA의 최종 리뷰를 유지하며 보고서도 그룹을 펼치지 않는다. 검사 마지막에 각 판단의
근거 파일을 다시 대조해 검사 중 변조를 거부한다.
소유 도구의 적용·정리 뒤 `draft`로 이 결과의 후보를 수집할 수 있다.
아래 `complete`는 직접 채팅의 종료 명령이다. 큐에서는 `finish --status completed`가
연결된 pointer를 검사하므로 그 전에는 해제하지 않는다.

```sh
python3 scripts/check_completion.py draft --scope /absolute/scope.json --sha256 SCOPE_SHA --output /absolute/result.json
python3 scripts/completion_hook.py complete --session SESSION_ID --expected-sha256 POINTER_SHA --task-id TASK_ID --request-digest REQUEST_DIGEST --result /absolute/result.json --review /absolute/final-review.json --review-sha256 REVIEW_SHA
```

`complete`, `unbind`, `release`에는 현재 마무리할 요청의 `task_id`와 범위 고정 때 묶은
`request_digest`를 명시한다. 세션의 과거 연결만으로 현재 목표를 추정하지 않는다.
전달한 값이 고정 범위와 다르면 pointer 변경 전에 거절하며 원래 연결은 보존한다.
이는 식별값의 일치 검사다. 현재 대화의 의도, 산출물의 의미나 승인 근거의 관련성을
자동 판정하지 않는다.

두 명령 사이에 독립 최종 리뷰를 수행한다. 후보는 파일 bytes와 현재 local/remote main을
수집하며 source 파일 SHA는 local main의 committed bytes를 사용한다. HTTP 검사에는
`--expectations`로 소유자가 선택한 정확한 check ID별 revision·health를 전달해야 한다.
실행 중 endpoint에서 목표 revision이나 정상 상태를 자동 선택하지 않는다. 후보의 예외는
비어 있고, 선언된 owner 변경의 현재 SHA만 `owner_updates`에 담는다. 범위·N/A·승인·리뷰
통과를 만들거나 이미 있는 결과 파일을 덮어쓰지 않는다. 후보 생성은 완료 검사가 아니다.

시작 repository inventory는 기존 `for-each-ref` 조회에서 symbolic target도 관측한다.
declared canonical remote의 `HEAD`가 시작과 현재 모두 정확히 그 remote의 main을 가리키고,
각 시점의 OID도 해당 main과 같을 때만 canonical main 이동에 함께 결합한다. 시작의 symbolic
관측이 없는 고정 scope에는 이를 소급 추정하지 않으며 명시적 자원 분류를 유지한다. 새 참조,
직접 ref에서 symbolic으로의 전환, 다른 target과 같은 OID의 재지정도 계속 검토한다.
blocked/cancelled 종료에는 이 main 이동 예외를 적용하지 않는다.

공유 checkout을 다른 작업이 사용 중이면 그 branch를 임의로 main으로 바꾸지 않는다.
해당 `git_source` 기대값에만 `retained_branch: {name, owner, basis}`를 명시해 독립 최종
리뷰를 받을 수 있다. `basis`는 정확한 경로/SHA의 소유·현재 점유 근거다. `draft`는 이 값을
자동 추정하지 않는다. 현재 branch가 선언한 비-main 이름이고 HEAD가 검토한 local main과
같아야 하며, local/remote main·전체 소스·보존 index 검사는 그대로다. 근거와 checkout은
소스 관측 전후에 다시 확인한다. 별도 등록된 소유 branch의 부재 검사는 여전히 통과해야 한다.
이 예외는 다른 HEAD·소스 변경이나 미완료 품질 검증을 허용하지 않는다.

독립 최종 리뷰는 scope SHA와 **result 파일 SHA**까지 묶어 기대값·예외·owner 변경을
검토한다. 수정 뒤에는 영향받은 부분과 연결 계약을 재검증·재리뷰하며, 정확한 최신 result
SHA의 리뷰 참조를 전달한다. 그대로인 범위의 검증을 반복할 필요는 없다.
`complete`는 잠금과 pointer CAS 아래 검토된 참조를 먼저 보존하고 기존 검사기를 한 번
호출한다. 성공하면 검토된 `record_root`의 정확한 파일 목록을 기존 pointer에 연결하고,
변경되지 않은 파일과 빈 하위 폴더·기록 폴더까지 삭제한 뒤 pointer를 제거한다.
`binding_released: true`, `records_removed`와 관측 결과는 표준 출력으로 반환한다.
이 출력을 다시 작업 폴더의 receipt로 저장하지 않는다. 필요한 검증·정리 요약은 기존
커밋·작업 기록이나 최종 보고에 남기며 종료된 scope·result·리뷰 파일은 보존하지 않는다.
검사 실패·관측 중 변경·미해결 예약이면 삭제를 시작하지 않고 원래 입력을 유지한다.
삭제 중 실패하면 pointer의 같은 task/request와 현재 SHA로 `complete` 또는 `unbind`를
재시도한다. 이미 통과한 검사를 새 완료 검사로 주장하지 않으며, 남은 정확한 파일만 정리한다.
추가·변경된 파일, 링크, 폴더 교체는 거부한다. 기록 폴더의 부재를 확인하기 전에는 연결을
해제하거나 완료로 보고하지 않는다. `Stop`은 이 상태를 안내하며 파일을 삭제하지 않는다.
`record_root`를 지정하지 않은 기존 범위는 자동 삭제하지 않는다. 원래 참조·완료·중단 상태와
현재 승인 범위를 검토한 뒤 사용이 끝난 작업 기록을 별도로 정리한다.
보고에는 여덟 범주의 고정 검사·N/A, 기대값, 관측·실패·예외와 정확한 result·리뷰 참조가
함께 나온다. file hash와 N/A 사유의 의미는 계속 소유자와 독립 검토자가 판단한다.

기존 `finalize`, `inspect`, `unbind`는 중간 확인·작업 재개에 계속 사용할 수 있다.
아래 `unbind`는 `finalize`·`inspect`를 거친 연결을 해제하는 대체 경로다.
`unbind`도 같은 기록 삭제 절차를 수행한다. `complete`가 성공했다면 이미 연결이 해제된 상태다.

```sh
python3 scripts/completion_hook.py unbind --session SESSION_ID --expected-sha256 POINTER_SHA --task-id TASK_ID --request-digest REQUEST_DIGEST
```

큐에서는 원래 request의 `completion`에
scope·범위 리뷰·검사기 SHA를 고정해 제출하고, 실제 `finish`에 `--completion-result`를
전달한다. `finalize`로 최종 참조를 연결한 뒤 `finish`의 완료 전이가 성공하면 `complete`로
현재 자원을 다시 확인하고 세션을 해제한다. result/validation/review 파일 세 개만으로 이
검사를 우회할 수 없다. 큐와 Stop의 기존 검사 출력은 간결하게 유지하며 상세 보고는
`complete`에서 생성한다.

검사기는 네 개 이내 worker로 읽기 전용 관측을 수행하고 마지막에 입력·자원·source를
재대조한다. Git은 사용자 환경의 설정 명령을 상속하지 않으며 네트워크 Git transport를
실행하지 않는다. canonical 로컬 원격은 직접 ref를 읽고, GitHub HTTPS/SSH 원격 identity는
고정된 `gh api` GET으로 읽는다. 다른 transport는 미확인으로 거부한다. private GitHub는
기존 의도된 `gh` 계정의 읽기 권한이 필요하다. 작업 파일 content가 local/remote main에
보존되는지 확인하므로 squash merge도 지원한다. 원격 object는 소유 도구가 먼저 fetch한다.

설치 file hash는 실제 호출·실행 중인 프로그램을 증명하지 않는다. 실제 사용 검증을 별도
owner 근거로 포함한다. HTTP GET은 redirect, 누락 revision/health, 오래된 revision,
불일치를 거부한다. migration과 reviewer independence, N/A 타당성·승인의 의미는 hash로
증명하지 않는다. 검사 중 외부 변경은 다시 검사해야 하며 외부 상태와 큐 DB의 전역 원자성은
보장하지 않는다. 큐는 검사 중 DB lock을 놓고 이후 token·attempt·revision·cancel·route·
시간 및 resource state를 다시 확인한 뒤 완료를 CAS한다.

LLM 작업 관측을 설치한 호스트에서 이번 작업이 설치에 포함된 공통 완료 스크립트를 바꾸면,
정리 완료와 대기 상태의 재개 확인에서 실제 사용 checkout의 소스와 검토된 설치를 대조한다.
오래된 설치에는 [operations의 검토·갱신 절차](../../operations/docs/work-observation.md#설치와-확인)를
적용하고 같은 완료 검사를 다시 실행한다. 설치 대상과 무관한 작업과 취소·중단 해제는
이 검사 때문에 대기하지 않는다. 검사 자체는 설치, 워커 활성화 또는 실험 실행을 하지 않는다.

`file` 산출물과 산출물·임시 기록 inventory의 SHA는 파일을 나눠 읽어 계산하며 용량
상한을 두지 않는다. 제어 JSON의 입력 한도를 PDF 등 산출물의 제출 조건으로 적용하지
않는다. 일반 파일·symlink·hardlink·정확한 bytes/identity 검사는 유지한다. `installed_file`은
`target.path`와 비교 원본 `target.source`의 절대경로가 필수이며 `prepare`와 `bind`에서
누락·잘못된 경로를 거절한다. 이 정의 오류를 종료 시점의 원본 불일치로 미루지 않는다.
`git_source`의 필수 필드·main/remote 이름·파일 목록과 상대 경로도 `prepare` 및 새 범위의
`bind`·`extend`·초기 게시에서 검증한다. 이미 묶인 작업의 중단 해제는 기존 자원 보존·부재
검사를 유지하며, 미달성 source를 새 입력으로 수락하거나 목표 완료로 처리하지 않는다.

대기·취소·중단은 `outcome`에 현재 근거를 연결한다. 이 상태를 완료로 표현하지 않고 남은
작업과 해소 조건을 보고한다. 완료 검사가 통과하면 `unbind`가 다시 검사하고 세션 pointer를
제거한다. 취소·blocked 작업의 세션 재사용은 `release`를 사용한다. 원래 scope·result·상태
근거를 기존 소유 기록에 보존하고, 최종 리뷰에 `disposition: stopped`를 명시한다. release는
목표 달성을 주장하지 않고 모든 임시 자원의 부재와 기존 자원 보존·현재 예외를 다시 검사한다.
`record_root`가 있으면 상태 근거는 그 폴더 밖의 기존 소유 기록에 남겨야 한다. 최종 리뷰는
원래 목표·종료 판단의 보존과 임시 기록의 폐기 가능성을 확인한다. 검사 통과 뒤 complete와
같은 정확한 inventory·bytes·identity 검사로 임시 기록과 pointer를 제거한다. 부분 삭제는
같은 task/request와 종료 유형으로만 재시도하며 중단을 완료로 승격하지 않는다.
검증 불가·미해결 예약이면 해제하지 않는다. main 변화도 stop 예외의 검토 대상이다. waiting은
재개할 연결을 유지하고 release하지 않는다. scope 전 취소도 원래 요청·변경 없음·자원을
정확히 검토한 scope를 bind한 뒤 같은 경계로 해제한다. 최종 보고는 main·실제 사용본·배포 결정·잔여 자원·예외를 짧게 제시한다.

소유자가 기존 목표를 종료·대체한 경우에는 현재 결과의 수용과 원래 목표의 종료 판단을
구분해 소유 기록에 결속하고, cancelled와 release까지 마친다. 게시·배포만으로 검수나
실험의 통과를 추정하지 않으며, 더 이상 적용하지 않는 목표를 waiting으로 넘기지 않는다.

## 새 프로세스와 세션에서 이어가기

`check_completion.py check --state /absolute/session.json --result /original/result.json`과
`draft --state /absolute/session.json --output /absolute/result.json`은 state를 먼저 연다.
전역 파일 검색으로 작업을 추정하지 않는다. 기존 scope/ref 입력은 전송 형식으로 사용할 수 있다.
`finalize`·`complete --inputs -`는 stdin의 `{result: {...}, review: {...}}`를 받아 별도 파일 없이
게시한다. 리뷰는 canonical JSON의 result SHA와 실제 남은 기록 inventory를 결속한다.
stdin 리뷰는 실제 파일이 아니므로 전체 inventory를 결속하며 제외할 자기 파일이 없다.
원래 기록 폴더가 없고 과거 binding에서 검증 입력을 보관하지 못했다면, 별도로 보존한 정확한
원문을 `records` 배열의 `{path, sha256, data}`로 함께 전달할 수 있다. `data`는 Base64다.
기존 계획에 고정된 근거와 최종 리뷰가 결속한 증거의 원래 경로·SHA만 수락한다.
중단 작업은 `disposition: stopped` 리뷰로 `finalize`한 뒤 `release`하며, 미생성 증거의
기대값이 비어 있으면 고정 계획의 원래 근거만 복원한다.
이미 `finalize`한 상태의 `complete`는 result/review 파일 인자를 생략해 저장된 입력으로 재검사한다.
`attach --resource -`도 stdin의 `{kind, target}`를 받는다.

같은 UUID의 재시작은 같은 상태를 읽는다. 새 UUID의 독립 작업은 자기 pointer만 선택하며
과거 작업을 자동 인수하거나 차단하지 않는다. 같은 직접 작업을 새 UUID로 잇는 경우에는
새 호스트의 실제 UUID와 정확한 기존 task/request·pointer SHA·인수 근거를 지정한다.

```sh
python3 scripts/completion_hook.py adopt --session NEW_SESSION --from-session OLD_SESSION --expected-sha256 POINTER_SHA --task-id TASK_ID --request-digest REQUEST_SHA --basis /absolute/authorization.json --basis-sha256 BASIS_SHA
```

원래 scope/session/state_path 바이트는 불변이고, 현재 소유 session은 별도로 바뀐다.
예약·자원·상태·검토 입력을 그대로 승계한다. 기존 목표의 근거를 추정해 만들지 않는다.
다른 작업이 있는 대상 session은 거절한다. 같은 private 폴더의 잠금 안에서 인수 의도를
먼저 CAS하고 pointer를 원자적으로 이동한다. 이동 전 중단은 남아 있는 원래 pointer의
최신 SHA로 같은 인수를 재시도한다. 이동 뒤에는 새 session만 상태를 바꿀 수 있다.
등록된 queue 실행은 해당 실행 소유자의 claim·복구 경계를 따르며 직접 adopt로 우회하지 않는다.

GitHub 관측기 부재로 대기 중인 작업은 `CODEX_COMPLETION_GH`가 가리키는 관측기가 준비되면
Stop에서 같은 업무에 연결된 턴을 한 번 이어갈 수 있다. 턴 연결을 확인할 수 없으면 재개 방법을 안내한다.
현재 pointer SHA와 승인 근거를 사용해
`completion_hook.py recover-github-observer --session SESSION --expected-sha256 POINTER_SHA`
에 `--evidence/--evidence-sha256`와 `--review/--review-sha256`를 함께 전달한다.
근거에는 `scope_sha256`, `task_id`, `request_digest`, `previous_state_sha256`, 승인 파일 참조
`authorization`, 실행 파일의 path/SHA인 `observer`가 필요하다. 독립 리뷰는
`{scope_sha256, github_observer_recovery_sha256, status: "No Findings"}`를 결속한다.
이 전이는 이전 scope와 대기 근거를 보존하며 검토된 실행 파일 변경만 적용한다.
재개한 작업의 최종 리뷰에도 `github_observer_recovery_sha256`를 포함한다.

임시 기록 폴더가 없어도 저장된 과거 입력은 검증할 수 있다. 남은 폴더가 있으면 기존
경로·device/inode와 검토된 manifest를 대조한다. 최종 입력 게시 뒤 사라진 파일은 없어도 되지만,
새 파일·변조·교체된 폴더는 삭제하지 않는다. 저장된 기대값과 실제 남은 파일을 나눠 검사하고
완료·중단 시 기존 삭제 재개 절차로 관리 상태까지 제거한다. 이미 원문을 보관하지 못한 과거
binding에는 원래 파일이나 위에서 설명한 정확한 원문 사본이 필요하다.

## Codex 설치와 실제 연결 확인

`completion_hook.py configure --existing /absolute/hooks.json --output /absolute/candidate.json`은
기존 handler와 순서를 그대로 보존한 후보를 생성한다. 정확한 후보와 스크립트를 검토한 뒤
기존 파일 SHA를 재대조하여 원자적으로 설치한다. 호스트가 지원하는 `/hooks` 검토·신뢰
절차를 거쳐 실제 `hooks/list`에서 enabled/trusted·명령·currentHash를 확인한다.
파일 존재만으로 실행을 완료했다고 보고하지 않는다. 기존 observatory handler를 덮어쓰지 않는다.

GitHub 관측이 있는 scope를 고정하기 전에 호스트에서 `CODEX_COMPLETION_GH`를 실제 `gh`
실행 파일의 절대 경로로 지정할 수 있다. 미지정 시 제한된 관측 PATH에서 찾는다.
`configure`에도 같은 변수를 주면 검토할 hook 명령에 경로가 포함된다. scope는 정규화한 실행
경로와 파일 SHA를 고정하고, GitHub 확인이 필요한데 실행 파일을 찾지 못하면 고정을 중단한다.

추가 LLM·모델 API 호출, Jev 의존성, 상주 polling은 없다. 원격 상태 확인은 필요한
GitHub API 읽기와 HTTP GET을 수행한다. 검사 지연은 실제 대상·환경·원격 호출에
따라 측정해 작업의 기존 검증 기록에 남긴다. 서로 다른 조건의 시간으로 절감률을 만들지 않는다.
Jev가 필요한지는 실제 품질·재작업·비용 비교에서 이 작은 실행 경계로 해결되지 않는 요구가
확인될 때 재평가한다.

산출물·임시 기록 inventory와 지원하는 참조·의무·예외·자원·검증 사례 목록에 임의의
항목 수 상한을 두지 않는다. 전체 목록을 대조하고 중복·순환·불일치를 거절한다. 저장된
제어 JSON·원문·설치 파일에도 제출 용량 상한을 적용하지 않는다. 바이너리·산출물의
digest는 나눠 읽어 계산한다. 외부 HTTP 상태 응답의 읽기 한도와 도구 실행 timeout은
네트워크 관측의 실행 경계이며 이력서 파일·문구·대상 수의 제출 조건이 아니다.
