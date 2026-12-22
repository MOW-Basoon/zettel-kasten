# 반입을 마친 대기본만 정리하기

Windows의 같은 사용자와 같은 아카이브에서 시작하세요. 아래 절차는 `staging` 또는 기존 `objets` 안의 정식 반입 대기본에 적용됩니다. WOM은 대기본을 다시 반입하거나 R2에 보내지 않습니다. 관리본과 이관 폴더 사본은 정리 대상에 넣지 않습니다.

## 1. 보존 상태와 실제 정리 대상을 구분해서 확인하기

먼저 이전 작업의 종료 상태를 확인하고 확인되지 않은 무결성 오류는 조사하세요. 동일한 내용의 세 벌이 있다면 아래 예시처럼 이관 폴더를 지정하세요. 외부 폴더는 대조할 자료만 들어 있는 폴더를 고르세요. 검사량에 따라 시간이 걸립니다.

```powershell
$wom = Read-Host '현재 프로젝트 실행기의 전체 경로'
$archive = Read-Host '아카이브 루트 전체 경로'
$folder = Read-Host '아카이브 기준 대기 폴더 (예: staging/incoming)'
$other = Read-Host '남겨 둘 이관 폴더 전체 경로'
$private = Read-Host '아카이브 밖에 새로 만들 비공개 검토 파일의 전체 경로'
& $wom --version
$common = @($archive, '--preserved-staged', $folder, '--format', 'json')
$defer = @()
# 보류 목록을 쓰는 경우 두 미리보기에서 같은 파일을 지정하세요.
# $defer = @('--deferred', 'C:\private\deferred.json')
$check = & $wom staged-cleanup-check $archive --staged $folder @defer --dry-run --format json | ConvertFrom-Json
$check.summary
if (-not $check.ok) { throw '검사 차단 사유를 먼저 확인하세요.' }
$plan = & $wom activity-cleanup @common @defer --retained-migration-folder $other --private-plan-output $private --dry-run | ConvertFrom-Json
$plan | Select-Object planned_copy_count,planned_local_bytes_freed,retained,held_count,restore_source,not_inspected
$plan.failed_items | Select-Object -First 10
if (-not $plan.ok -or -not $plan.plan_sha256) { throw '정리할 수 있는 대기본이 없습니다.' }
```

`staged-cleanup-check`는 삭제하지 않습니다. 그 결과가 `preserved`더라도 정리 미리보기에서 해당 **경로**를 정식 반입한 영수증과 장부, 독립된 로컬 관리본, 연결·초안·진행 중인 작업을 다시 확인합니다. 이관 폴더를 지정하면 그 안에도 독립된 동일 내용의 사본이 있어야 합니다. 이관본이 없는 경우에만 `--retained-migration-folder $other`를 빼세요. 이때 이관본 수는 미확인으로 표시됩니다.

검토 파일의 `items`에는 대기본(`target`)과 남길 사본(`kept`, 관리본 먼저)의 실제 경로와 크기가 들어 있습니다. 밖으로 보내지 마세요. 화면의 `planned_local_bytes_freed`는 정리 예정 파일 크기의 합입니다. 디스크 할당 방식에 따라 실제 여유 공간 변화와 차이가 있을 수 있습니다. 관리본이 없는 항목은 이 절차에서 건드리지 않습니다. 원격에만 보관돼 있다면 관리본 복원에 필요한 원격 읽기량과 비용을 별도로 검토하세요. 이번 정리 절차의 원격 요청은 0건입니다.

## 2. 목록 한 번 승인하기

검토한 목록과 바이트, 남길 두 벌, 보류 항목이 예상과 맞을 때만 실행하세요. 미리보기 뒤 추가된 파일은 선택에 포함되지 않습니다.

```powershell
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
