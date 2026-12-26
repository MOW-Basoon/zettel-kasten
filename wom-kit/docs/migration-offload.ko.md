# 이관 원본을 R2에서 확인하고 PC 사본만 정리하기

예전 이관 폴더와 R2에 원본이 각각 있고 WOM에 오브제 ID가 등록돼 있을 때 사용하는 Windows 절차다. 먼저 한 파일로 시험한다. 같은 zet의 원본을 열고 한 개만 복원하는 것까지 확인한 뒤 전체 장부로 진행할 수 있다.

### 1. 예전 기록과 현재 저장소를 연결한다

장부에서 SHA-256 한 개와 예전 저장소 참조를 고른다. 현재 사용할 저장소 참조는 아카이브의 `provider-bindings.yml`에서 활성화된 R2 설정의 `auth.account_ref`를 확인한다. 현재 설정과 등록 영수증이 유효해야 한다. 다음 PowerShell 예시의 값은 개발용 예시다. `$source`에는 정리할 이관 폴더 하나를 지정한다. 아카이브 안에 별도로 둔 이관 폴더도 선택할 수 있다. WOM 관리 폴더와 Git이 추적하는 파일은 보호된다.

```powershell
$archive = 'D:\sample\archive'
$source = 'D:\sample\imported-originals'
$wom = 'archive'
$launcher = Join-Path (Split-Path $archive -Parent) '.zettel-kasten\bin\archive.cmd'
if (Test-Path -LiteralPath $launcher -PathType Leaf) { $wom = $launcher }
$old = 'storage:account:historical'
$current = 'storage:account:registered'
$oid = 'sha256:' + ('a' * 64)
$scope = @('--only', $oid, '--store-ref', $old, '--registered-store-ref', $current,
  '--migration-root', $source, '--migration-ledger', 'D:\sample\ledger.jsonl',
  '--migration-key-map', 'D:\sample\keys.jsonl')
& $wom object-storage-offload $archive @scope --dry-run --format text
```

장부의 각 줄에는 `sha256`과 `bytes`가 필요하다. 열 이름이 다르면 `--migration-sha256-field`, `--migration-size-field`를 지정한다. 여러 장부는 `--migration-ledger`를 반복한다. 키 매핑의 각 줄에는 같은 `sha256`과 버킷 안의 정확한 `remote_key`를 넣는다. 전체 장부를 선택하려면 `--only $oid`를 `--all-sessions`로 바꾼다. 미리보기는 이관 폴더에서 찾은 실제 사본과 WOM 관리 폴더에서 발견한 별도 사본을 각각 집계한다.

#### 상위 폴더에 불완전한 Git 표식이 있을 때

v0.4.70부터 이관 폴더와 아카이브가 같은 프로젝트 아래에 있고 상위 `.git`에 `HEAD`가 없어도, 1단계에서 파일을 장부와 대조하고 2단계에서 R2 내용을 확인할 수 있다. `migration_git_inventory_unavailable`은 WOM이 그 PC 사본의 Git 추적 여부를 확인할 수 없다는 뜻이다. 표식과 원본을 현재 위치에 두고 아래 원격 확인 단계로 진행한다. 정상 저장소나 연결된 Git 작업트리에서 추적하는 파일도 PC에 보존한다.

### 2. 원격 내용을 확인한다

아래 연결값을 등록된 버킷의 값으로 바꾼다. 자격증명 참조는 WOM에 이미 등록한 키 이름이나 현재 프로세스가 사용할 수 있는 환경 변수 이름이다. 명령줄에는 키 값을 넣지 않는다.

```powershell
$connection = @('--endpoint-host', 'example.r2.cloudflarestorage.com', '--bucket', 'sample-private',
  '--access-key-id-ref', 'env:WOM_DEV_ACCESS', '--secret-access-key-ref', 'env:WOM_DEV_SECRET')
# 장부 대조표는 보관소와 이관 폴더 밖에 있는 비공개 새 파일을 사용한다.
$index = Join-Path $env:LOCALAPPDATA ("wom-review-" + [guid]::NewGuid() + ".json")
$review = & $wom object-storage-offload $archive @scope @connection --verify-migration --dry-run --private-plan-output $index --format json | ConvertFrom-Json
$review.remote_read_budget
$review.paired_review
$review.pair_git_review
$review.next_safe_actions
```

승인 전 `proof_storage`와 `proof_storage_reason`을 확인한다. 원격 버전이 그대로일 때의 예상 본문 읽기량은 `expected_full_read_bytes_if_candidates_unchanged`다. 버전을 확인할 수 없으면 재시도를 제외하고 최대 `maximum_full_read_bytes`까지 읽을 수 있다. `object-storage-restore --verify-only`로 저장한 전체 검증 증거도 대상과 현재 버전이 일치해야 재사용한다. `selection_blocker`나 Git 확인 누락이 보이면 원격 확인만 필요한지 먼저 판단한다.

```powershell
$verified = & $wom object-storage-offload $archive @scope @connection --verify-migration --approve --reviewed-by person:operator --expected-manifest-sha256 $review.plan_sha256 --progress --format json | ConvertFrom-Json
$verified.migration_folder
$verified.managed_folder
```

