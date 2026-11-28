"""Unit tests for the unified ``builtin__arxiv`` tool.

Covers: tool registration, argument dispatch for every action, offline/dry-run
and workspace gating, SSRF guard behavior (including redirect revalidation),
and the fact that no test reaches the real network.
"""

from __future__ import annotations

import requests
import pytest

from oli_bot.config import AppConfig
from oli_bot.sessions import SCOPE_WRITE, Session
from oli_bot.tools import arxiv as arxiv_tool
from oli_bot.tools.manager import BuiltinToolManager, NETWORK_TOOLS


def _manager(**config_kwargs) -> BuiltinToolManager:
    options = {"_env_file": None, "offline_mode": False, **config_kwargs}
    return BuiltinToolManager(config=AppConfig(**options))


def _paper(text: str = "full paper text") -> arxiv_tool.PaperResult:
    return arxiv_tool.PaperResult(
        arxiv_id="2401.12345",
        version="v1",
        title="A Paper",
        authors=["A. Author"],
        abstract="Abstract",
        categories=["cs.AI"],
        published="2024-01-01T00:00:00Z",
        updated="2024-01-01T00:00:00Z",
        comment="",
        format="html",
        text=text,
        verified=True,
        coverage=1.0,
        figures=0,
        tables=0,
        pdf_pages=2,
        warnings=[],
        attempts={},
        sha256="abc",
        fetched_at="2024-01-01T00:00:00+00:00",
        text_file="/tmp/arxiv_papers/2401.12345v1.md",
        pdf_file="/tmp/arxiv_papers/2401.12345v1.pdf",
    )


# ---------- registration ------------------------------------------------------


def test_arxiv_tool_is_registered_and_old_tool_is_gone():
    names = {t["name"] for t in _manager().get_tool_definitions()}
    assert "builtin__arxiv" in names
    assert "builtin__search_arxiv" not in names


def test_arxiv_schema_exposes_all_actions():
    defs = {t["name"]: t for t in _manager().get_tool_definitions()}
    params = defs["builtin__arxiv"]["parameters"]
    assert params["properties"]["action"]["enum"] == [
        "search",
        "metadata",
        "read",
        "download",
    ]
    assert params["required"] == ["action"]
    assert {"query", "arxiv_id", "out_dir", "force", "verify"} <= set(
        params["properties"]
    )


def test_arxiv_is_network_gated():
    assert "arxiv" in NETWORK_TOOLS


# ---------- dispatch ----------------------------------------------------------


@pytest.mark.asyncio
async def test_search_action_delegates_to_search_arxiv(monkeypatch):
    calls = []

    def fake_search(query, max_results=10, sort_by="relevance"):
        calls.append((query, max_results, sort_by))
        return [{"title": "Paper", "source": "arXiv"}]

    monkeypatch.setattr(arxiv_tool, "search_arxiv", fake_search)
    result = await arxiv_tool._arxiv_handler(
        action="search", query="transformers", max_results=3, sort_by="submittedDate"
    )
    assert calls == [("transformers", 3, "submittedDate")]
    assert result[0]["title"] == "Paper"


@pytest.mark.asyncio
async def test_metadata_action_resolves_version_and_urls(monkeypatch):
    monkeypatch.setattr(arxiv_tool, "normalize_id", lambda raw: ("2401.12345", "v2"))
    monkeypatch.setattr(
        arxiv_tool,
        "fetch_metadata",
        lambda base: {
            "latest_version": "v3",
            "title": "Title",
            "authors": [],
            "abstract": "",
            "categories": [],
            "published": "",
            "updated": "",
            "comment": "",
        },
    )
    result = await arxiv_tool._arxiv_handler(action="metadata", arxiv_id="2401.12345v2")
    assert result["resolved_id"] == "2401.12345v2"
    assert result["requested_version"] == "v2"
    assert result["abs_url"] == "https://arxiv.org/abs/2401.12345v2"


@pytest.mark.asyncio
async def test_read_action_returns_manifest_and_text(monkeypatch):
    seen = {}

    def fake_fetch(raw_id, out_dir, **kwargs):
        seen.update(raw_id=raw_id, out_dir=out_dir, **kwargs)
        return _paper()

    monkeypatch.setattr(arxiv_tool, "fetch_paper", fake_fetch)
    result = await arxiv_tool._arxiv_handler(
        action="read",
        arxiv_id="2401.12345",
        out_dir="/tmp/arxiv_out",
        force="html",
        verify=False,
    )
    assert seen["force"] == "html"
    assert seen["verify"] is False
    assert str(seen["out_dir"]) == "/tmp/arxiv_out"
    assert result["text"] == "full paper text"
    assert result["pdf_file"].endswith(".pdf")


@pytest.mark.asyncio
async def test_read_action_can_omit_text(monkeypatch):
    monkeypatch.setattr(arxiv_tool, "fetch_paper", lambda *a, **k: _paper())
    result = await arxiv_tool._arxiv_handler(
        action="read", arxiv_id="2401.12345", include_text=False
    )
    assert "text" not in result
    assert result["text_file"].endswith(".md")


