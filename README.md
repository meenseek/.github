# meenseek Organization

`meenseek` GitHub 조직의 공개 프로필과 저장소 운영 규칙을 관리합니다.

- [공개 프로필](./profile/README.md)
- [저장소 운영 규칙](./docs/repository-rules.md)

## 시스템 구성과 소유권

`profile/README.md`는 GitHub 조직의 공개 소개를, `docs/repository-rules.md`는 저장소의
소유권·생성·승격·문서 배치 기준을 소유합니다. `AGENTS.md`는 조직 저장소 작업과
로컬 검사 절차를 연결합니다.

[구조 검사기](scripts/check_repositories.py)는 GitHub의 실제 저장소 목록과 선언된
참조의 접근을 대조합니다. 각 저장소의 실제 설치·서비스·native 정책 적용은 해당
소유자와 실행 환경에서 확인하며, 구조 확인을 운영 준비나 사업 성과로 해석하지 않습니다.
operations 등록이나 개인 ontology 사용은 모든 저장소의 필수 조건이 아닙니다.

저장소 생성과 변경은 [로컬 검증](docs/repository-rules.md#로컬-검증)을 따릅니다.
검사기는 검토한 로컬 결과와 원격 기본 브랜치 커밋을 대조하고, 원격 보조 검증의
워크플로·실행 결과·과금 차단도 조회합니다.

검사 명령·입력·결과 해석은 [AGENTS.md의 연결과 검증](AGENTS.md#연결과-검증)을 따릅니다.

## 작업 완료 검사

[정리 검사와 Codex 연결](docs/task-completion.md)은 소유자가 고정한 요청 범위와 현재
Git·사용본·배포 근거·산출물·자원·중단 작업 상태를 읽기 전용으로 확인합니다. operations의
실제 완료 전이는 강제 검사하며 Codex 채팅 훅은 보조 연결입니다. 설치·검증·한계는 해당
문서가 소유합니다. private 정책·승인·도메인 배포 절차를 대신하지 않습니다.

직접 작업의 기록 경로 설정과 사라진 작업 기록의 검증 입력은
`completion_hook.py arm --help`와 `completion_hook.py complete --help`에서 확인할 수 있습니다.

장치 번호만 달라진 경우의 식별자 재확인과 제약은 같은 문서의
[상태와 조치의 표현](docs/task-completion.md#상태와-조치의-표현)을 따릅니다.

변경된 소유 계약의 재확인과 추가 의무를 함께 연결할 때는
[후속 범위의 복구 증거 결속](docs/task-completion-owner-extension.md)을 따른다.
기존 작업·요청·검사와 복구 증거의 원래 scope는 유지한다.

과거 프로세스 기록의 시작 식별자가 누락된 경우에는
[누락된 프로세스 식별자 정정](docs/process-record-repair.md)의 좁은 owner 전이를 사용한다.

### Git 또는 기본 신뢰 인증서가 갱신된 작업 재개

GitHub 관측이 필요한 대기·차단 작업에서 Git 또는 기본 신뢰 인증서의 파일 내용이
같은 경로에서 바뀌었다면, 정확한 변경에 대한 승인과 독립 검토를 받아 한 번 결속할 수 있다.
이전에 [GitHub 관측기를 복구한 작업](docs/task-completion.md#새-프로세스와-세션에서-이어가기)도
그 검토 근거와 작업 범위를 유지한다. 기존 관측기가 요구한 `CODEX_COMPLETION_GH` 설정을 사용한다.

```sh
python3 scripts/completion_hook.py recover-observer-runtime --session SESSION --expected-sha256 POINTER_SHA \
  --evidence /absolute/runtime-evidence.json --evidence-sha256 EVIDENCE_SHA \
  --review /absolute/runtime-review.json --review-sha256 REVIEW_SHA
```

- 근거 파일은 `scope_sha256`, `task_id`, `request_digest`, `previous_state_sha256`,
  승인 원문 참조 `authorization: {path, sha256}`, 변경 목록 `changes`를 담는다.
  `changes`에는 실제로 바뀐 `git`, `https_ca` 항목만 넣고 각 항목에
  `{path, previous_sha256, sha256}`를 지정한다. 이전 경로와 SHA는 원래 범위에 고정된 값이다.
- 독립 검토 파일은 정확히 `{scope_sha256, observer_runtime_recovery_sha256, status: "No Findings"}`다.
  `observer_runtime_recovery_sha256`는 근거 파일의 SHA와 같으며, 이후 최종 리뷰에도 포함한다.
- 모든 관측 조건이 검토된 환경과 일치해야 결속된다. 미검토 경로·설정·파일 변경, 이미 검토한 최종
  입력이 있거나 정리 중인 작업은 거부한다. 결속 뒤에도 기존 상태와 남은 의무를 이어서 처리한다.