이 단계는 R2에서 바이트를 순서대로 읽어 전체 크기와 SHA-256을 확인한다. 중단되면 같은 입력으로 검증을 다시 시작한다. 이전에 검증한 내용과 R2의 현재 버전 표시가 일치하면 그 결과를 재사용할 수 있다. 전체 장부에서 고른 사본 목록과 사본별 정리 기록은 Windows 사용자 전용 저장소에 보관한다. WOM은 각 사본을 지우기 직전에 R2 상태를 다시 확인한다. 원격 누락·내용 불일치·키 충돌·로컬 경로 의존이 있는 항목은 보류 사유에 나온다. 누락된 키는 옛 장부와 현재 버킷에서 확인하고, 로컬 경로에만 연결된 자료는 zet의 오브제 연결을 먼저 확인한다.

검증 결과에서 R2 내용이 일치한 사본 수(`remote_verified_count`)와 정리 승인에 포함할 수 있는 사본 수(`verified_count`)를 각각 확인한다. 한 파일이 R2와 일치해도 로컬 보호 여부가 불분명하면 전자는 1, 후자는 0이다. 정식 반입 자료는 `paired_selection_sha256`을 확인한다. 단독 후보가 0개여도 두 사본 검토가 가능하다. `paired_only`가 참이면 이관본만 지울 수 없다.

`remote_io.retry_item_ranges`가 있으면 `retry_plan_sha256`이 같은 비공개 대조표에서 해당 번호(`item_number`, 양 끝 포함)의 ID를 찾는다. 크기가 같아도 ID로 구분한다. 각 실패 ID만 `--only`로 다시 검증하고 새 결과를 보관한다. 이후 전체를 다시 미리 보고 증거 재사용 가능 수를 확인한다. 증거 저장이 안 된 경우에는 단건 검토값으로 해당 건만 진행할 수 있다. 이전 전체 검토값은 자동으로 바뀌지 않는다.

#### 정식 반입 자료 등록이 중단됐을 때

1. 기존 프로젝트, 매핑 파일, 영수증, 승인 기록, 진행 기록을 보존한다. 기존 계획의 값과 같은 검토자 ID를 쓴다. 원래 키에 해시가 없으면 기존 매핑 파일도 지정한다. `--recovery-status`는 읽기 전용이다.
2. 영수증과 완료 기록의 차이(`receipt_pending_journal_count`), 장부 반영 수(`projected_count`), 미확인 수(`unconfirmed_count`)를 본다. 미확인 항목을 원격 누락으로 단정하지 않는다. 재개 불가, 승인 불일치, 위치 충돌이면 그 자리에서 중단한다. 개별 영수증을 고치거나 새 일괄 승인을 만들지 않는다.
3. `resume_supported`가 참일 때만 출력의 재개 명령에 원래 저장소와 연결 참조를 넣는다. 재개는 원본을 올리지 않는다. 저장소 위치와 크기를 재확인한 뒤 장부에 반영한다. 이후 동일한 ID 목록으로 `object-storage-restore --object-list <목록> --verify-only`를 미리 보고 승인한다. 전체 읽기 예상 상한, 이미 검증한 근거와 현재 버전의 일치 여부, 누락과 내용 불일치를 구분한다.

```powershell
$adoption = @('object-storage-adopt-existing', $archive, '--formal-adoption',
  '--expected-manifest-sha256', $originalPlan, '--reviewed-by', 'person:operator',
  '--key-map', 'D:\sample\keys.jsonl', '--format', 'json')
& $wom @adoption --dry-run --recovery-status
```

#### 대기본 정리 후 관리본과 이관본 함께 검토하기

위의 원격 내용 확인을 실행한 뒤 같은 연결과 현재 저장소를 사용한다. `--review-git-copy`는 단독 검토용이다. 정식 반입 자료에는 이 옵션을 빼고 `--only` 또는 `--all-sessions`로 검증한다. 기존 선택에 보호 자료가 없다면 새로 검증한다. 아래 보고서는 경로와 ID가 포함되므로 보관소와 이관 폴더 밖의 비공개 새 파일에만 저장한다. 대기본, 관리본, 이관본의 상태와 보류 이유, 복원에 필요한 관리본을 확인한다.

```powershell
if (-not $verified.paired_selection_sha256) { throw $verified.paired_selection_blocker }
$privateReport = Join-Path $env:LOCALAPPDATA ("wom-pairs-" + [guid]::NewGuid() + ".json")
$pair = @('object-storage-offload', $archive, '--store-ref', $current,
  '--apply-migration', $verified.paired_selection_sha256, '--include-managed', '--format', 'json')
$plan = & $wom @pair @connection --dry-run --private-plan-output $privateReport | ConvertFrom-Json
$plan
```

관리본 실물이 있어야 한다. 이미 비웠다면 같은 ID를 `object-storage-restore --only`로 복원한 뒤 다시 미리 본다. 복원은 관리본 경로만 되살린다. `planned_managed_bytes`와 `planned_migration_bytes`는 각각 확보할 본문 용량이다. `retained_copies`는 보류한 관리본·이관본·대기본의 수와 본문 용량이다. 이관본은 검증 시점 기준이고 추가 스트림은 용량에 포함되지 않는다. `fresh_full_read_bytes`만큼 승인 후 다시 읽는다.

