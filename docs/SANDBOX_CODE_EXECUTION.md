# P1-7 코드 실행 샌드박스 운영 안내

P1-7은 짧은 Python 또는 JavaScript 코드를 Linux 컨테이너에서 실행할 수 있는 준비 단계입니다. 기본값은 `SANDBOX_ENABLED=false`이며, 비활성 상태에서는 `run_code` 도구가 레지스트리에 등록되지 않습니다. 운영 `AGENT_MODE`와 샌드박스 활성화는 사용자가 별도로 결정합니다.

## 운영자 준비

운영자가 명시적으로 이미지와 자원을 준비할 때만 다음과 같은 명령을 사용합니다. Cue는 이미지 pull, Colima/Docker 설치·변경·재시작을 수행하지 않습니다.

```sh
docker pull python:3.12-slim
docker pull node:22-slim
docker image inspect python:3.12-slim
docker system df
```

운영자는 `SANDBOX_ENABLED=true`를 켜기 전에 이미지가 준비됐는지, Colima의 기존 서비스와 메모리 여유가 충분한지 확인해야 합니다. 끄려면 `SANDBOX_ENABLED=false`로 되돌린 뒤 백엔드를 사용자가 재시작합니다. `SANDBOX_AUTO_RUN`은 기본 `false`이며, 켜더라도 `SANDBOX_NETWORK=none`이고 해당 턴에 비신뢰 외부 텍스트가 없을 때만 승인 카드를 생략합니다. 그 밖의 실행은 항상 `code.run` 승인을 요구합니다.

## 격리와 위협 모델

- 컨테이너는 읽기 전용 루트 파일시스템, `--network none`, 모든 Linux capability 제거, `no-new-privileges`, PID·메모리·CPU 제한, `/work`·`/tmp` tmpfs, 비root 사용자, `--rm`으로 실행됩니다.
- Docker CLI는 셸 문자열이나 `shell=True` 없이 리스트 인자로만 호출합니다. Docker 소켓·호스트 홈·프로젝트 디렉터리를 컨테이너에 마운트하지 않으며 `--privileged`도 사용하지 않습니다.
- 이미지가 없으면 요청 경로에서 자동 pull하지 않고 `샌드박스 이미지가 준비되지 않았습니다. 운영자가 준비해야 합니다`를 반환합니다.
- 코드, 파일, 경로는 크기·언어·상대경로를 검증합니다. 절대경로와 `..` 경로는 거부하며, 결과는 stdout·stderr·종료 코드·소요 시간과 잘림 여부만 반환합니다. 출력은 실행 코드가 만든 비신뢰 텍스트로 표시됩니다.
- 무한 루프·대량 출력은 벽시계 timeout과 출력 상한으로 제한합니다. 네트워크 요청·파일 탈출·권한 상승·Docker 소켓 접근은 컨테이너 정책과 마운트 부재로 차단됩니다.
- 승인 미리보기에는 언어·코드 SHA-256·최대 2KB 미리보기와 제한이 표시됩니다. 운영 로그와 감사 이벤트에는 코드 전문이나 비밀을 기록하지 않습니다.

실제 컨테이너 통합 스모크는 운영자가 명시적으로 준비한 환경에서만 수행합니다. 저장소 테스트는 Docker를 호출하지 않는 가짜 러너만 사용합니다.
