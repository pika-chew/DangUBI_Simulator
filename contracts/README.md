# 공통 계약

OBD JSON Schema와 UI/API/Worker가 함께 사용할 계약의 위치입니다.

개발 기준은 OBD 타입 3/4입니다. 문서 표·예제의 차이는 실제 수신 규격과 확인하기 전 확정하지 않습니다. 특히 em, xyz, 단위·배율은 전송 호환성 확인 항목입니다. 제품 사용 안내는 ../docs/USAGE.md를 참고하세요.

시험 실행과 상시 운영의 전송 본문은 `{vehicleId, ty, published, ts, pld}` 순서입니다. `published`는 송신용 JSON을 만든 서버 실제 시각을 Unix epoch 밀리초로 기록하고, `ts`는 가상 운행 시각을 유지합니다. 같은 JSON의 재발행에는 기존 `published`가 남고, 복구 과정에서 새로 생성한 JSON에는 생성 시각이 기록됩니다. `vehicleId`는 Vault 응답의 `vault:v1:` 이후 Base64 값입니다. 토픽 차량 구간은 같은 HMAC 바이트를 패딩 없는 Base64url로 표현하고 `vault-v1-`를 앞에 붙입니다. `profiles`는 생성기의 `ty·ts·pld` 규격입니다.