비어 있는 상위 Git 표식은 설치 기록 또는 해당 경로를 포함하는 Git 작업트리와 추적 상태가 확인되어야 한다. 빈 표식이 아니거나 근거가 부족하면 해당 사본은 유지한다. `pair_git_review.gap_reasons`를 확인하고 프로젝트 설치와 작업트리를 점검한 뒤 새로 검증한다. Git 표식은 직접 수정하지 않는다. 검토표는 같은 Windows 사용자와 프로젝트에서만 다시 사용한다.

```powershell
# 두 사본을 함께 정리하기로 결정하고 승인 가능한 계획값이 있을 때만 실행한다.
if (-not $plan.plan_sha256) { throw "승인 가능한 계획이 없습니다." }
& $wom @pair @connection --approve --expected-manifest-sha256 $plan.plan_sha256 --reviewed-by person:operator --progress
```

- 정식 반입 기록과 출처 증거, 현재 등록된 키를 확인할 수 있는 자료만 대상이다. 대기본이 남았다면 먼저 `activity-cleanup --preserved-staged`로 따로 검토한다. 추가 스트림이 있는 파일은 원격 본문만으로 복원할 수 없다. 원본과 출처 표시를 그대로 보존한다.
- 경로를 직접 참조하는 경우 원본을 유지한 채 해당 zet의 첨부 ID와 실제 본문을 대조한다. 검토용 수정안에서 파일 링크를 같은 `objet:sha256:<64자리>` 연결로 바꾸고 출처와 첨부를 다시 확인한다. 초안은 정상 검토와 발행을 마칠 때까지 유지한다. 필수 출처나 마운트가 그 경로를 계속 요구하면 보류한다. 바뀐 자료는 다시 검증한다.
- 승인 시 파일마다 원격 전체를 다시 읽어 대조한다. 처리 도중 멈추면 남은 사본, 선택, 완료 기록을 보존한다. 사라진 경로만으로 완료 처리하지 않는다. 이관 폴더를 자동 복원하지 않으므로 외부 경로가 필요하면 진행하지 않는다.
- 관리본이 없는 상태에서도 기존 zet을 읽고 편집한다. 편집 뒤 생성된 색인이 낡았다면 `archive index <root>`로 갱신한다. 비공개로 열려면 `object-storage-open --object-id`를 쓴다. 브라우저가 내려받은 파일과 캐시는 사용자 브라우저 설정에 따르며 WOM에서 자동 삭제를 보장하지 않는다. `object-storage-restore --only`로 관리본을 먼저 복원한 뒤 대기본 복원을 검토한다. 관리본을 다시 비울 때는 `object-storage-offload --only`로 새로 검토하고 승인한다.

#### 전체 장부에서 안전한 사본만 함께 고르기

v0.4.74에서는 프로젝트 위쪽에 빈 `.git` 폴더가 있어도 아래 명령 한 번으로 현재 Git 작업트리와 폴더 연결을 조사한다. WOM은 이 근거를 장부의 여러 파일에 함께 적용한다. 같은 내용이 서로 다른 두 파일에 있으면 각각 물리적 사본 한 개로 센다. 과거 Git 설정을 보증하거나 PC 파일 경로를 하나씩 지정할 필요가 없다.

```powershell
$all = @('--all-sessions', '--store-ref', $old, '--registered-store-ref', $current,
  '--migration-root', $source, '--migration-ledger', 'D:\sample\ledger.jsonl',
  '--migration-key-map', 'D:\sample\keys.jsonl')
$plan = & $wom object-storage-offload $archive @all @connection --verify-migration --dry-run --format json | ConvertFrom-Json
$plan.git_batch_review | Select-Object candidate_count, eligible_count, held_count
$plan.migration_folder.held_reasons
if (-not $plan.plan_sha256) { throw '전체 검토 결과와 보류 사유를 확인하세요.' }
$verified = & $wom object-storage-offload $archive @all @connection --verify-migration --approve --reviewed-by person:operator --expected-manifest-sha256 $plan.plan_sha256 --format json | ConvertFrom-Json
$verified.migration_folder | Select-Object remote_verified_count, verified_count, verified_bytes, held_count
$verified.migration_folder.held_reasons
```

첫 미리보기는 PC의 파일과 Git 상태만 읽는다. `git_batch_review.eligible_count`는 Git 확인을 통과한 수이고, R2까지 대조한 뒤 `verified_count`와 `verified_bytes`가 정리 가능한 수와 용량이다. 원격 확인 대기와 로컬 보류에는 같은 파일이 겹칠 수 있다. `managed_folder`에 표시된 별도 관리 사본은 이 선택에서 확보할 용량에 포함되지 않는다. R2 내용 불일치나 누락, 출처 보호, 초안 의존, 추가 데이터 스트림 등의 보류 사유를 확인한다. `verified_count`가 양수이고 `selection_sha256`이 있으면 **3단계**에서 그 묶음을 별도로 승인한다. 특정 파일 한 개를 더 자세히 알아볼 때에는 아래 단건 검사를 쓸 수 있다.

#### 과거 Git 설정을 모를 때 보류된 한 파일 다시 확인하기

