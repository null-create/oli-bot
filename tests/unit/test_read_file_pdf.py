"""PDF support in the builtin read_file tool.

Covers detection (magic bytes / suffix), the PyMuPDF fallback, the optional
pymupdf4llm fast path, offset/length slicing over converted Markdown, the
lazy continuation footer + cache, and PDF-specific error paths.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest

from oli_bot.config import AppConfig
from oli_bot.sessions import Session
from oli_bot.tools import files
from oli_bot.tools.files import _read_file_handler
from oli_bot.tools.manager import BuiltinToolManager

pymupdf = pytest.importorskip("pymupdf")


@pytest.fixture(autouse=True)
def _clear_pdf_cache():
    files._pdf_cache.clear()
    yield
    files._pdf_cache.clear()


def _make_pdf(path: Path, pages: list[list[str]], **save_kwargs) -> Path:
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page()
        y = 72
        for line in lines:
            page.insert_text((72, y), line)
            y += 14
    doc.save(path, **save_kwargs)
    doc.close()
    return path


def _plain_pdf(tmp_path: Path, name: str = "doc.pdf") -> Path:
    return _make_pdf(
        tmp_path / name,
        [
            ["Hello PDF alpha", "some body text on page one"],
            ["Second page beta", "more body text on page two"],
        ],
    )


# ---------- happy paths ------------------------------------------------------


@pytest.mark.asyncio
async def test_pdf_native_fallback_returns_page_markdown(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_get_markdown_converter", lambda: None)
    path = _plain_pdf(tmp_path)

    result = await _read_file_handler(str(path))

    assert "## Page 1" in result
    assert "## Page 2" in result
    assert "Hello PDF alpha" in result
    assert "Second page beta" in result


@pytest.mark.asyncio
async def test_pdf_read_through_manager_keeps_tool_signature(tmp_path):
    path = _plain_pdf(tmp_path)
    manager = BuiltinToolManager(
        config=AppConfig(), session=Session(workspace=tmp_path)
    )

    result = await manager.call_tool("read_file", {"file_path": str(path)})

    assert "Hello PDF alpha" in result
    definition = next(
        d for d in manager.get_tool_definitions() if d["name"] == "builtin__read_file"
    )
    assert set(definition["parameters"]["properties"]) == {
        "file_path",
        "offset",
        "length",
    }


@pytest.mark.asyncio
async def test_pdf_detected_by_magic_bytes_without_suffix(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_get_markdown_converter", lambda: None)
    source = _plain_pdf(tmp_path)
    renamed = tmp_path / "renamed.bin"
    renamed.write_bytes(source.read_bytes())

    assert "Hello PDF alpha" in await _read_file_handler(str(renamed))


@pytest.mark.asyncio
async def test_pdf_uses_pymupdf4llm_when_available(tmp_path):
    pytest.importorskip("pymupdf4llm")
    path = _plain_pdf(tmp_path)

    result = await _read_file_handler(str(path))

    assert "Hello PDF alpha" in result
    assert "Second page beta" in result


# ---------- offset / length --------------------------------------------------


@pytest.mark.asyncio
async def test_pdf_offset_length_slices_converted_markdown(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_get_markdown_converter", lambda: None)
    path = _plain_pdf(tmp_path)

    full = await _read_file_handler(str(path), max_chars=1_000_000)
    sliced = await _read_file_handler(
        str(path), offset=10, length=25, max_chars=1_000_000
    )

    assert sliced == full[10:35]


@pytest.mark.asyncio
async def test_pdf_continuation_footer_and_cache_reuse(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_get_markdown_converter", lambda: None)
    calls = {"n": 0}
    original = files._native_pdf_page

    def counting(page, index):
        calls["n"] += 1
        return original(page, index)

    monkeypatch.setattr(files, "_native_pdf_page", counting)

    path = _make_pdf(
        tmp_path / "long.pdf",
        [
            [f"Page {i} line {j} " + ("body text " * 5) for j in range(4)]
            for i in range(1, 4)
        ],
    )
    full = await _read_file_handler(str(path), max_chars=1_000_000)
    files._pdf_cache.clear()
    calls["n"] = 0

    first = await _read_file_handler(str(path), max_chars=400)
    assert len(first) <= 400
    assert "[PDF output paused at" in first
    assert first.count("offset=") == 1
    assert calls["n"] == 3  # all three pages converted in one batch

    match = re.search(r"offset=(\d+)", first)
    assert match is not None
    body = first[: first.index("\n\n[PDF output paused")]
    rest = await _read_file_handler(
        str(path), offset=int(match.group(1)), max_chars=1_000_000
    )

    assert body + rest == full
    assert calls["n"] == 3  # continuation served from the LRU cache


# ---------- error paths ------------------------------------------------------


@pytest.mark.asyncio
async def test_corrupt_pdf_suffix_returns_pdf_error(tmp_path):
    path = tmp_path / "broken.pdf"
    path.write_text("this is not a pdf")

    result = await _read_file_handler(str(path))

    assert result.startswith("Error:")
    assert "PDF" in result
    assert "UTF-8" not in result


@pytest.mark.asyncio
async def test_password_protected_pdf_returns_clear_error(tmp_path):
    path = _make_pdf(
        tmp_path / "secret.pdf",
        [["classified"]],
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="owner",
        user_pw="user",
    )

    result = await _read_file_handler(str(path))

    assert "password-protected" in result


@pytest.mark.asyncio
async def test_image_only_pdf_reports_no_extractable_text(tmp_path, monkeypatch):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (10, 20, 30)).save(buf, format="PNG")
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_image(pymupdf.Rect(50, 50, 150, 150), stream=buf.getvalue())
    path = tmp_path / "scan.pdf"
    doc.save(path)
    doc.close()
    monkeypatch.setattr(files, "_get_markdown_converter", lambda: None)

    result = await _read_file_handler(str(path))

    assert "no extractable text" in result
    assert "OCR" in result


# ---------- non-PDF files unchanged -----------------------------------------


@pytest.mark.asyncio
async def test_text_file_reads_unchanged(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("0123456789")

    assert await _read_file_handler(str(path)) == "0123456789"
    assert await _read_file_handler(str(path), offset=2, length=3) == "234"


@pytest.mark.asyncio
async def test_non_pdf_binary_still_reports_utf8_error(tmp_path):
    path = tmp_path / "blob.bin"
    path.write_bytes(b"\xff\xfe\x00\x01")

    assert "not valid UTF-8" in await _read_file_handler(str(path))


@pytest.mark.asyncio
async def test_missing_file_unchanged(tmp_path):
    assert "File not found" in await _read_file_handler(str(tmp_path / "nope.txt"))
