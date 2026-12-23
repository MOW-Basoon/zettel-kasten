# 반입을 마친 대기본만 정리하기

Windows의 같은 사용자와 같은 아카이브에서 시작하세요. 아래 절차는 `staging` 또는 기존 `objets` 안의 정식 반입 대기본에 적용됩니다. WOM은 대기본을 다시 반입하거나 R2에 보내지 않습니다. 관리본과 이관 폴더 사본은 정리 대상에 넣지 않습니다.

## 1. 보존 상태와 실제 정리 대상을 구분해서 확인하기

이전 작업에서 무결성 오류가 발생했다면 먼저 원인을 조사하세요. 동일한 내용의 세 벌이 있다면 아래 예시처럼 이관 폴더를 지정하세요. 외부 폴더는 대조할 자료만 들어 있는 폴더를 고르세요. 정리 대상을 확인하려면 `activity-cleanup --preserved-staged` 미리보기만 실행하세요. WOM은 대기본 전체를 읽기 전에 정리를 막는 이전 작업이 있는지 확인합니다. 문제가 없으면 보존 검사와 사본 대조를 이어서 진행합니다.

```powershell
$wom = Read-Host '현재 프로젝트 실행기의 전체 경로'
$archive = Read-Host '아카이브 루트 전체 경로'
$folder = Read-Host '아카이브 기준 대기 폴더 (예: staging/incoming)'
$other = Read-Host '남겨 둘 이관 폴더 전체 경로'
$private = Read-Host '아카이브 밖에 새로 만들 비공개 검토 파일의 전체 경로'
& $wom --version
$common = @($archive, '--preserved-staged', $folder, '--format', 'json')
$defer = @()
# 보류 목록을 쓴다면 아래 줄의 주석을 풀고 파일 경로를 바꾸세요.
# $defer = @('--deferred', 'C:\private\deferred.json')
$plan = & $wom activity-cleanup @common @defer --retained-migration-folder $other --private-plan-output $private --dry-run | ConvertFrom-Json
if ($plan.state -eq 'staged_operations_blocked') {
    $plan | Select-Object blocking_operation_count, blocking_reasons, next_safe_actions
    throw '사본 대조 전에 멈췄습니다. 아래의 이전 작업 확인 절차를 따르세요.'
}
$plan | Select-Object planned_copy_count,planned_local_bytes_freed,retained,held_count,restore_source,not_inspected
$plan.failed_items | Select-Object -First 10
if (-not $plan.ok -or -not $plan.plan_sha256) { throw '정리할 수 있는 대기본이 없습니다.' }
```

### 이전 작업 때문에 미리보기가 멈춘 경우

`staged_operations_blocked`이면 `blocking_operation_count`는 확인할 작업이나 기록의 수입니다. 아직 개별 대기본을 검사하지 않았으므로 `held_count`가 0이어도 **승인할 목록이 없습니다.** 2단계로 넘어가지 마세요.

비공개 검토 파일의 `blocking_operations`에서 작업별 참조(`operation_ref`)와 두 조회 명령(`status_command`, `recovery_plan_command`)을 확인하세요. 각 명령의 `.`은 **원래 아카이브 루트**입니다. 아래 예시는 1단계의 실행기와 아카이브 경로를 그대로 사용해 상태와 복구 계획만 읽습니다. 참조와 출력은 외부에 공유하지 마세요.

```powershell
if ($plan.state -ne 'staged_operations_blocked' -or -not $plan.private_plan_written) {
    throw '이번 미리보기의 비공개 검토 파일이 필요합니다.'
}
$review = Get-Content -LiteralPath $private -Raw -Encoding UTF8 | ConvertFrom-Json
foreach ($op in $review.blocking_operations) {
    if ($op.operation_ref -cnotmatch '^op:sha256:[0-9a-f]{64}$') {
        Write-Warning '작업 참조를 확인할 수 없습니다. 기록을 보존하고 점검을 요청하세요.'
        continue
    }
    & $wom operation-control $archive --operation-ref $op.operation_ref --action status --dry-run --format json
    & $wom operation-control $archive --operation-ref $op.operation_ref --action recovery-plan --dry-run --format json
}
```

