import base64
import hashlib

from services.control.vault import VaultPseudonyms, VaultUnavailable
from services.control.vault_identity import is_vault_identity, topic_vehicle_id, vehicle_id_value


def mock_identity(vin):
    return "vault:v1:" + base64.b64encode(hashlib.sha256(vin.encode()).digest()).decode()


class MockVault:
    name = "vault_fixture"
    allows_real_transport = True

    def issue(self, vins):
        return {vin: mock_identity(vin) for vin in vins}


def test_batch_reference_and_new_login_after_expiration(tmp_path, monkeypatch):
    role, secret = tmp_path / "role", tmp_path / "secret"
    role.write_text("test-role\n")
    secret.write_text("test-secret\n")
    vault = VaultPseudonyms("https://localhost", None, role, secret)
    vault.batch_size = 2
    calls = []
    clock = [0]
    monkeypatch.setattr("services.control.vault.time.monotonic", lambda: clock[0])

    def post(path, body, token=None):
        calls.append(path)
        if path.endswith("/login"):
            assert body == {"role_id": "test-role", "secret_id": "test-secret"}
            return {"auth":{"client_token":"test-token","lease_duration":60}}
        assert path == "/v1/transit/hmac/vin-pseudonym/sha2-256"
        assert token == "test-token"
        assert body["key_version"] == 1
        rows = [{"hmac": mock_identity(base64.b64decode(item["input"]).decode()),
                 "reference": item["reference"], "valid": False} for item in body["batch_input"]]
        return {"data": {"batch_results": rows}}

    monkeypatch.setattr(vault, "_post", post)
    assert vault.issue(["VIN1","VIN2","VIN3"]) == MockVault().issue(["VIN1","VIN2","VIN3"])
    assert len(calls) == 3
    clock[0] = 61
    assert vault.issue(["VIN1"])["VIN1"] == mock_identity("VIN1")
    assert sum(path.endswith("/login") for path in calls) == 2


def test_invalid_response_is_not_used_and_completed_batch_is_retained(monkeypatch):
    vault = VaultPseudonyms("https://localhost", None, "role", "secret")
    vault.token, vault.expires, vault.batch_size = "test-token", float("inf"), 2
    rows = [{"reference":"1","hmac":mock_identity("A")},{"reference":"1","hmac":mock_identity("B")}]
    def post(*args):
        if rows:
            result = rows[:]
            rows.clear()
            return {"data":{"batch_results":result}}
        raise VaultUnavailable
    monkeypatch.setattr(vault, "_post", post)
    assert vault.issue(["A","B","C"]) == {"B": mock_identity("B")}


def test_topic_encoding_keeps_one_segment_and_preserves_digest():
    digest = bytes([255]) * 32
    identity = "vault:v1:" + base64.b64encode(digest).decode()
    segment = topic_vehicle_id(identity)
    assert is_vault_identity(identity)
    assert vehicle_id_value(identity) == base64.b64encode(digest).decode()
    assert "/" in identity and "/" not in segment
    assert base64.urlsafe_b64decode(segment.removeprefix("vault-v1-") + "=") == digest
