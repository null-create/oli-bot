"""Egress policy, redaction, and audit for sub-agent dispatch boundaries.

Phase 1: absolute return semantics (fail closed). Raw sub-agent output may stay
in local process memory for the TUI, but must not cross into the root model
context, API/WebSocket frames, or persisted session/activity.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# Redaction profile version (surfaced in audit records).
REDACTOR_VERSION = "1"

# Hard cap on how much text we will scan. Scanning more than this risks slow
# regex work; we fail closed by truncating to the cap and marking the output.
DEFAULT_SCAN_MAX_CHARS = 2_000_000


class DataSensitivity(str, Enum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


class EgressPolicy(str, Enum):
    UNRESTRICTED = "unrestricted"
    REDACT_ON_RETURN = "redact-on-return"
    LOCAL_ONLY = "local-only"


class TrustZone(str, Enum):
    LOCAL = "local"
    REMOTE = "remote"
    UNKNOWN = "unknown"


_SENSITIVITY_ORDER = {
    DataSensitivity.PUBLIC: 0,
    DataSensitivity.INTERNAL: 1,
    DataSensitivity.CONFIDENTIAL: 2,
    DataSensitivity.RESTRICTED: 3,
}
_EGRESS_ORDER = {
    EgressPolicy.UNRESTRICTED: 0,
    EgressPolicy.REDACT_ON_RETURN: 1,
    EgressPolicy.LOCAL_ONLY: 2,
}

# Aliases accepted during parsing; canonical values are emitted/logged.
_EGRESS_ALIASES = {
    "unrestricted": EgressPolicy.UNRESTRICTED,
    "redact-on-return": EgressPolicy.REDACT_ON_RETURN,
    "redact_on_return": EgressPolicy.REDACT_ON_RETURN,
    "local-only": EgressPolicy.LOCAL_ONLY,
    "local_only": EgressPolicy.LOCAL_ONLY,
}
_SENSITIVITY_ALIASES = {v.value: v for v in DataSensitivity}
_TRUST_ZONE_ALIASES = {
    "auto": None,
    "local": TrustZone.LOCAL,
    "remote": TrustZone.REMOTE,
}


@dataclass(frozen=True)
class EgressConfig:
    data_sensitivity: DataSensitivity = DataSensitivity.PUBLIC
    policy: EgressPolicy = EgressPolicy.UNRESTRICTED
    redactors: tuple[str, ...] = ("secrets", "pii", "paths")
    max_chars: int = 4000
    scan_max_chars: int = DEFAULT_SCAN_MAX_CHARS

    @property
    def is_unrestricted(self) -> bool:
        return self.policy == EgressPolicy.UNRESTRICTED

    def to_metadata(self) -> dict[str, Any]:
        return {
            "data_sensitivity": self.data_sensitivity.value,
            "egress": self.policy.value,
        }


@dataclass(frozen=True)
class EgressDecision:
    text: str
    policy: EgressPolicy
    withheld: bool
    raw_chars: int
    returned_chars: int
    redactions: dict[str, int] = field(default_factory=dict)
    reason: str = ""
    truncated: bool = False

    def to_metadata(self) -> dict[str, Any]:
        return {
            "egress": self.policy.value,
            "egress_withheld": self.withheld,
            "redactions": dict(self.redactions),
        }


class EgressPolicyError(ValueError):
    """Invalid egress/sensitivity configuration."""


def _normalize_name(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EgressPolicyError(f"{field} must be a non-empty string")
    return value.strip().lower().replace("_", "-")


def parse_data_sensitivity(value: Any) -> DataSensitivity:
    name = _normalize_name(value, field="data_sensitivity")
    # keep canonical hyphen/underscore normalization harmless
    name = name.replace("-", "_")
    # map back: our enum values are plain words
    canonical = name.replace("_", "-")
    if canonical in _SENSITIVITY_ALIASES:
        return _SENSITIVITY_ALIASES[canonical]
    # also accept direct enum value
    try:
        return DataSensitivity(canonical)
    except Exception as exc:
        raise EgressPolicyError(
            f"Unknown data_sensitivity {value!r}; expected one of: "
            f"{', '.join(v.value for v in DataSensitivity)}"
        ) from exc


def parse_egress_policy(value: Any) -> EgressPolicy:
    if not isinstance(value, str) or not value.strip():
        raise EgressPolicyError("egress must be a non-empty string")
    key = value.strip().lower()
    policy = _EGRESS_ALIASES.get(key)
    if policy is None:
        # also try normalized hyphen form
        policy = _EGRESS_ALIASES.get(key.replace("_", "-"))
    if policy is None:
        raise EgressPolicyError(
            f"Unknown egress policy {value!r}; expected one of: unrestricted, "
            f"redact-on-return, local-only"
        )
    return policy


def parse_trust_zone(value: Any) -> Optional[TrustZone]:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise EgressPolicyError("backend.trust_zone must be a string")
    key = value.strip().lower()
    if key not in _TRUST_ZONE_ALIASES:
        raise EgressPolicyError(
            f"Unknown backend.trust_zone {value!r}; expected one of: auto, local, remote"
        )
    return _TRUST_ZONE_ALIASES[key]


def derived_minimum_egress(sensitivity: DataSensitivity) -> EgressPolicy:
    if sensitivity == DataSensitivity.RESTRICTED:
        return EgressPolicy.LOCAL_ONLY
    if sensitivity == DataSensitivity.CONFIDENTIAL:
        return EgressPolicy.REDACT_ON_RETURN
    return EgressPolicy.UNRESTRICTED


def requires_local_backend(config: EgressConfig) -> bool:
    return (
        config.policy == EgressPolicy.LOCAL_ONLY
        or config.data_sensitivity
        in (DataSensitivity.CONFIDENTIAL, DataSensitivity.RESTRICTED)
    )


def requires_network_restriction(config: EgressConfig) -> bool:
    """True when a sub-agent must not receive network-capable tools.

    Confidential/restricted data and local-only policies are both ingress
    hazards: a network tool in that agent's own execution context could
    exfiltrate the very data the return boundary is meant to protect.
    """
    return (
        config.policy == EgressPolicy.LOCAL_ONLY
        or config.data_sensitivity
        in (DataSensitivity.CONFIDENTIAL, DataSensitivity.RESTRICTED)
    )


_REMOTE_MCP_TRANSPORTS = {
    "http",
    "streamable-http",
    "streamable_http",
    "sse",
    "websocket",
    "ws",
}


def filter_tool_definitions_for_egress(
    tools: Sequence[Mapping[str, Any]],
    config: EgressConfig,
    *,
    server_transports: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    """Return the per-agent tool list allowed by an egress policy.

    When the agent's data sensitivity (or local-only policy) requires ingress
    restriction, network-capable built-ins and MCP tools backed by a remote
    transport are removed. MCP tools on local ``stdio`` servers are retained.
    Unknown/missing transports fail closed (treated as remote).

    This deliberately does not mutate the shared ``MCPClientManager`` offline
    state: concurrent sub-agent runs must stay isolated from one another.
    """
    copies = [dict(t) for t in tools if isinstance(t, Mapping)]
    if not requires_network_restriction(config):
        return copies

    # Imported lazily to keep ``egress`` free of a module-level dependency on
    # the tool registry (and to avoid an import cycle during startup).
    from .tools.manager import NETWORK_TOOLS

    blocked_builtins = {f"builtin__{name}" for name in NETWORK_TOOLS}
    transports = {
        str(name): str(transport or "").strip().lower()
        for name, transport in (server_transports or {}).items()
    }

    filtered: list[dict[str, Any]] = []
    for tool in copies:
        name = str(tool.get("name", ""))
        if name in blocked_builtins:
            continue
        server = tool.get("server")
        if server and str(server) != "builtin":
            transport = transports.get(str(server), "")
            if transport not in ("stdio",):
                # Unknown transport also fails closed.
                continue
        filtered.append(tool)
    return filtered


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().strip("[]")
    if h in {"localhost", "localhost.localdomain"}:
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _normalize_trusted_hosts(trusted_hosts: Any) -> set[str]:
    if trusted_hosts is None:
        return set()
    if isinstance(trusted_hosts, str):
        items = [p.strip().lower() for p in trusted_hosts.split(",")]
    elif isinstance(trusted_hosts, (list, tuple, set)):
        items = [str(p).strip().lower() for p in trusted_hosts]
    else:
        items = [str(trusted_hosts).strip().lower()]
    out: set[str] = set()
    for item in items:
        if not item:
            continue
        # Allow entries like http://host:11434
        if "://" in item:
            parsed = urlparse(item)
            host = (parsed.hostname or "").lower()
            if host:
                out.add(host)
            continue
        # Strip brackets/port for bare host:port
        item = item.strip("[]")
        if ":" in item and item.count(":") == 1:
            host_part = item.rsplit(":", 1)[0].lower()
            if host_part:
                out.add(host_part)
                continue
        out.add(item)
    return out


def _backend_type(backend: Any) -> str:
    # Prefer explicit class names to avoid importing backend classes here.
    name = type(backend).__name__.lower()
    if "transformers" in name:
        return "transformers"
    if "ollama" in name:
        return "ollama"
    if "huggingface" in name:
        return "huggingface"
    if "openai" in name:
        return "openai"
    return ""


def _backend_url(backend: Any) -> str:
    for attr in ("base_url", "url", "host"):
        value = getattr(backend, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def classify_backend(
    backend: Any,
    config: Any = None,
    explicit: Optional[str | TrustZone] = None,
    trusted_hosts: Any = None,
) -> TrustZone:
    """Classify a backend as local/remote/unknown.

    Fail closed: unknown/missing URL => remote (unless explicit local or a
    backend type that is inherently local).
    """
    if isinstance(explicit, TrustZone):
        return explicit
    if isinstance(explicit, str) and explicit.strip():
        parsed = parse_trust_zone(explicit)
        if parsed is not None:
            return parsed

    btype = _backend_type(backend)
    if btype == "transformers":
        return TrustZone.LOCAL

    cfg_trusted = trusted_hosts
    if cfg_trusted is None and config is not None:
        cfg_trusted = getattr(config, "egress_trusted_hosts", None)
    trusted = _normalize_trusted_hosts(cfg_trusted)

    url = _backend_url(backend)
    if not url:
        # No URL means we cannot prove locality.
        # HuggingFace local-server mode may have base_url but model-only hosted
        # configs may not; treat missing URL as remote.
        return TrustZone.REMOTE

    parsed = urlparse(url if "://" in url else f"http://{url}")
    host = (parsed.hostname or "").lower()
    if not host:
        return TrustZone.REMOTE
    if host in trusted:
        return TrustZone.LOCAL
    if _is_loopback_host(host):
        # HuggingFace "remote" flag means hosted inference; loopback URL would
        # be unusual, but explicit remote flag should win.
        if btype == "huggingface" and bool(getattr(backend, "remote", False)):
            return TrustZone.REMOTE
        return TrustZone.LOCAL

    # Private RFC1918/link-local are NOT treated as local by default.
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return TrustZone.REMOTE
    except ValueError:
        pass

    # Hosted HuggingFace is remote.
    if btype == "huggingface":
        return TrustZone.REMOTE
    return TrustZone.REMOTE

# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

# Line-based patterns are intentionally bounded/simple to avoid catastrophic
# backtracking.
_PEM_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_BEARER = re.compile(r"(?i)\bAuthorization\s*:\s*Bearer\s+([A-Za-z0-9._\-~=+/]{8,})")
_PROVIDER_TOKEN = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|ASIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z\-_]{20,}"
    r")\b"
)
_KEY_VALUE_SECRET = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|secret(?:[_-]?key)?|password|passwd|pwd|client[_-]?secret)\b"
    r"(\s*[:=]\s*)"
    r"([\"']?)([^\s\"',;]{6,})([\"']?)"
)
_CONNECTION_STRING = re.compile(
    r"(?i)\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp|mssql)://[^\s\"'<>]+"
)

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(
    r"(?<!\w)(?:\+?1[-.\s]?)?(?:\(?\d{3}\)?[-.\s]?)\d{3}[-.\s]?\d{4}(?!\w)"
)
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_CANDIDATE_CC = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")

_SENSITIVE_PATH = re.compile(
    r"(?:(?:/Users/|/home/|C:\\Users\\)[^\s\"'`<>]+|~/[^\s\"'`<>]+)"
)

_HIGH_ENTROPY_TOKEN = re.compile(r"\b[A-Za-z0-9_\-+/=]{20,}\b")

_KNOWN_REDACTOR_PROFILES = {"secrets", "pii", "paths", "entropy", "all"}
_DEFAULT_REDACTORS = ("secrets", "pii", "paths")


def normalize_redactors(value: Any) -> tuple[str, ...]:
    if value is None:
        return _DEFAULT_REDACTORS
    if isinstance(value, str):
        parts = [p.strip().lower() for p in value.split(",") if p.strip()]
    elif isinstance(value, (list, tuple, set)):
        parts = [str(p).strip().lower() for p in value if str(p).strip()]
    else:
        raise EgressPolicyError("egress_redactors must be a string or list of strings")
    if not parts:
        return _DEFAULT_REDACTORS
    unknown = [p for p in parts if p not in _KNOWN_REDACTOR_PROFILES]
    if unknown:
        raise EgressPolicyError(
            f"Unknown egress redactor(s): {', '.join(sorted(set(unknown)))}"
        )
    expanded: list[str] = []
    for p in parts:
        if p == "all":
            for name in ("secrets", "pii", "paths", "entropy"):
                if name not in expanded:
                    expanded.append(name)
        elif p not in expanded:
            expanded.append(p)
    return tuple(expanded)


def _luhn_valid(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    if len(digits) < 13 or len(digits) > 19:
        return False
    checksum = 0
    parity = len(digits) % 2
    for i, d in enumerate(digits):
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        checksum += d
    return checksum % 10 == 0


def _looks_like_sensitive_path(path: str) -> bool:
    lower = path.lower()
    markers = (
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        ".docker",
        ".env",
        "id_rsa",
        "id_ed25519",
        "credentials",
        "secret",
        "token",
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".crt",
    )
    return any(m in lower for m in markers) or lower.startswith("~/")


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    freq: dict[str, int] = {}
    for ch in s:
        freq[ch] = freq.get(ch, 0) + 1
    import math

    ent = 0.0
    length = len(s)
    for count in freq.values():
        p = count / length
        ent -= p * math.log2(p)
    return ent


def _is_probably_nonsecret(token: str) -> bool:
    # Avoid common false positives.
    if re.fullmatch(r"[0-9a-f]{32}", token.lower()):
        return True  # md5-like
    if re.fullmatch(r"[0-9a-f]{40}", token.lower()):
        return True  # sha1-like
    if re.fullmatch(r"[0-9a-f]{64}", token.lower()):
        return True  # sha256-like
    if re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        token.lower(),
    ):
        return True  # uuid
    if re.fullmatch(r"[A-Za-z0-9_./\\-]+", token) and "/" in token and len(token) < 40:
        # likely a path fragment
        return True
    return False


@dataclass
class _Replacement:
    start: int
    end: int
    text: str
    kind: str


def _collect(pattern: re.Pattern[str], text: str, kind: str, group: int = 0) -> list[_Replacement]:
    out: list[_Replacement] = []
    for m in pattern.finditer(text):
        try:
            start, end = m.span(group)
            value = m.group(group)
        except Exception:
            start, end = m.span(0)
            value = m.group(0)
        if start < 0 or end <= start:
            continue
        out.append(_Replacement(start=start, end=end, text=value, kind=kind))
    return out


def _apply_replacements(text: str, replacements: list[_Replacement]) -> tuple[str, dict[str, int]]:
    if not replacements:
        return text, {}
    # Longest-first, then earliest start.
    replacements.sort(key=lambda r: (-(r.end - r.start), r.start))
    chosen: list[_Replacement] = []
    occupied: list[tuple[int, int]] = []
    for r in replacements:
        if any(not (r.end <= s or r.start >= e) for s, e in occupied):
            continue
        chosen.append(r)
        occupied.append((r.start, r.end))
    chosen.sort(key=lambda r: r.start)
    counts: dict[str, int] = {}
    parts: list[str] = []
    cursor = 0
    for r in chosen:
        if r.start < cursor:
            continue
        parts.append(text[cursor:r.start])
        parts.append(f"[REDACTED:{r.kind}]")
        counts[r.kind] = counts.get(r.kind, 0) + 1
        cursor = r.end
    parts.append(text[cursor:])
    return "".join(parts), counts


def redact_text(
    text: str,
    profiles: Sequence[str] | str | None = None,
    *,
    scan_max_chars: int = DEFAULT_SCAN_MAX_CHARS,
) -> tuple[str, dict[str, int], bool]:
    """Return (redacted_text, counts, truncated_by_scan_cap).

    Failures should be handled by caller (fail closed). This function itself is
    deterministic and does not log raw content.
    """
    profiles_norm = normalize_redactors(profiles)
    raw = "" if text is None else str(text)
    truncated = False
    if len(raw) > scan_max_chars:
        raw = raw[:scan_max_chars]
        truncated = True

    replacements: list[_Replacement] = []
    profile_set = set(profiles_norm)

    if "secrets" in profile_set:
        replacements.extend(_collect(_PEM_BLOCK, raw, "secret"))
        replacements.extend(_collect(_JWT, raw, "secret"))
        replacements.extend(_collect(_PROVIDER_TOKEN, raw, "secret"))
        replacements.extend(_collect(_CONNECTION_STRING, raw, "secret"))
        for m in _BEARER.finditer(raw):
            replacements.append(_Replacement(m.start(1), m.end(1), m.group(1), "secret"))
        for m in _KEY_VALUE_SECRET.finditer(raw):
            replacements.append(_Replacement(m.start(4), m.end(4), m.group(4), "secret"))

    if "pii" in profile_set:
        replacements.extend(_collect(_EMAIL, raw, "email"))
        replacements.extend(_collect(_SSN, raw, "ssn"))
        for m in _PHONE.finditer(raw):
            digits = re.sub(r"\D", "", m.group(0))
            if len(digits) >= 10:
                replacements.append(_Replacement(m.start(0), m.end(0), m.group(0), "phone"))
        for m in _IBAN.finditer(raw):
            replacements.append(_Replacement(m.start(0), m.end(0), m.group(0), "iban"))
        for m in _CANDIDATE_CC.finditer(raw):
            candidate = m.group(0)
            digits = re.sub(r"\D", "", candidate)
            if _luhn_valid(digits):
                replacements.append(_Replacement(m.start(0), m.end(0), candidate, "payment-card"))

    if "paths" in profile_set:
        for m in _SENSITIVE_PATH.finditer(raw):
            value = m.group(0)
            if _looks_like_sensitive_path(value):
                replacements.append(_Replacement(m.start(0), m.end(0), value, "sensitive-path"))

    if "entropy" in profile_set:
        for m in _HIGH_ENTROPY_TOKEN.finditer(raw):
            token = m.group(0)
            if _is_probably_nonsecret(token):
                continue
            if _shannon_entropy(token) >= 4.0:
                replacements.append(_Replacement(m.start(0), m.end(0), token, "high-entropy"))

    redacted, counts = _apply_replacements(raw, replacements)
    return redacted, counts, truncated

# ---------------------------------------------------------------------------
# Receipts / decisions
# ---------------------------------------------------------------------------


def _count_redactions(counts: Mapping[str, int]) -> dict[str, int]:
    return {k: int(v) for k, v in counts.items() if int(v) > 0}


def format_redaction_header(
    *, agent_name: str, raw_chars: int, returned_chars: int, redactions: Mapping[str, int]
) -> str:
    red = _count_redactions(redactions)
    if red:
        parts = ",".join(f"{k}:{red[k]}" for k in sorted(red))
    else:
        parts = "0"
    return (
        f"[egress:redact-on-return agent={agent_name} "
        f"redactions={parts} raw_chars={raw_chars} returned_chars={returned_chars}]"
    )


def format_receipt(
    *,
    agent_name: str,
    status: str,
    raw_chars: int,
    error_class: str | None = None,
    reason: str | None = None,
) -> str:
    status_norm = "error" if status == "error" else "done"
    fields = [
        "egress:local-only",
        "withheld=true",
        f"agent={agent_name}",
        f"status={status_norm}",
    ]
    if error_class:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", error_class)[:80]
        fields.append(f"error_class={safe}")
    fields.append(f"raw_chars={max(0, int(raw_chars))}")
    header = "[" + " ".join(fields) + "]"
    if status_norm == "error":
        body = "Error output withheld by local-only egress policy."
    else:
        body = "Output withheld by local-only egress policy. No payload was returned to the dispatcher."
    if reason:
        body = f"{body} ({reason})"
    return f"{header}\n{body}"


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    if max_chars <= 0:
        return "", bool(text)
    if len(text) <= max_chars:
        return text, False
    marker = "\n[truncated by egress]"
    if max_chars <= len(marker):
        return text[:max_chars], True
    keep = max_chars - len(marker)
    return text[:keep].rstrip() + marker, True


def apply_egress(
    raw_text: Any,
    config: EgressConfig,
    *,
    agent_name: str = "sub-agent",
    error: bool = False,
    status: str | None = None,
) -> EgressDecision:
    """Apply an egress policy to text. Never raises; fails closed."""
    text = "" if raw_text is None else str(raw_text)
    raw_chars = len(text)
    pol = config.policy
    effective_status = status or ("error" if error else "done")

    try:
        if pol == EgressPolicy.UNRESTRICTED:
            return EgressDecision(
                text=text,
                policy=pol,
                withheld=False,
                raw_chars=raw_chars,
                returned_chars=len(text),
                redactions={},
            )

        if pol == EgressPolicy.LOCAL_ONLY:
            # Never include raw text or exception details.
            err_cls = None
            if error:
                err_cls = "Error"
            receipt = format_receipt(
                agent_name=agent_name,
                status=effective_status,
                raw_chars=raw_chars,
                error_class=err_cls,
            )
            return EgressDecision(
                text=receipt,
                policy=pol,
                withheld=True,
                raw_chars=raw_chars,
                returned_chars=len(receipt),
                redactions={},
                reason="local-only",
            )

        # redact-on-return
        redacted, counts, scan_truncated = redact_text(
            text,
            config.redactors,
            scan_max_chars=config.scan_max_chars,
        )
        if scan_truncated:
            redacted = redacted.rstrip() + "\n[truncated by egress scan cap]"
        redacted, out_truncated = _truncate_text(redacted, config.max_chars)
        header = format_redaction_header(
            agent_name=agent_name,
            raw_chars=raw_chars,
            returned_chars=len(redacted),
            redactions=counts,
        )
        safe = f"{header}\n{redacted}" if redacted else header
        # returned_chars counts payload chars after truncation (header excluded
        # only in header field? keep simple: count payload)
        return EgressDecision(
            text=safe,
            policy=pol,
            withheld=False,
            raw_chars=raw_chars,
            returned_chars=len(redacted),
            redactions=_count_redactions(counts),
            truncated=scan_truncated or out_truncated,
        )
    except Exception:
        # Fail closed. Never return raw.
        logger.exception("Egress filter failed; withholding output (fail closed)")
        receipt = format_receipt(
            agent_name=agent_name,
            status="error" if error else effective_status,
            raw_chars=raw_chars,
            error_class="EgressFilterError" if error else None,
            reason="egress filter failure",
        )
        return EgressDecision(
            text=receipt,
            policy=EgressPolicy.LOCAL_ONLY if pol == EgressPolicy.LOCAL_ONLY else pol,
            withheld=True,
            raw_chars=raw_chars,
            returned_chars=len(receipt),
            redactions={},
            reason="filter_error",
        )


def resolve_egress(
    agent_config: Mapping[str, Any],
    backend: Any = None,
    config: Any = None,
) -> EgressConfig:
    """Resolve and validate per-agent egress config.

    Raises EgressPolicyError on invalid config so callers can skip the agent.
    """
    raw_sens = agent_config.get("data_sensitivity", None)
    raw_egress = agent_config.get("egress", None)

    sensitivity = (
        parse_data_sensitivity(raw_sens)
        if raw_sens is not None
        else DataSensitivity.PUBLIC
    )
    if raw_egress is None:
        policy = derived_minimum_egress(sensitivity)
    else:
        policy = parse_egress_policy(raw_egress)

    min_policy = derived_minimum_egress(sensitivity)
    if _EGRESS_ORDER[policy] < _EGRESS_ORDER[min_policy]:
        raise EgressPolicyError(
            f"egress {policy.value!r} is weaker than minimum {min_policy.value!r} "
            f"required by data_sensitivity {sensitivity.value!r}"
        )

    redactors = normalize_redactors(
        agent_config.get("egress_redactors", None)
        or (getattr(config, "egress_redactors", None) if config is not None else None)
    )
    max_chars_raw = agent_config.get("egress_max_chars", None)
    if max_chars_raw is None and config is not None:
        max_chars_raw = getattr(config, "egress_max_chars", None)
    max_chars = int(max_chars_raw) if max_chars_raw is not None else 4000
    if max_chars <= 0:
        raise EgressPolicyError("egress_max_chars must be > 0")

    scan_max_raw = (
        getattr(config, "egress_scan_max_chars", None) if config is not None else None
    )
    scan_max_chars = int(scan_max_raw) if scan_max_raw is not None else DEFAULT_SCAN_MAX_CHARS
    if scan_max_chars <= 0:
        raise EgressPolicyError("egress_scan_max_chars must be > 0")

    cfg = EgressConfig(
        data_sensitivity=sensitivity,
        policy=policy,
        redactors=redactors,
        max_chars=max_chars,
        scan_max_chars=scan_max_chars,
    )

    # Backend locality validation when a backend is present.
    if backend is not None and requires_local_backend(cfg):
        backend_cfg = agent_config.get("backend") if isinstance(agent_config.get("backend"), Mapping) else None
        explicit_tz = None
        if backend_cfg is not None:
            explicit_tz = backend_cfg.get("trust_zone")
        zone = classify_backend(
            backend,
            config=config,
            explicit=explicit_tz,
            trusted_hosts=getattr(config, "egress_trusted_hosts", None) if config is not None else None,
        )
        if zone != TrustZone.LOCAL:
            btype = _backend_type(backend) or type(backend).__name__
            url = _backend_url(backend) or "<no-url>"
            raise EgressPolicyError(
                f"agent requires local backend for data_sensitivity={sensitivity.value} "
                f"egress={policy.value}, but backend {btype} ({url}) is classified as {zone.value}"
            )

    return cfg


def audit_egress(
    *,
    session_id: str = "",
    task_id: str = "",
    agent: str = "",
    pool: str = "",
    config: EgressConfig,
    backend_zone: TrustZone | str = "unknown",
    decision: str,
    raw_chars: int,
    returned_chars: int,
    redactions: Mapping[str, int] | None = None,
    duration_ms: int | None = None,
) -> None:
    """Emit a metadata-only audit record. Never logs raw content."""
    payload = {
        "event": "egress_decision",
        "session_id": session_id,
        "task_id": task_id,
        "agent": agent,
        "pool": pool,
        "data_sensitivity": config.data_sensitivity.value,
        "egress": config.policy.value,
        "backend_zone": backend_zone.value if isinstance(backend_zone, TrustZone) else str(backend_zone),
        "decision": decision,
        "raw_chars": int(raw_chars),
        "returned_chars": int(returned_chars),
        "redactions": _count_redactions(redactions or {}),
        "redactor_version": REDACTOR_VERSION,
    }
    if duration_ms is not None:
        payload["duration_ms"] = int(duration_ms)
    try:
        logger.info("egress_audit %s", json.dumps(payload, sort_keys=True))
    except Exception:
        # Never break the run because audit logging failed.
        logger.debug("Failed to emit egress audit record", exc_info=True)