v0.4.72에서는 프로젝트 실행기로 파일 하나를 지정하면 WOM이 현재 확인할 수 있는 Git 근거를 조사한다. 예전에 별도 저장소를 만들었는지 기억하지 못해도 시작할 수 있다. 빈 `.git` 폴더를 그대로 둔다. 이전 버전에서 받은 단일 사본 선택값이 있다면 새 버전에서 다시 검사한다.

아래 `$project`는 아카이브와 이관 폴더를 담은 프로젝트다. `$copy`에는 앞 단계에서 R2와 대조한 **PC 파일 하나의 실제 전체 경로**를 지정한다. 같은 내용의 사본이 여러 개 있어도 여기서 지정한 위치만 재검토한다.

```powershell
$project = 'D:\sample'
$wom = Join-Path $project '.zettel-kasten\bin\archive.cmd'
& $wom --version
$copy = Join-Path $source '여행\원본영상.mp4'
$recheck = @('--review-git-copy', $copy)
# 알고 있는 추가 작업트리가 있으면 아래처럼 경로마다 한 번씩 추가한다.
# $recheck += @('--related-git-worktree', 'D:\history\working-copy')

$plan = & $wom object-storage-offload $archive @scope @connection @recheck --verify-migration --dry-run --format json | ConvertFrom-Json
$plan.git_scope_review | ConvertTo-Json -Depth 8
```

`repositories`에서 WOM이 찾은 저장소와 연결 작업트리를 확인한다. WOM은 프로젝트 안의 Git 표식, 상위 저장소, Git 유지보수나 Scalar에 등록된 현재 경로, 직접 추가한 경로를 조사하고 Git에 연결 작업트리 목록을 요청한다. Git의 **인덱스**는 다음 커밋에 넣을 파일 목록이고, **HEAD**는 마지막 커밋이다. 작업트리가 사본 경로를 포함하면 두 목록에서 그 경로와 그 상위 항목을 확인한다. `disjoint`는 해당 작업트리 밖에 있는 사본이라는 뜻이다. 다른 곳에 이름이 같은 파일이 있어도 물리적 경로가 다르다.

`gaps`에는 현재 조사를 끝내지 못한 경로와 이유가 나온다. 예를 들어 등록된 작업트리를 읽을 수 없다면 해당 경로가 연결돼 있는지 확인한 뒤 다시 검사한다. `limits`는 조사가 닿지 않는 범위를 알려 준다. 등록되지 않은 외부 저장소, 분리된 디스크, 과거의 임시 Git 설정이 여기에 해당한다. 실제 파일을 관리하는 외부 작업트리를 알고 있으면 `--related-git-worktree`로 추가한다. 읽기 전용 검사에는 삭제 승인이나 과거 범위에 대한 확인이 필요 없다.

v0.4.73에서는 업데이트가 기록한 프로젝트의 필수 버전 표시(`.zettel-kasten/installed-version.txt`)와 소스 태그·커밋, 설치 영수증, 프로젝트 실행기를 함께 확인한다. 정상 설치에는 소스 미러의 추가 버전 표시가 없을 수 있다. 미러나 프로젝트 최상위에 선택적 표시가 이미 있으면 버전이 일치해야 한다. `project_pin`이 `unverified`이면 `gaps`에 표시된 경로와 원인을 확인한다.

`aliases`에서는 파일이나 폴더 연결을 하나씩 확인할 수 있다. 외부 패키지 폴더나 임시 폴더로 가는 연결도 그대로 둔 채 실행한다. WOM은 로컬 대상의 물리적 위치와 파일 식별자, 그 아래의 연결, 관련 Git 저장소를 확인한다.

| 연결 검사 결과 | 다음 행동 |
|---|---|
| `status=checked`, `relation=disjoint` | 검사한 대상과 선택한 사본의 경로가 분리돼 있고 관련 Git 근거도 확인됐다. 같은 화면에서 나머지 보류 사유와 R2 대조 결과를 확인한다. |
| 같은 파일이나 그 파일을 포함하는 폴더를 가리킴 | 이 연결로 원본을 사용하는 경로가 있으므로 PC 사본을 보존한다. |
| 경로가 끊겼거나 대상에 접근할 수 없음, 관계 확인 범위 초과 | 해당 행의 `path`, `target`, `reason`, `next_check`로 어떤 연결에서 무엇을 확인할지 알 수 있다. 필요한 접근이 복구되면 같은 사본으로 다시 검사한다. |

계획이 나오면 아래 명령으로 R2 내용을 대조한다. 이 승인은 **원격 내용 확인**에만 쓰인다. `git_scope_review.decision`은 로컬 Git 판단이고, 최종 정리 가능 수와 확보할 용량은 `migration_folder`의 `verified_count`, `verified_bytes`다. 근거가 부족하거나 Git이 추적하는 파일은 PC에 남는다.

