from oli_bot.egress import EgressConfig, EgressPolicy, apply_egress, redact_text


def test_redacts_common_secrets():
    text = "key sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ and ghp_abcdefghijklmnopqrstuvwxyz token"
    redacted, counts, truncated = redact_text(text, ["secrets"])
    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in redacted
    assert "ghp_abcdefghijklmnopqrstuvwxyz" not in redacted
    assert "[REDACTED:secret]" in redacted
    assert counts.get("secret", 0) >= 2
    assert not truncated


def test_redacts_bearer_and_kv():
    text = "Authorization: Bearer abcdefghijklmnop\napi_key = supersecret123"
    redacted, counts, _ = redact_text(text, ["secrets"])
    assert "abcdefghijklmnop" not in redacted
    assert "supersecret123" not in redacted
    assert counts.get("secret", 0) >= 2


def test_redacts_pem_block():
    text = """before
-----BEGIN RSA PRIVATE KEY-----
MIIBogIBAAJBALalala
-----END RSA PRIVATE KEY-----
after"""
    redacted, counts, _ = redact_text(text, ["secrets"])
    assert "MIIBogIBAAJBALalala" not in redacted
    assert "[REDACTED:secret]" in redacted


def test_redacts_email_and_phone():
    text = "Contact me at jane.doe@example.com or +1 (415) 555-1212."
    redacted, counts, _ = redact_text(text, ["pii"])
    assert "jane.doe@example.com" not in redacted
    assert "415" not in redacted or "[REDACTED:phone]" in redacted
    assert counts.get("email") == 1


def test_redacts_sensitive_paths():
    text = "Found key at /home/alice/.ssh/id_rsa and ~/.aws/credentials"
    redacted, counts, _ = redact_text(text, ["paths"])
    assert "/home/alice/.ssh/id_rsa" not in redacted
    assert "~/.aws/credentials" not in redacted
    assert counts.get("sensitive-path", 0) >= 2


def test_apply_egress_local_only_receipt():
    cfg = EgressConfig(policy=EgressPolicy.LOCAL_ONLY)
    decision = apply_egress("SECRET sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ", cfg, agent_name="vault")
    assert decision.withheld is True
    assert "SECRET" not in decision.text
    assert "sk-" not in decision.text
    assert "egress:local-only" in decision.text
    assert "agent=vault" in decision.text


def test_apply_egress_redact_on_return_header():
    cfg = EgressConfig(policy=EgressPolicy.REDACT_ON_RETURN, redactors=("secrets",))
    decision = apply_egress("token=sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ", cfg, agent_name="analyst")
    assert decision.withheld is False
    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in decision.text
    assert "[egress:redact-on-return" in decision.text
    assert "redactions=" in decision.text


def test_apply_egress_unrestricted_passthrough():
    cfg = EgressConfig(policy=EgressPolicy.UNRESTRICTED)
    raw = "hello sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    decision = apply_egress(raw, cfg, agent_name="pub")
    assert decision.text == raw
    assert decision.withheld is False


def test_scan_cap_truncates_fail_closed():
    cfg = EgressConfig(policy=EgressPolicy.REDACT_ON_RETURN, redactors=("secrets",), scan_max_chars=20, max_chars=4000)
    raw = "prefix sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ suffix"
    decision = apply_egress(raw, cfg, agent_name="a")
    # Should not leak suffix beyond scan cap; result is bounded/redacted.
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in decision.text


def test_luhn_rejects_invalid_card():
    # Invalid Luhn number should not be redacted as card.
    text = "number 1234 5678 9012 3456"
    redacted, counts, _ = redact_text(text, ["pii"])
    assert counts.get("payment-card", 0) == 0


def test_redaction_failure_falls_back_to_receipt(monkeypatch):
    import oli_bot.egress as egress

    def _boom(*args, **kwargs):
        raise RuntimeError("scanner exploded")

    monkeypatch.setattr(egress, "redact_text", _boom)
    cfg = EgressConfig(policy=EgressPolicy.REDACT_ON_RETURN, redactors=("secrets",))
    raw = "secret sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    decision = egress.apply_egress(raw, cfg, agent_name="analyst")
    assert decision.withheld is True
    assert "sk-" not in decision.text
    assert "secret " not in decision.text
    assert "withheld=true" in decision.text


def test_unknown_policy_does_not_fall_back_to_unrestricted():
    import pytest

    from oli_bot.egress import EgressPolicyError, parse_egress_policy

    with pytest.raises(EgressPolicyError):
        parse_egress_policy("permissive")