실행 중이면 기다리세요. 복구가 필요하면 원래 작업의 복구 절차를 따르세요. 일지나 잠금을 직접 지우지 마세요. 작업이 끝났어도 일부만 처리됐다면 남은 사본과 복구에 필요한 경로·기록을 보존하세요. 원인을 해결한 뒤 **새 검토 파일 이름으로** 1단계부터 다시 미리 보세요. 개별 검사를 통과해 새 목록에 포함된 대기본만 승인할 수 있습니다.

### 과거 이관이 일부만 끝났거나 위치 등록이 중단된 경우

두 조회가 모두 종료 상태여도 실제 파일 처리 결과는 따로 확인해야 합니다. `blocking_reasons`에 `staged_migration_reconciliation_required`가 있으면 처음 원격 검증을 마친 결과(`remote_review_complete`)의 `selection_sha256`을 찾으세요. 이후 위치 준비 결과의 `parent_selection_sha256`과 같은 값입니다. `ready_selection_sha256`은 준비된 일부 목록의 값이라 여기에는 쓸 수 없습니다.

다음 명령은 1단계에서 지정한 폴더를 사용합니다. 예전 비공개 파일을 보존하고 새 경로를 지정하세요. 이관 승인을 반복하거나 R2에 요청하지 않습니다.

```powershell
$parent = Read-Host '처음 검증한 원래 이관 선택값 (sha256 포함)'
if ($parent -cnotmatch '^sha256:[0-9a-f]{64}$') { throw '원래 이관 선택값을 확인하세요.' }
$private = Read-Host '아카이브 밖에 새로 만들 비공개 대조 파일의 전체 경로'
$plan = & $wom activity-cleanup @common @defer --retained-migration-folder $other --reconcile-migration $parent --private-plan-output $private --dry-run | ConvertFrom-Json
$plan.migration_reconciliation
$plan | Select-Object blocking_reasons,next_safe_actions,planned_copy_count,planned_local_bytes_freed,held_count
if (-not $plan.ok -or -not $plan.plan_sha256) { throw '승인할 목록이 없습니다. 보류 사유와 대조 근거를 확인하세요.' }
```

- `completed_copy_count`는 경로별 완료 영수증과 현재 장부, 원래 경로의 부재를 확인한 수입니다. `linked_partial_count`는 같은 원래 선택의 후속 완료와 연결한 과거 부분 정리 작업 수입니다.
- `bounded_adoption_count`는 당시 등록 승인과 대상 목록으로 영향 범위를 확인한 작업 수입니다. 해당 객체는 계속 보호합니다. 등록 작업이 아무것도 바꾸지 않았다고 가정하지 않습니다.
- 승인과 대상 목록을 연결할 수 없거나 경로가 바뀌었으면 검사를 멈춥니다. `blocking_operations`의 `next_safe_action`에 따라 원본 기록을 확인하세요. 대조 결과가 일부 있더라도 새 목록이 없으면 승인할 수 없습니다.
- `remaining_copy_count`에 남은 사본과 보호 대상이 겹치면 해당 대기본도 보류합니다. 새 목록의 각 경로와 남길 두 사본을 검토하세요. 2단계 승인 시 WOM이 대조 근거를 다시 확인합니다.

### 보존 상태만 따로 확인하려는 경우

정리 미리보기에는 보존 검사가 포함되므로 파일을 두 번 읽지 않으려면 이 절을 건너뛰세요. 보존 상태만 궁금하다면 첫 예시에서 `$wom`, `$archive`, `$folder`, `$defer`만 설정하고 아래 명령만 실행하세요. 이 결과로는 정리를 승인할 수 없습니다.

```powershell
$check = & $wom staged-cleanup-check $archive --staged $folder @defer --dry-run --format json | ConvertFrom-Json
$check.summary
if (-not $check.ok) { throw '검사 차단 사유를 먼저 확인하세요.' }
```

`staged-cleanup-check`는 삭제하지 않습니다. 그 결과가 `preserved`더라도 정리 미리보기에서 해당 **경로**를 정식 반입한 영수증과 장부, 독립된 로컬 관리본, 연결·초안·진행 중인 작업을 다시 확인합니다. 이관 폴더를 지정하면 그 안에도 독립된 동일 내용의 사본이 있어야 합니다. 이관본이 없는 경우에만 `--retained-migration-folder $other`를 빼세요. 이때 이관본 수는 미확인으로 표시됩니다.

