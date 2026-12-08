# SQLite 일일 백업과 복원

`SQLITE_WAL_ENABLED=1`일 때 최근 커밋은 `agent.sqlite3-wal`에 있을 수 있습니다. 실행 중인 데이터베이스 파일을 `cp`로 복사하지 말고, 이 문서의 `backup_db.py`를 사용하세요. 이 스크립트는 SQLite 온라인 백업 API로 일관된 사본을 만들고, 사본의 `PRAGMA integrity_check`가 `ok`인지 확인한 뒤에만 완성된 이름으로 게시합니다.

## 일일 백업 실행

백엔드 디렉터리에서 기본 설정으로 실행합니다. `DATABASE_PATH`가 지정되어 있으면 그 값을 쓰고, 그렇지 않으면 `backend/data/agent.sqlite3`를 사용합니다. 출력 폴더 기본값은 DB 경로의 `backups/daily/`입니다.

```bash
cd <MORROW 경로>/backend
python scripts/backup_db.py --dry-run
python scripts/backup_db.py
```

기본적으로 `agent.daily-<UTC 시각>.sqlite3` 이름으로 저장하고 최신 7개만 유지합니다. `--out-dir <백업 디렉터리>`로 출력 위치를, `--keep N`으로 보존 개수를 바꿀 수 있습니다. `--keep 0` 또는 음수는 자동 정리를 끕니다. 정리는 `agent.daily-*.sqlite3`와 그 백업에 딸린 파일만 대상으로 하며, 마이그레이션 백업(`agent.pre-migration-v*.sqlite3`)은 건드리지 않습니다. 새 사본의 무결성 검사가 실패하면 불완전한 임시 파일을 지우고 0이 아닌 종료 코드로 끝납니다.

업로드와 생성 이미지도 함께 보관하려면 `--include-files`를 지정하세요.

```bash
python scripts/backup_db.py --keep 7 --include-files
```

DB 사본과 같은 시각 접두사를 가진 `agent.daily-<UTC 시각>.files/` 디렉터리에 업로드는 `uploads/`, 생성 이미지는 `generated/` 하위 폴더로 복사합니다. 경로는 기존 `UPLOAD_DIR` 및 `GENERATED_IMAGE_DIR` 설정을 사용합니다. 이 파일 복사는 SQLite 트랜잭션과 원자적으로 묶이지 않으므로, 백업 중 파일이 바뀌는 경우 해당 파일 디렉터리는 정확히 같은 순간의 스냅샷이 아닐 수 있습니다. `--dry-run`은 출력·삭제·첨부 파일 복사 없이 작업 계획만 표시합니다.

스크립트 출력에는 백업 파일명, 크기, 무결성 결과와 정리한 백업 파일명만 표시합니다. DB 경로나 첨부 파일의 경로·내용은 출력하지 않습니다. 정기 실행 여부와 오프사이트 보관은 운영자가 백업을 확인한 뒤 별도로 결정하세요. 백업 파일 접근 권한을 제한하고, 복원에 필요한 파일을 정기적으로 확인하는 것을 권장합니다.

## 복원

복원은 SQLite DB와 관련 파일을 바꾸므로 백엔드 프로세스를 먼저 정지하세요. 복원 대상 DB와 기존 WAL/SHM 파일은 바로 삭제하지 말고 이름을 바꿔 보관합니다.

1. 사용하려는 `agent.daily-*.sqlite3` 파일에 대해 `sqlite3 "<백업 파일>" "PRAGMA integrity_check;"`를 실행하고 결과가 `ok`인지 확인합니다.
2. 백엔드 프로세스를 정지합니다.
3. 기존 `DATABASE_PATH` 파일과 존재하는 `-wal`, `-shm` 파일을 각각 다른 이름으로 옮깁니다. 살아 있는 DB의 `-wal`/`-shm`을 백업 파일 옆에 남겨 둔 채 덮어쓰지 마세요.
4. 선택한 일일 백업 파일을 `DATABASE_PATH` 위치로 복사하고, `sqlite3 "<DATABASE_PATH>" "PRAGMA integrity_check;"`로 다시 확인합니다.
5. `--include-files` 백업을 사용했다면 같은 시각의 `.files/` 폴더에서 필요한 `uploads/`와 `generated/` 내용을 각각 기존 `UPLOAD_DIR`, `GENERATED_IMAGE_DIR` 위치로 복원합니다.
6. 백엔드를 다시 시작한 뒤 애플리케이션 로그와 필요한 기능을 확인합니다. 보관해 둔 이전 DB/WAL/SHM 파일은 새 인스턴스가 정상임을 확인하기 전까지 유지하세요.

실제 경로, 서비스 정지·재시작 방법, 파일 권한은 설치 방식에 따라 다릅니다. 이 절차는 문서 예시이므로 운영 환경에 맞게 검토한 뒤 실행하세요.

## macOS launchd 예시 (설치하지 않음)

다음은 매일 새벽 3시에 스크립트를 실행하는 plist 예시입니다. `<MORROW 경로>`, `<데이터베이스 경로>`, `<백업 디렉터리>`, `<로그 디렉터리>`는 운영자가 실제 값으로 바꿔야 하는 자리표시자입니다. 계정 이름이나 개인 경로는 문서에 적지 않았습니다.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>local.morrow.daily-backup</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>&lt;MORROW 경로&gt;/backend/scripts/backup_db.py</string>
    <string>--db</string>
    <string>&lt;데이터베이스 경로&gt;</string>
    <string>--out-dir</string>
    <string>&lt;백업 디렉터리&gt;</string>
    <string>--keep</string>
    <string>7</string>
  </array>
  <key>WorkingDirectory</key>
  <string>&lt;MORROW 경로&gt;/backend</string>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>3</integer>
    <key>Minute</key>
    <integer>0</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>&lt;로그 디렉터리&gt;/daily-backup.stdout.log</string>
  <key>StandardErrorPath</key>
  <string>&lt;로그 디렉터리&gt;/daily-backup.stderr.log</string>
</dict>
</plist>
```

이 파일은 예시일 뿐이며 설치하거나 실행하지 않았습니다. plist 저장 위치, 소유자·권한 설정, `launchctl`을 이용한 등록·해제는 운영자가 경로와 실행 환경을 확인한 뒤 직접 진행해야 합니다. 오프사이트 복사나 암호화 보관도 운영 정책에 따라 별도로 설정하세요.