```powershell
if (-not $plan.plan_sha256) { throw '단건 검사 계획을 만들지 못했습니다. 검사 결과의 경로와 사유를 확인하세요.' }
$verified = & $wom object-storage-offload $archive @scope @connection @recheck --verify-migration --approve --reviewed-by person:operator --expected-manifest-sha256 $plan.plan_sha256 --format json | ConvertFrom-Json
$verified | Select-Object reviewed_copy, reviewed_object_id
$verified.migration_folder | Select-Object remote_verified_count, verified_count, verified_bytes, held_count
if ($verified.migration_folder.verified_count -ne 1 -or -not $verified.selection_sha256) {
  throw '이 파일은 정리 대상에 포함되지 않았습니다. PC 사본을 보존합니다.'
}
```

파일과 확보할 용량을 확인한 뒤 아래 3단계에서 **이 PC 사본의 정리**를 별도로 승인한다. WOM은 삭제 직전에 Git 상태와 파일을 다시 확인한다. 검토 중 작업트리나 보호 상태가 달라지면 새 검사를 시작한다.

### 3. 검증된 사본만 정리한다

#### v0.4.75에서 일부를 정리한 뒤 남은 사본만 확인하기

이전 실행이 끝났는지 먼저 확인한다. 실행 중 끊겼다면 아래의 `operation-control` 두 명령으로 상태와 복구 계획을 확인한다. 같은 Windows 사용자로 프로젝트를 v0.4.80 이상으로 업데이트하고 새 프로젝트 실행기를 연다. 업데이트 도중 `project_runtime_repository_identity_rate_limited`가 나오면 GitHub의 공개 저장소 확인 요청 한도가 풀릴 때까지 기다린다. 실행 중인 갱신이나 잠금이 있다면 해당 작업의 복구 안내를 먼저 따른다. 이후 같은 버전으로 갱신을 다시 미리 보고 새로 승인한다.

1~2단계에서 사용한 `$wom`, `$archive`, `$current`, `$connection`을 그대로 사용한다. 예전 전체 원격 검증의 `selection_sha256`과 직전 위치 등록의 `ready_selection_sha256`을 구분한다. 두 번째 값은 이전 준비 목록과의 비교용이다. 이 값이 없으면 `$compare = @()`로 두고 원래 선택으로 진행할 수 있다.

```powershell
& $wom --version
$parent = Read-Host '전체 원격 검증 결과의 selection_sha256'
$previous = Read-Host '직전 위치 등록 결과의 ready_selection_sha256 (없으면 Enter)'
$resume = @('--store-ref', $current, '--apply-migration', $parent)
$compare = @()
if ($previous) { $compare = @('--previous-ready-selection-sha256', $previous) }
$view = & $wom object-storage-offload $archive @resume @connection --prepare-migration-locations --dry-run @compare --format json | ConvertFrom-Json
if (-not $view.ok -or -not $view.plan_sha256) { throw '미리보기의 오류와 다음 조치를 확인하세요.' }
$view.resume_summary
$view.previous_cleanup
```

`completed_copy_count`는 정리 기록이 있고 현재 경로가 비어 있는 사본 수다. `recheck_copy_count`는 다시 확인할 사본 수, `locally_held_copy_count`는 교체됐거나 상태가 불분명해 다시 확인할 대상에서 제외한 수다. 파일 경로가 여러 개여도 같은 원격 원본은 `recheck_object_count`에서 한 번 센다. 미리보기는 R2를 읽지 않는다. `full_read_object_count`가 비어 있으면 아직 전체 읽기 필요 여부를 모른다. 실제 전체 읽기 횟수와 바이트는 실행 결과의 `remote_io`에서 확인한다.

이전 준비 목록도 지정했다면 `outside_previous_ready_count`와 `previous_ready_remaining_count`를 합쳐 아직 정리되지 않은 수와 대조한다. v0.4.75의 선택 기록만으로는 마지막 개별 실패 원인을 알아낼 수 없다. 이전 준비 목록에 있었다는 사실만으로 해당 사본의 삭제가 시도됐다고 단정할 수도 없다.

`previous_failure_report_sha256`이 있으면 원래 선택, 직전 준비 목록, 남은 사본의 참조가 모두 일치하는 비공개 정리 결과가 한 건 있는 것이다. 같은 보관소에서 다음과 같이 확인한다. 보고서가 없거나 어느 결과인지 판단하기 어려우면 과거 실패 원인을 추정하지 않는다.

```powershell
if ($view.resume_summary.previous_failure_report_sha256) {
    $report = @('--migration-location-report', $view.resume_summary.previous_failure_report_sha256)
    $history = & $wom object-storage-offload $archive @resume @connection @report --dry-run --format json | ConvertFrom-Json
    $history.failed_items | Select-Object -First 10 item_ref,reason_code,git_check_phase,git_change_kind,next_safe_action
}
```

Git 때문에 멈춘 항목은 `git_check_phase`에서 처음 기준 비교(`baseline_comparison`), 감시 시작(`watch_start`), 변경 감지(`change_detection`), 삭제 직전(`before_deletion`)을 구별한다. `git_change_kind`에서 Git 인덱스나 설정, 프로젝트 파일 등 변경 종류를 확인한다. 아래 개별 참조 조회에서만 실제 변경 경로가 표시될 수 있다. 결과를 공유하지 않는다. 다른 쓰기 작업이 끝날 때까지 보류된 사본을 보존한다.