### 승인 전 검토할 내용

검토 파일의 `items`에는 대기본(`target`)과 남길 사본(`kept`, 관리본 먼저)의 실제 경로와 크기가 들어 있습니다. 밖으로 보내지 마세요. 화면의 `planned_local_bytes_freed`는 정리 예정 파일 크기의 합입니다. 디스크 할당 방식에 따라 실제 여유 공간 변화와 차이가 있을 수 있습니다. 관리본이 없는 항목은 이 절차에서 건드리지 않습니다. 원격에만 보관돼 있다면 관리본 복원에 필요한 원격 읽기량과 비용을 별도로 검토하세요. 이번 정리 절차의 원격 요청은 0건입니다.

## 2. 목록 한 번 승인하기

검토한 목록과 바이트, 남길 두 벌, 보류 항목이 예상과 맞을 때만 실행하세요. 미리보기 뒤 추가된 파일은 선택에 포함되지 않습니다.

```powershell
if (-not $plan.ok -or -not $plan.plan_sha256) { throw '새 미리보기에서 승인할 목록을 확인하세요.' }
$selection = $plan.plan_sha256
$reviewer = Read-Host '검토자 ID'
$binding = @('--expected-plan-sha256', $selection)
$done = & $wom activity-cleanup @common @binding --approve --reviewed-by $reviewer | ConvertFrom-Json
$done | Select-Object state,deleted_count,local_bytes_freed,previously_completed_count,held_count,receipt_sha256
$done.failed_items
```

변경되거나 잠긴 파일은 보류됩니다. 보류된 사본을 다시 확인하려면 원인을 해결한 뒤 **새 검토 파일 이름으로** 1단계부터 다시 진행하세요. 정리가 끝난 선택을 다시 실행해도 추가 삭제하지 않습니다. `not_inspected`에 나온 영역과 PC 전체를 정리한 것으로 해석하지 마세요.

## 3. 중단된 실행 확인하기

이전 작업이 실행 중이면 기다리세요. 같은 선택값으로만 상태를 확인하고, 중단된 승인이 확인된 경우에만 이어가세요. 완료 영수증이 없는 빈 경로는 정리한 수에 넣지 않습니다.

```powershell
$status = & $wom activity-cleanup @common @binding --status | ConvertFrom-Json
$status
```

상태가 `in_progress_or_interrupted`이면 아직 실행 중일 수도 있습니다. `operation-control`과 기존 실행 상태를 대조해 종료가 확인된 뒤에만 다음 명령을 실행하세요. 삭제 시작 기록만 있고 완료 영수증이 없는 빈 경로는 자동 복원도 보류됩니다. 현재 경로와 관리본을 확인하고 복구 절차를 검토하세요.

```powershell
& $wom activity-cleanup @common @binding --resume --reviewed-by $reviewer
```

조회 자체의 삭제 수는 0입니다. 이전 실행분은 `recorded_deleted_count`, `recorded_local_bytes_freed`에서 확인하세요.

## 4. 기존 zet에서 열고 원래 위치로 복원하기

기존 zet의 첨부를 열어 보세요. 관리본과 연결을 유지하므로 첨부를 다시 반입할 필요가 없습니다. 대기본이 다시 필요하면 비공개 검토 파일에서 해당 번호를 고르세요. 정리 완료 영수증과 현재 관리본의 내용을 확인한 뒤, 원래 상위 폴더가 그대로이고 원래 위치가 비어 있을 때만 복원합니다. 복원은 별도 쓰기입니다.

```powershell
$number = [int](Read-Host '복원할 대기본 번호')
$restore = @('--staged-selection-sha256', $selection, '--restore-item', $number)
$preview = & $wom activity-cleanup @common @restore --dry-run | ConvertFrom-Json
$preview
if (-not $preview.ok -or -not $preview.plan_sha256) { throw '복원 조건을 먼저 확인하세요.' }
# 복원 번호와 크기를 검토한 뒤에만 실행하세요.
& $wom activity-cleanup @common @restore --approve --expected-plan-sha256 $preview.plan_sha256 --reviewed-by $reviewer
```
