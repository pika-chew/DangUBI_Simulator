"""AppRole로 인증하고 Vault Transit에서 차량 식별자를 발급받는다."""
import base64
import json
import os
from pathlib import Path
import ssl
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from services.control.vault_identity import is_vault_identity


class VaultUnavailable(RuntimeError):
    """자격증명과 응답 본문이 포함되지 않는 발급 오류."""


class NoRedirect(HTTPRedirectHandler):
    # 인증 요청/토큰을 다른 주소로 전달하지 않는다.
    def redirect_request(self, *args, **kwargs):
        return None


class VaultPseudonyms:
    name = "vault"
    allows_real_transport = True
    batch_size = 100

    def __init__(self, address, ca_file, role_file, secret_file):
        try:
            parsed = urlsplit(address)
            parsed.port
        except ValueError:
            raise VaultUnavailable("Vault HTTPS 주소를 확인하세요.") from None
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise VaultUnavailable("Vault HTTPS 주소를 확인하세요.")
        self.address = address.rstrip("/")
        self.role_file = Path(role_file)
        self.secret_file = Path(secret_file)
        try:
            context = ssl.create_default_context(cafile=ca_file)
        except (OSError, ValueError):
            raise VaultUnavailable("Vault CA 파일을 확인하세요.") from None
        self.opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect())
        self.lock = threading.Lock()
        self.token = None
        self.expires = 0.0

    @classmethod
    def from_environment(cls):
        names = ("DANGUBI_VAULT_ADDR", "DANGUBI_VAULT_CA_FILE", "DANGUBI_VAULT_ROLE_ID_FILE", "DANGUBI_VAULT_SECRET_ID_FILE")
        config = [os.environ.get(name) for name in names]
        if not all(config):
            raise VaultUnavailable("Vault 서버와 인증 파일 설정이 필요합니다.")
        return cls(*config)

    def _post(self, path, body, token=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Vault-Token"] = token
        request = Request(self.address + path, data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with self.opener.open(request, timeout=10) as response:
                data = json.load(response)
        except HTTPError as error:
            status = error.code
            error.close()
            if token and status == 403:
                raise PermissionError from None
            raise VaultUnavailable(f"Vault 요청이 거절되었습니다(HTTP {status}).") from None
        except (URLError, OSError, ValueError):
            raise VaultUnavailable("Vault 연결 또는 응답을 확인할 수 없습니다.") from None
        if not isinstance(data, dict) or data.get("errors"):
            raise VaultUnavailable("Vault 응답을 확인할 수 없습니다.")
        return data

    def _login(self):
        try:
            role_id = self.role_file.read_text(encoding="utf-8").strip()
            secret_id = self.secret_file.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            raise VaultUnavailable("Vault AppRole 인증 파일을 읽을 수 없습니다.") from None
        if not role_id or not secret_id:
            raise VaultUnavailable("Vault AppRole 인증 파일이 비어 있습니다.")
        auth = self._post("/v1/auth/approle/login", {"role_id": role_id, "secret_id": secret_id}).get("auth")
        token = auth.get("client_token") if isinstance(auth, dict) else None
        ttl = auth.get("lease_duration") if isinstance(auth, dict) else None
        if not isinstance(token, str) or not token or type(ttl) is not int or ttl <= 0:
            raise VaultUnavailable("Vault 로그인 토큰 또는 유효 기간을 확인할 수 없습니다.")
        self.token = token
        self.expires = time.monotonic() + ttl - min(30, ttl / 2)

    def issue(self, vins):
        issued = {}
        with self.lock:
            for offset in range(0, len(vins), self.batch_size):
                batch = vins[offset:offset + self.batch_size]
                inputs = [{"input": base64.b64encode(vin.encode("ascii")).decode("ascii"), "reference": str(index)}
                          for index, vin in enumerate(batch)]
                body = {"key_version": 1, "batch_input": inputs}
                try:
                    if not self.token or time.monotonic() >= self.expires:
                        self._login()
                    try:
                        response = self._post("/v1/transit/hmac/vin-pseudonym/sha2-256", body, self.token)
                    except PermissionError:
                        self.token = None
                        self._login()
                        response = self._post("/v1/transit/hmac/vin-pseudonym/sha2-256", body, self.token)
                except (VaultUnavailable, PermissionError):
                    if issued:
                        break
                    raise VaultUnavailable("Vault 가명 발급을 완료하지 못했습니다.") from None
                data = response.get("data")
                rows = data.get("batch_results") if isinstance(data, dict) else None
                if not isinstance(rows, list) or len(rows) != len(batch):
                    break
                for index, (vin, row) in enumerate(zip(batch, rows)):
                    if (isinstance(row, dict) and row.get("reference") == str(index)
                            and not row.get("error") and is_vault_identity(row.get("hmac"))):
                        issued[vin] = row["hmac"]
        return issued


class UnconfiguredVault:
    name = "vault_unconfigured"
    allows_real_transport = False

    def issue(self, vins):
        raise VaultUnavailable("Vault 발급 설정을 확인하세요.")