@pytest.mark.asyncio
async def test_download_action_uses_pdf_only_path(monkeypatch):
    seen = {}

    def fake_download(raw_id, out_dir):
        seen.update(raw_id=raw_id, out_dir=out_dir)
        return {"arxiv_id": raw_id, "pdf_file": "/tmp/out/paper.pdf", "title": "T"}

    monkeypatch.setattr(arxiv_tool, "download_paper", fake_download)
    result = await arxiv_tool._arxiv_handler(
        action="download", arxiv_id="2401.12345", out_dir="/tmp/out"
    )
    assert seen["raw_id"] == "2401.12345"
    assert str(seen["out_dir"]) == "/tmp/out"
    assert result["pdf_file"] == "/tmp/out/paper.pdf"


@pytest.mark.asyncio
async def test_action_specific_argument_validation():
    result = await _manager().call_tool("arxiv", {"action": "search"})
    assert result.startswith("Error executing arxiv:")
    assert "requires 'query'" in result

    result = await _manager().call_tool("arxiv", {"action": "read"})
    assert "requires 'arxiv_id'" in result


@pytest.mark.asyncio
async def test_routing_through_manager_uses_arxiv_handler(monkeypatch):
    monkeypatch.setattr(
        arxiv_tool,
        "search_arxiv",
        lambda query, **kwargs: [{"title": "Routed Paper", "source": "arXiv"}],
    )
    result = await _manager().call_tool(
        "arxiv", {"action": "search", "query": "graph neural networks"}
    )
    assert "Routed Paper" in result


# ---------- gating ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args",
    [
        {"action": "search", "query": "x"},
        {"action": "metadata", "arxiv_id": "2401.12345"},
        {"action": "read", "arxiv_id": "2401.12345"},
        {"action": "download", "arxiv_id": "2401.12345"},
    ],
)
async def test_offline_mode_blocks_every_action(args):
    result = await _manager(offline_mode=True).call_tool("arxiv", args)
    assert "offline" in result.lower()


@pytest.mark.asyncio
async def test_dry_run_previews_only_writing_actions(monkeypatch):
    monkeypatch.setattr(arxiv_tool, "search_arxiv", lambda query, **kw: ["result"])
    monkeypatch.setattr(
        arxiv_tool, "download_paper", lambda *a, **k: {"pdf_file": "should-not-run"}
    )
    m = _manager(dry_run=True)

    search_result = await m.call_tool("arxiv", {"action": "search", "query": "x"})
    assert "DRY RUN" not in search_result
    assert "result" in search_result

    download_result = await m.call_tool(
        "arxiv", {"action": "download", "arxiv_id": "2401.12345"}
    )
    assert "[DRY RUN]" in download_result

    read_result = await m.call_tool(
        "arxiv", {"action": "read", "arxiv_id": "2401.12345"}
    )
    assert "[DRY RUN]" in read_result


@pytest.mark.asyncio
async def test_read_prompts_for_out_dir_and_honours_deny(tmp_path):
    async def deny(description):
        return "deny"

    session = Session(workspace=tmp_path / "workspace")
    m = BuiltinToolManager(
        config=AppConfig(_env_file=None, offline_mode=False), session=session
    )
    outside = tmp_path / "elsewhere" / "papers"

    result = await m.call_tool(
        "arxiv",
        {"action": "read", "arxiv_id": "2401.12345", "out_dir": str(outside)},
        confirm_callback=deny,
    )
    assert "Permission denied" in result


def test_session_write_scope_only_applies_to_writing_actions(tmp_path):
    workspace = tmp_path / "workspace"
    session = Session(workspace=workspace)
    assert (
        session.needs_permission(
            "arxiv", {"action": "read", "out_dir": str(workspace / "arxiv_papers")}
        )
        == SCOPE_WRITE
    )
    assert (
        session.needs_permission(
            "arxiv", {"action": "download", "out_dir": str(tmp_path / "outside")}
        )
        == SCOPE_WRITE
    )
    assert session.needs_permission("arxiv", {"action": "search", "query": "x"}) is None
    assert (
        session.needs_permission("arxiv", {"action": "metadata", "arxiv_id": "x"})
        is None
    )


# ---------- SSRF guard --------------------------------------------------------


def test_polite_get_rejects_unsafe_url_before_request(monkeypatch):
    monkeypatch.setattr(arxiv_tool.time, "sleep", lambda *_: None)
    monkeypatch.setattr(
        arxiv_tool, "_check_ssrf", lambda url: "Error: SSRF protection."
    )

    def fail(*args, **kwargs):
        raise AssertionError("network request must not happen")

    monkeypatch.setattr(arxiv_tool._session, "get", fail)
    with pytest.raises(ValueError, match="SSRF"):
        arxiv_tool.polite_get("https://arxiv.org/pdf/2401.12345")


def test_polite_get_revalidates_redirect_hops(monkeypatch):
    monkeypatch.setattr(arxiv_tool.time, "sleep", lambda *_: None)
    checked = []
    requests_made = []

    def fake_check(url):
        checked.append(url)
        return None if len(checked) == 1 else "Error: SSRF protection."

    redirect = requests.Response()
    redirect.status_code = 302
    redirect.headers["location"] = "http://169.254.169.254/latest/meta-data/"

    def fake_get(url, **kwargs):
        requests_made.append(url)
        return redirect

    monkeypatch.setattr(arxiv_tool, "_check_ssrf", fake_check)
    monkeypatch.setattr(arxiv_tool._session, "get", fake_get)

    with pytest.raises(ValueError, match="SSRF"):
        arxiv_tool.polite_get("https://arxiv.org/pdf/2401.12345")

    assert checked == [
        "https://arxiv.org/pdf/2401.12345",
        "http://169.254.169.254/latest/meta-data/",
    ]
    assert len(requests_made) == 1