`--progress`에는 진행 건수와 확인한 바이트가 함께 표시된다. 파일 크기가 크게 달라 건수와 바이트 기준의 예상 시간이 크게 벌어지면 `variable_item_sizes`가 표시된다. 위치 준비 후 새로 보류된 수는 `preparation_held_count`, 처음부터 보류된 수는 `original_held_count`로 정리 미리보기에서 확인한다.

이관을 마친 뒤에도 별도의 대기본 검사가 보류되면 [이전 이관 대조 절차](staged-cleanup.ko.md)를 따른다. 이전 이관 승인을 반복하지 않는다.

이전 준비 목록에서 남은 경로 한 곳을 찾으려면 `$view.resume_summary.previous_ready_remaining_refs`에서 참조 하나를 고른다. 다음 명령의 결과에는 그 사본의 로컬 경로가 표시된다. 완료 기록이 없고 삭제를 시작한 기록만 있는 빈 경로는 `migration_absent_after_unconfirmed_intent`로 보류된다. 이 경우 이전 작업의 복구 계획과 실제 경로를 먼저 확인한다.

```powershell
& $wom object-storage-offload $archive @resume @connection --prepare-migration-locations --dry-run @compare --migration-item-ref (Read-Host '이전 준비 목록의 남은 사본 참조') --format text
```

다시 확인할 수와 보류 사유를 검토한다. 다시 확인할 사본이 있으면 아래의 **첫 승인**부터 진행한다. 이때 비교용 옵션은 뺀다. 전체 장부의 `--verify-migration`은 반복하지 않는다. 위치 확인 결과에서 새로 받은 준비 목록만 별도 미리 보기와 정리 승인에 사용한다. 일시적인 읽기 실패는 최대 두 번 더 시도한다. 긴 대기 안내나 원격 원본 변경 등으로 확인을 끝내지 못한 사본은 보존한다.

아래 정리 승인까지 마친 뒤 `$done`에서 결과를 확인한다. `cleanup_summary`는 원래 선택 안에서 누적 완료와 남은 사본을 센다. `deleted_count`와 `local_bytes_freed`는 이번 실행분이다. 삭제 직전 실패는 `failed_items`에서 단계, 사유, 제공된 HTTP 상태, 다음 조치를 확인한다. 과거 정리 보고서를 조회하면 이번 실행분은 0이고 당시 수치는 `recorded_deleted_count`와 `recorded_local_bytes_freed`에 나온다.

```powershell
$done.cleanup_summary
$done.failed_items | Select-Object -First 10
if ($done.location_report_sha256) {
  $report = @('--migration-location-report', $done.location_report_sha256)
  & $wom object-storage-offload $archive @resume @connection @report --dry-run --format text
  # 특정 사본의 경로는 아래 명령으로만 확인한다.
  # & $wom object-storage-offload $archive @resume @connection @report --migration-item-ref (Read-Host 'item_ref') --dry-run --format text
}
```

#### v0.4.74에서 R2 위치 등록 도중 멈춘 선택 이어가기

v0.4.74에서 이미 받은 전체 장부의 `selection_sha256`을 보관한다. `exact_human_approval_state_unknown`과 `cause_stage=domain_writer`가 함께 나오면 결과 파일에서 `cause_code`도 확인한다. `object_storage_adoption_remote_unavailable`은 위치 등록에 필요한 원격 확인을 마치지 못했다는 뜻이다. 어느 파일이 없어졌는지, PC에서 몇 바이트를 비웠는지는 그 코드만으로 알 수 없다. 실행 중 출력된 `op:sha256:…` 참조로 작업이 종료됐는지 확인한다.

```powershell
$op = Read-Host '멈춘 작업의 operation_ref'
& $wom operation-control $archive --operation-ref $op --action status --dry-run --format json
& $wom operation-control $archive --operation-ref $op --action recovery-plan --dry-run --format json
```

기존 작업이 종료됐으면 같은 프로젝트를 공식 업데이트로 v0.4.80 이상으로 올리고 같은 Windows 사용자로 프로젝트 실행기를 새로 연다. v0.4.75부터 **기존 선택값**으로 시작할 수 있다. 이때 원래 전체 장부의 `--verify-migration`을 다시 실행할 필요가 없다.

```powershell
# 1~2단계와 같은 $wom, $archive, $current, $connection을 사용한다.
& $wom --version
$saved = Read-Host 'v0.4.74에서 저장한 원격 검증 결과 JSON의 경로'
$parent = (Get-Content -LiteralPath $saved -Raw | ConvertFrom-Json).selection_sha256
if (-not $parent) { throw '이전 검증 결과의 selection_sha256을 확인하세요.' }
$resume = @('--store-ref', $current, '--apply-migration', $parent)
$view = & $wom object-storage-offload $archive @resume @connection --prepare-migration-locations --dry-run --format json | ConvertFrom-Json
$view | Select-Object state, pending_location_count, previous_cleanup, resume_summary
if (-not $view.ok -or -not $view.plan_sha256) { throw '기존 선택의 위치 등록 미리보기를 확인하세요.' }
```

**첫 승인** 전에는 다시 확인할 사본 수와 로컬 보류를 검토한다.

