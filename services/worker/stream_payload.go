package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"unicode/utf8"
)

// 준비한 본문은 루트 형식을 확인한 뒤 그대로 발행한다. 일반 map 입력은 유지한다.
func streamPayload(c streamCommand, trace bool) ([]byte, float64, float64, float64, error) {
	return streamPayloadFor(c, trace, "")
}

// identity가 있으면 차량 전송 본문을 요구한다. published는 이전 본문과의 호환을 위해 선택으로 읽는다.
// vehicleId는 맨 앞이어야 하고 발행에서 전달한 본문 규격의 식별자와 같아야 한다.
func streamPayloadFor(c streamCommand, trace bool, identity string) ([]byte, float64, float64, float64, error) {
	fail := func() ([]byte, float64, float64, float64, error) {
		return nil, 0, 0, 0, errors.New("OBD 본문을 확인하세요.")
	}
	fields := 3
	if identity != "" {
		fields = 4
		if len(c.MessageRaw) == 0 {
			return fail()
		}
	}
	if len(c.MessageRaw) == 0 {
		m := c.Message
		ty, ok := m["ty"].(float64)
		ts, tok := m["ts"].(float64)
		payload, pok := m["pld"].(map[string]any)
		raw, err := json.Marshal(m)
		if !ok || !tok || !pok || (ty != 3 && ty != 4) || len(m) != 3 || err != nil || len(raw) > 131072 {
			return fail()
		}
		tid, _ := payload["tid"].(float64)
		return raw, ty, ts, tid, nil
	}
	if c.Message != nil || len(c.MessageRaw) > 131072 || !utf8.Valid(c.MessageRaw) {
		return fail()
	}
	raw := c.MessageRaw
	decoder := json.NewDecoder(bytes.NewReader(raw))
	start, err := decoder.Token()
	if err != nil || start != json.Delim('{') {
		return fail()
	}
	seen := map[string]bool{}
	var ty, ts, tid float64
	for decoder.More() {
		key, err := decoder.Token()
		if err != nil {
			return fail()
		}
		name, ok := key.(string)
		if !ok || seen[name] {
			return fail()
		}
		seen[name] = true
		switch name {
		case "vehicleId":
			var value string
			if identity == "" || len(seen) != 1 || decoder.Decode(&value) != nil || value != identity {
				return fail()
			}
		case "ty":
			if decoder.Decode(&ty) != nil || (ty != 3 && ty != 4) {
				return fail()
			}
		case "published":
			var stamp int64
			if identity == "" || !seen["ty"] || len(seen) != 3 || decoder.Decode(&stamp) != nil || stamp <= 0 {
				return fail()
			}
		case "ts":
			var number *float64
			if decoder.Decode(&number) != nil || number == nil {
				return fail()
			}
			ts = *number
		case "pld":
			var payload json.RawMessage
			if decoder.Decode(&payload) != nil {
				return fail()
			}
			body := bytes.TrimSpace(payload)
			if len(body) == 0 || body[0] != '{' {
				return fail()
			}
			if trace {
				var fields map[string]json.RawMessage
				if json.Unmarshal(payload, &fields) != nil {
					return fail()
				}
				_ = json.Unmarshal(fields["tid"], &tid)
			}
		default:
			return fail()
		}
	}
	end, err := decoder.Token()
	if seen["published"] {
		fields++
	}
	if err != nil || end != json.Delim('}') || len(seen) != fields || !seen["ty"] || !seen["ts"] || !seen["pld"] {
		return fail()
	}
	if decoder.Decode(new(any)) != io.EOF {
		return fail()
	}
	return raw, ty, ts, tid, nil
}
