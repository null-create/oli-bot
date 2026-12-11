import pytest

from oli_bot.egress import (
    DataSensitivity,
    EgressConfig,
    EgressPolicy,
    TrustZone,
    classify_backend,
    parse_egress_policy,
    requires_local_backend,
    resolve_egress,
)


class _Backend:
    def __init__(self, name, **attrs):
        self.__class__.__name__ = name
        for k, v in attrs.items():
            setattr(self, k, v)


def test_default_resolution_unrestricted():
    cfg = resolve_egress({}, backend=_Backend("OllamaBackend", base_url="http://localhost:11434"))
    assert cfg.data_sensitivity == DataSensitivity.PUBLIC
    assert cfg.policy == EgressPolicy.UNRESTRICTED


def test_sensitivity_derives_minimum_egress():
    cfg = resolve_egress({"data_sensitivity": "confidential"}, backend=_Backend("OllamaBackend", base_url="http://localhost:11434"))
    assert cfg.policy == EgressPolicy.REDACT_ON_RETURN
    cfg2 = resolve_egress({"data_sensitivity": "restricted"}, backend=_Backend("TransformersBackend"))
    assert cfg2.policy == EgressPolicy.LOCAL_ONLY


def test_explicit_egress_weaker_than_sensitivity_rejected():
    with pytest.raises(Exception) as ei:
        resolve_egress(
            {"data_sensitivity": "restricted", "egress": "redact-on-return"},
            backend=_Backend("TransformersBackend"),
        )
    assert "weaker than minimum" in str(ei.value)


def test_aliases_normalized():
    assert parse_egress_policy("local_only") == EgressPolicy.LOCAL_ONLY
    assert parse_egress_policy("redact_on_return") == EgressPolicy.REDACT_ON_RETURN


def test_local_only_requires_local_backend():
    with pytest.raises(Exception) as ei:
        resolve_egress(
            {"egress": "local-only"},
            backend=_Backend("OpenAIBackend", base_url="https://api.openai.com/v1"),
        )
    assert "requires local backend" in str(ei.value)


def test_confidential_requires_local_backend():
    with pytest.raises(Exception):
        resolve_egress(
            {"data_sensitivity": "confidential"},
            backend=_Backend("OllamaBackend", base_url="http://remote-host:11434"),
        )


def test_trust_zone_override_allows_remote_host():
    cfg = resolve_egress(
        {"data_sensitivity": "confidential", "backend": {"type": "openai", "base_url": "http://gpu-box:8000/v1", "trust_zone": "local"}},
        backend=_Backend("OpenAIBackend", base_url="http://gpu-box:8000/v1"),
    )
    assert cfg.policy == EgressPolicy.REDACT_ON_RETURN


def test_classify_backend_modes():
    assert classify_backend(_Backend("TransformersBackend")) == TrustZone.LOCAL
    assert classify_backend(_Backend("OllamaBackend", base_url="http://localhost:11434")) == TrustZone.LOCAL
    assert classify_backend(_Backend("OllamaBackend", base_url="http://127.0.0.1:11434")) == TrustZone.LOCAL
    assert classify_backend(_Backend("OpenAIBackend", base_url="https://api.openai.com/v1")) == TrustZone.REMOTE
    assert classify_backend(_Backend("OpenAIBackend", base_url="http://localhost:8000/v1")) == TrustZone.LOCAL
    assert classify_backend(_Backend("HuggingFaceBackend", base_url="https://api-inference.huggingface.co")) == TrustZone.REMOTE
    # RFC1918 not trusted by default
    assert classify_backend(_Backend("OllamaBackend", base_url="http://192.168.1.50:11434")) == TrustZone.REMOTE
    # explicit trusted host
    assert classify_backend(_Backend("OllamaBackend", base_url="http://192.168.1.50:11434"), trusted_hosts="192.168.1.50") == TrustZone.LOCAL
    # missing URL fail closed
    assert classify_backend(_Backend("OpenAIBackend")) == TrustZone.REMOTE


def test_unknown_redactor_rejected():
    with pytest.raises(Exception):
        resolve_egress({"egress": "redact-on-return", "egress_redactors": ["secrets", "nope"]})


def test_requires_local_backend_helper():
    assert requires_local_backend(EgressConfig(data_sensitivity=DataSensitivity.RESTRICTED, policy=EgressPolicy.LOCAL_ONLY))
    assert requires_local_backend(EgressConfig(data_sensitivity=DataSensitivity.CONFIDENTIAL, policy=EgressPolicy.REDACT_ON_RETURN))
    assert not requires_local_backend(EgressConfig())