```powershell
if ($view.resume_summary.recheck_copy_count -eq 0) { throw '다시 확인할 사본이 없습니다. 로컬 보류 내역을 확인하세요.' }
# 첫 승인은 현재 R2 위치를 확인하고 WOM에 등록한다. PC 삭제는 0건이다.
$prepared = & $wom object-storage-offload $archive @resume @connection --prepare-migration-locations --approve --reviewed-by person:operator --expected-manifest-sha256 $view.plan_sha256 --progress --format json | ConvertFrom-Json
$prepared | Select-Object state, ready_copy_count, ready_bytes, held_copy_count, local_bytes_freed, location_report_sha256
$prepared.remote_io
$prepared.held_reasons
```

`previous_cleanup`에는 이전 정리 기록과 현재 경로를 대조한 결과가 나온다. 준비 단계는 원래 선택에 들어 있던 물리 사본의 파일 신원·내용과 현재 Git·출처·초안 보호 상태를 다시 확인한다. 예전 선택에는 당시에 확인한 원격 버전을 인증할 정보가 없다. 따라서 처음 준비하는 오브제는 전체 내용을 다시 읽어야 할 수 있다. v0.4.75는 정확한 저장소·키에서 전체 SHA-256과 크기가 일치하면 그 결과를 강한 버전 표시와 함께 Windows 사용자 전용 영역에 보관한다. 다음 실행에서는 같은 원격 파일이 여전히 그 버전인지 조건부 요청으로 확인한다. 버전 표시가 바뀌거나 확인 근거가 부족하면 전체를 다시 읽거나 보류한다.

`remote_io.full_get_count`는 전체 읽기 요청 횟수, `full_get_bytes`는 확인 가능한 읽기 바이트, `unmeasured_read_count`는 전송량을 확정할 수 없었던 읽기 횟수다. `conditional_head_count`와 `proof_reuse_count`는 현재 버전 확인 요청과 그 결과로 기존 내용 검사를 재사용한 횟수다. `--progress`로 현재 단계·진행 수·속도·남은 수를 본다. 상세 사유는 보관된 보고서에서 다시 열 수 있다. 보고서의 `item_ref` 한 개를 지정한 경우에만 해당 사본의 로컬 경로가 표시된다.

```powershell
if ($prepared.location_report_sha256) {
  $report = @('--migration-location-report', $prepared.location_report_sha256)
  $details = & $wom object-storage-offload $archive @resume @connection @report --dry-run --format json | ConvertFrom-Json
  $details.failed_items | Select-Object -First 10
  # 특정 사본의 실제 경로가 필요할 때 다음 줄을 실행한다.
  # & $wom object-storage-offload $archive @resume @connection @report --migration-item-ref (Read-Host 'item_ref') --dry-run --format text
}
```

`ready_bytes`는 정리할 수 있는 용량이다. 실제 PC 정리는 아래 두 번째 승인에서 일어난다. `ready_selection_sha256`이 없으면 정리할 사본이 없다. 같은 내용이 서로 다른 두 경로에 있으면 사본은 두 개이며, R2 위치 등록 대상 오브제는 한 개다.

```powershell
if ($prepared.ready_selection_sha256) {
  $ready = @('--store-ref', $current, '--apply-migration', $prepared.ready_selection_sha256)
  $preview = & $wom object-storage-offload $archive @ready @connection --dry-run --format json | ConvertFrom-Json
  $preview | Select-Object planned_object_count, planned_local_bytes_freed, held_count
  if ($preview.ok -and $preview.planned_object_count -gt 0) {
    $done = & $wom object-storage-offload $archive @ready @connection --approve --reviewed-by person:operator --expected-manifest-sha256 $prepared.ready_selection_sha256 --progress --format json | ConvertFrom-Json
    $done | Select-Object state, cleanup_summary, deleted_count, local_bytes_freed, held_reasons, remote_io, location_report_sha256
  }
}
```

보류 항목은 PC에 남는다. 연결이 복구되면 위의 `$parent`와 `--prepare-migration-locations --dry-run`부터 이어간다. 이미 정리된 사본은 원래 선택의 파일별 영수증과 현재 경로를 대조해 집계한다. 실제 확보한 바이트는 해당 정리 실행의 `local_bytes_freed`에서 확인한다.

#### 같은 버전에서 방금 검증한 선택 정리하기

```powershell
$apply = @('--store-ref', $current, '--apply-migration', $verified.selection_sha256)
& $wom object-storage-offload $archive @apply @connection --dry-run --format text
& $wom object-storage-offload $archive @apply @connection --approve --reviewed-by person:operator --expected-manifest-sha256 $verified.selection_sha256 --format text
```

현재 R2 위치를 오브제에 등록해야 하는 경우 WOM이 먼저 해당 작업의 승인을 요청한다. 일부 위치의 등록을 확인할 수 없으면 PC 사본을 그대로 두고 준비된 사본의 새 선택값을 발행한다. 위 절차에 따라 그 선택을 따로 미리 보고 승인한다. 실행 도중 끊겼다면 작업 상태와 결과를 먼저 확인한다. WOM은 파일별 기록을 확인하며, 이미 끝난 위치에 새로 생긴 파일은 보류한다.

### 4. 같은 zet에서 열거나 한 개만 복원한다

