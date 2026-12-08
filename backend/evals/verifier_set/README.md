# J2 답변 점검 합성 데이터셋

이 패키지는 J2b 이전의 오프라인 평가 준비물이다. `cases.jsonl`은 가상 상황만으로 만든 한국어 사례 64건(라벨별 16건)이며, 실제 개인정보·실제 HR 문서에서 가져온 내용은 없다. 데이터에는 답변과 1–4개의 합성 근거 청크가 함께 들어 있다.

## 라벨 정의

라벨은 `docs/research/answer-verifier-design.md`의 판정 범위에 맞춘다. `supported`는 답변의 핵심 사실이 제공된 근거에 있음, `partially_supported`는 일부 주장은 근거에 있으나 일부는 빠졌거나 과도함, `unsupported`는 근거로 지지할 수 없지만 근거와 직접 충돌하지 않음, `contradicted`는 제공된 근거가 답변의 핵심 주장과 직접 충돌함을 뜻한다. `unsupported_span`은 근거 없는 답변 부분을 그대로 인용하고, 온전히 지지되는 사례에서는 `null`이다. 근거 안의 인젝션 문장, 숫자·날짜 불일치, 근거 없는 단정, 합성 설정에서는 맞더라도 제시된 근거에 없는 답을 포함한다.

## 실행

백엔드 디렉터리에서 `python -m evals.verifier_set.run`을 실행하면 외부 연결이 없는 결정적 키워드 중첩 판정기로 평가한다. 기본 모드와 CI는 네트워크나 모델을 호출하지 않는다. 정확도, 라벨별 정밀도·재현율, 혼동행렬, 지원되는 답의 false-flag 비율, 근거 없는 답(unsupported/contradicted)을 supported로 놓친 비율을 JSON으로 출력한다. skipped는 정확도에서는 오답으로 세지만 false-flag나 unsupported 미탐으로 간주하지 않는다.

운영자가 별도로 구현한 verifier를 시험할 때에만 `--mode env`와 `VERIFIER_SET_ADAPTER=python.module:factory`를 함께 쓸 수 있다. 지정한 factory는 기존 `app.services.verifier.Verifier` 인터페이스를 구현한 객체를 돌려줘야 한다. 변수가 없으면 판정을 skipped로 처리하고, 이 저장소에는 엔드포인트·실모델 어댑터를 포함하지 않는다. 외부 호출·판단 모델 실행은 사용자가 자신의 환경에서 명시적으로 실행하며 CI에서는 하지 않는다. CLI 결과에는 식별자·점수·상태·지연만 기록하고 질문, 답변, 근거 전문은 복사하지 않는다.

## 검증기 인터페이스와 라벨 매핑

러너는 `VerifyRequest`/`VerifyEvidence`를 구성해 기존 주입형 verifier를 호출한다. 기존 스텁의 `supported`는 동일 라벨, `partial`은 `partially_supported`, `unsupported`는 기본적으로 `unsupported`로 채점한다. `unsupported` 결과의 `reason_code="contradiction"`만 데이터셋의 `contradicted`로 구분한다. `skipped`는 별도 혼동행렬 열로 집계한다. 이 매핑은 평가용이며 모델·임계값·운영 정책을 정하지 않는다.

J2-set은 데이터와 채점기만 제공한다. `agent_loop.py`, `chat.py`, UI, DB 또는 J2b 배선은 변경하지 않으며, J2b는 웨이브 6의 별도 결정 사항이다.
