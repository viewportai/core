"""Secret masking and shared redaction keys (spec/conformance/secrets), shared with ts/test/secrets.test.ts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from viewportai.core import ViewportError
from viewportai.core._secrets import decode_redact_key, derive_redact_key, mask_secrets, redaction_marker

_ROOT = Path(__file__).resolve().parents[2] / "spec" / "conformance" / "secrets"
_MASK: Any = json.loads((_ROOT / "mask.json").read_text())
_KEYS: Any = json.loads((_ROOT / "keys.json").read_text())


@pytest.mark.parametrize("case", _MASK["cases"], ids=[c["name"] for c in _MASK["cases"]])
def test_mask_vectors(case: dict[str, Any]) -> None:
    got = mask_secrets(case["schema"], case["value"], _MASK["key"].encode(), rejected=case.get("rejected") is True)
    assert got == case["expect"]


def test_no_secret_returns_the_value_itself() -> None:
    value = {"a": "b"}
    assert mask_secrets({"type": "object"}, value, b"k") is value
    assert mask_secrets(None, value, b"k") is value


@pytest.mark.parametrize("case", _KEYS["decode"], ids=[c["text"][:20] for c in _KEYS["decode"]])
def test_decode(case: dict[str, Any]) -> None:
    assert decode_redact_key(case["text"]).hex() == case["bytes_hex"]


@pytest.mark.parametrize("case", _KEYS["invalid"], ids=[c["text"][:20] for c in _KEYS["invalid"]])
def test_invalid_keys(case: dict[str, Any]) -> None:
    with pytest.raises(ViewportError) as info:
        decode_redact_key(case["text"])
    assert (info.value.code, str(info.value)) == (case["code"], case["message"])


def test_derive_and_markers() -> None:
    for c in _KEYS["derive"]:
        assert derive_redact_key(decode_redact_key(c["master"]), c["tenant"]).hex() == c["key_hex"]
    for c in _KEYS["markers"]:
        key = derive_redact_key(decode_redact_key(c["master"]), c["tenant"])
        assert redaction_marker(c["value"], key) == c["marker"]


def test_generated_keys_always_decode() -> None:
    import base64
    import secrets

    for _ in range(1000):
        assert len(decode_redact_key(secrets.token_hex(32))) == 32  # `openssl rand -hex 32`, pasted bare
        assert len(decode_redact_key(base64.b64encode(secrets.token_bytes(32)).decode())) == 32  # `-base64 32`
