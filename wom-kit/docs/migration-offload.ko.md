# 이관 원본을 R2에서 확인하고 PC 사본만 정리하기

예전 이관 폴더와 R2에 원본이 각각 있고 WOM에 오브제 ID가 등록돼 있을 때 사용하는 Windows 절차다. 먼저 한 파일로 시험한다. 같은 zet의 원본을 열고 한 개만 복원하는 것까지 확인한 뒤 전체 장부로 진행할 수 있다.

### 1. 예전 기록과 현재 저장소를 연결한다

장부에서 SHA-256 한 개와 예전 저장소 참조를 고른다. 현재 사용할 저장소 참조는 아카이브의 `provider-bindings.yml`에서 활성화된 R2 설정의 `auth.account_ref`를 확인한다. 현재 설정과 등록 영수증이 유효해야 한다. 다음 PowerShell 예시의 값은 개발용 예시다. `$source`에는 정리할 이관 폴더 하나를 지정한다. 아카이브 안에 별도로 둔 이관 폴더도 선택할 수 있다. WOM 관리 폴더와 Git이 추적하는 파일은 보호된다.

```powershell
$archive = 'D:\sample\archive'
$source = 'D:\sample\imported-originals'
$old = 'storage:account:historical'
$current = 'storage:account:registered'
$oid = 'sha256:' + ('a' * 64)
$scope = @('--only', $oid, '--store-ref', $old, '--registered-store-ref', $current,
  '--migration-root', $source, '--migration-ledger', 'D:\sample\ledger.jsonl',
  '--migration-key-map', 'D:\sample\keys.jsonl')
archive object-storage-offload $archive @scope --dry-run --format text
```

장부의 각 줄에는 `sha256`과 `bytes`가 필요하다. 열 이름이 다르면 `--migration-sha256-field`, `--migration-size-field`를 지정한다. 여러 장부는 `--migration-ledger`를 반복한다. 키 매핑의 각 줄에는 같은 `sha256`과 버킷 안의 정확한 `remote_key`를 넣는다. 전체 장부를 선택하려면 `--only $oid`를 `--all-sessions`로 바꾼다. 미리보기는 이관 폴더에서 찾은 실제 사본과 WOM 관리 폴더에서 발견한 별도 사본을 각각 집계한다.

#### 상위 폴더에 불완전한 Git 표식이 있을 때

v0.4.70부터 이관 폴더와 아카이브가 같은 프로젝트 아래에 있고 상위 `.git`에 `HEAD`가 없어도, 1단계에서 파일을 장부와 대조하고 2단계에서 R2 내용을 확인할 수 있다. `migration_git_inventory_unavailable`은 WOM이 그 PC 사본의 Git 추적 여부를 확인할 수 없다는 뜻이다. 표식과 원본을 현재 위치에 두고 아래 원격 확인 단계로 진행한다. 정상 저장소나 연결된 Git 작업트리에서 추적하는 파일도 PC에 보존한다.

### 2. 원격 내용을 확인한다

아래 연결값을 등록된 버킷의 값으로 바꾼다. 자격증명 참조는 WOM에 이미 등록한 키 이름이나 현재 프로세스가 사용할 수 있는 환경 변수 이름이다. 명령줄에는 키 값을 넣지 않는다.

```powershell
$connection = @('--endpoint-host', 'example.r2.cloudflarestorage.com', '--bucket', 'sample-private',
  '--access-key-id-ref', 'env:WOM_DEV_ACCESS', '--secret-access-key-ref', 'env:WOM_DEV_SECRET')
$review = archive object-storage-offload $archive @scope @connection --verify-migration --dry-run --format json | ConvertFrom-Json
$verified = archive object-storage-offload $archive @scope @connection --verify-migration --approve --reviewed-by person:operator --expected-manifest-sha256 $review.plan_sha256 --progress --format json | ConvertFrom-Json
$verified.migration_folder
$verified.managed_folder
```

이 단계는 R2에서 바이트를 순서대로 읽어 전체 크기와 SHA-256을 확인한다. 검증 기록은 아카이브의 비공개 로컬 프로필에 저장한다. 중단되면 같은 입력으로 검증을 다시 시작한다. 저장된 검증 기록과 R2의 버전 표시가 모두 일치하면 이전 결과를 재사용한다. 원격 누락·내용 불일치·키 충돌·로컬 경로 의존이 있는 항목은 보류 사유에 나온다. 누락된 키는 옛 장부와 현재 버킷에서 확인하고, 로컬 경로에만 연결된 자료는 zet의 오브제 연결을 먼저 확인한다.

검증 결과에서 R2 내용이 일치한 사본 수(`remote_verified_count`)와 정리 승인에 포함할 수 있는 사본 수(`verified_count`)를 각각 확인한다. 한 파일이 R2와 일치해도 로컬 보호 여부가 불분명하면 전자는 1, 후자는 0이다. 이 경우 아래 정리 단계는 건너뛴다. 검증 기록을 안전하게 저장할 수 없어 `selection_sha256`이 비어 있을 때도 PC 사본은 그대로 둔다.

### 3. 검증된 사본만 정리한다

```powershell
$apply = @('--store-ref', $current, '--apply-migration', $verified.selection_sha256)
archive object-storage-offload $archive @apply @connection --dry-run --format text
archive object-storage-offload $archive @apply @connection --approve --reviewed-by person:operator --expected-manifest-sha256 $verified.selection_sha256 --format text
```

현재 R2 위치를 오브제에 등록해야 하는 경우 WOM이 먼저 해당 작업의 승인을 요청한다. 다음 정리 승인은 선택한 이관 사본에 적용된다. 실행 도중 끊겼다면 같은 선택값과 연결로 다시 실행한다. WOM은 파일별 기록을 확인하며, 이미 끝난 위치에 새로 생긴 파일은 보류한다.

### 4. 같은 zet에서 열거나 한 개만 복원한다

zet의 `assets`에 연결된 원래 오브제 ID를 사용한다. 본문 수정은 `zet-revision-plan`과 `zet-revision-write`, 다른 zet 연결은 `zettel-edge-batch`로 계속할 수 있다.

```powershell
archive object-storage-open $archive --object-id $oid --store-ref $current @connection --ttl-seconds 300 --approve --reviewed-by person:operator
$one = archive object-storage-restore $archive --only $oid --store-ref $current @connection --dry-run --format json | ConvertFrom-Json
archive object-storage-restore $archive --only $oid --store-ref $current @connection --approve --reviewed-by person:operator --expected-manifest-sha256 $one.plan_sha256
```

열기는 한시적인 비공개 읽기 링크를 브라우저로 직접 전달한다. 복원은 지정한 한 오브제의 내용을 확인하고 WOM 관리 폴더에 저장한다.
