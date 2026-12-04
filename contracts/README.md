# 공통 계약

OBD JSON Schema와 UI/API/Worker가 함께 사용할 계약의 위치입니다.

개발 기준은 OBD 타입 3/4입니다. 문서 표·예제의 차이는 실제 수신 규격과 확인하기 전 확정하지 않습니다. 특히 em, xyz, 단위·배율은 전송 호환성 확인 항목입니다. 제품 사용 안내는 ../docs/USAGE.md를 참고하세요.

시험 실행과 상시 운영의 전송 본문은 `{vehicleId, ty, ts, pld}` 순서이며 `vehicleId`에는 Vault 응답의 `vault:v1:` 이후 Base64 값을 넣습니다. 토픽의 차량 구간은 같은 HMAC 바이트를 패딩 없는 Base64url로 표현하고 `vault-v1-`를 앞에 붙입니다. `profiles`는 봉투 안의 `ty·ts·pld` 규격입니다.
