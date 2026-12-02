"""Vault 발급값과 본문·토픽의 차량 식별자 형식을 연결한다."""
import base64
import re

VAULT_IDENTITY = re.compile(r"vault:v1:[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]=")
VERSION_PREFIX = "vault:v1:"


def is_vault_identity(value):
    return isinstance(value, str) and VAULT_IDENTITY.fullmatch(value) is not None


def vehicle_id_value(value):
    if is_vault_identity(value):
        return value.removeprefix(VERSION_PREFIX)
    return value


def topic_vehicle_id(value):
    if is_vault_identity(value):
        digest = base64.b64decode(value.removeprefix(VERSION_PREFIX))
        return "vault-v1-" + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return value