zet의 `assets`에 연결된 원래 오브제 ID를 사용한다. 본문 수정은 `zet-revision-plan`과 `zet-revision-write`, 다른 zet 연결은 `zettel-edge-batch`로 계속할 수 있다.

```powershell
& $wom object-storage-open $archive --object-id $oid --store-ref $current @connection --ttl-seconds 300 --approve --reviewed-by person:operator
$one = & $wom object-storage-restore $archive --only $oid --store-ref $current @connection --dry-run --format json | ConvertFrom-Json
& $wom object-storage-restore $archive --only $oid --store-ref $current @connection --approve --reviewed-by person:operator --expected-manifest-sha256 $one.plan_sha256
```

열기는 한시적인 비공개 읽기 링크를 브라우저로 직접 전달한다. 복원은 지정한 한 오브제의 내용을 확인하고 WOM 관리 폴더에 저장한다.

빈 Git 표식 때문에 열기 영수증을 아카이브 안에 안전하게 기록할 수 없으면 Windows 사용자 전용 영역에 암호화해 보관한다. 브라우저에 파일이 열린 뒤 WOM도 `browser_opened`를 반환하는지 확인한다. 복원까지 시험하면 WOM 관리 폴더에 파일 한 개가 다시 생겨 그만큼 PC 공간을 사용한다.

### 5. 복원 시험으로 생긴 관리 사본을 다시 비운다

보기만 하려면 4단계의 열기를 사용한다. 복원이 필요하면 먼저 복원 미리보기의 안내를 읽는다. **이미 v0.4.73에서 복원한 관리 사본은 PC에 남는다.** 당시 영수증에는 바이트의 크기와 해시는 있어도 지금 그 자리에 있는 파일이 당시 생성된 파일인지 확인할 식별 정보가 없다. 업데이트 후에도 예전 영수증의 효력은 같다.

v0.4.74에서 새로 복원한 이관 오브제는 생성 당시의 파일 신원을 서명된 기록과 대조할 수 있다. 아래 예시는 기존 zet의 같은 오브제 ID 하나를 지정한다. 예상 용량을 확인한 뒤 승인하면 WOM이 현재 R2 내용과 로컬 파일을 다시 확인한다. 파일이 교체됐거나 초안이나 보호된 출처에 필요하면 보존한다. 정리해도 zet의 연결, 출처 증빙, R2 원본은 계속 사용할 수 있다.

```powershell
$managed = & $wom object-storage-offload $archive --only $oid --store-ref $current @connection --dry-run --format json | ConvertFrom-Json
$managed | Select-Object planned_object_count, planned_local_bytes_freed
if ($managed.planned_object_count -eq 1 -and $managed.plan_sha256) {
  & $wom object-storage-offload $archive --only $oid --store-ref $current @connection --approve --reviewed-by person:operator --expected-manifest-sha256 $managed.plan_sha256 --format text
}
```

## 두 사본 정리가 멈추면 먼저 확인하세요

WOM이 현재 실행의 진행 기록을 쓰는 순간 Git 변경으로 판단해 멈출 수 있던 문제를 고쳤습니다. Git 잠금이나 확인할 수 없는 변경이 생기면 계속 멈춥니다. 아래 명령에는 당시의 두 사본 선택값과 **정리 미리보기**의 계획값을 넣으세요. 원격 저장소에 접속하거나 파일을 지우지 않고 관리본과 이관본을 영수증과 대조합니다.

```powershell
$archive = Read-Host "Archive root"
$store = Read-Host "Registered store reference"
$selection = Read-Host "paired_selection_sha256"
$plan = Read-Host "Original paired cleanup plan_sha256"
& $wom object-storage-offload $archive --store-ref $store --apply-migration $selection --include-managed --dry-run --inspect-pair-outcome $plan --format json
```

종료 기록이 있어도 두 벌이 모두 정리됐다는 뜻은 아닙니다. `paired_copy_outcome`에서 건수와 용량을 따로 보세요. 한 벌만 남았거나 영수증과 장부가 맞지 않으면 재실행을 멈추고 현 상태를 보존하세요. 두 벌 모두 남았고 중단 원인이 해소됐으면 새 미리보기에서 범위를 확인하고 다시 승인하세요.

Windows 출처 정보 복원 시험은 별도 미리보기에서만 선택하세요. 사본별 출처 정보를 현재 Windows 사용자용으로 암호화해 보관하고 임시 파일에서 본문과 출처 정보를 대조합니다. 시험이 성공해도 해당 사본의 정리는 계속 보류합니다. 초안이 경로를 쓰는 경우 두 가지 보류 사유를 함께 확인하세요.

출처 정보 확인은 위의 결과 조회와 나눠 실행한다. 검증에 사용했던 같은 연결 설정(`@connection`)을 사용한다. 비공개 대조표는 아직 없는 파일을 지정하고 개인용으로 보관한다. 각 파일이 원래 있던 위치와 대기본까지 함께 확인한다. 결과의 `windows_origin_review`에서 보존 시험 완료 여부와 초안 연결을 확인한다.

```powershell
$privateReport = Read-Host "New private report file"
& $wom object-storage-offload $archive --store-ref $store --apply-migration $selection @connection --include-managed --dry-run --preserve-windows-origin --private-plan-output $privateReport --format json
```
