from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import logging
import re
import tarfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from random import choice
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import arxiv as _arxiv_sdk
import requests
from bs4 import BeautifulSoup, NavigableString

from .manager import BuiltinToolManager
from .web import _FETCH_USER_AGENTS, _check_ssrf

log = logging.getLogger("fetch_arxiv")

USER_AGENT = choice(_FETCH_USER_AGENTS)
REQUEST_DELAY = 3.0  # seconds between requests, per arXiv guidance
MAX_ATTEMPTS = 4  # per request, for 429/5xx/network errors
MIN_BODY_WORDS = 500  # below this a candidate is treated as truncated
MIN_COVERAGE = 0.85  # heuristic; calibrate on your own papers
MAX_MEMBER_BYTES = 20_000_000
ATOM = {"a": "http://www.w3.org/2005/Atom", "ax": "http://arxiv.org/schemas/atom"}
EXT = {"html": ".md", "latex": ".tex", "pdf": ".txt"}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

_session = requests.Session()
_session.headers["User-Agent"] = USER_AGENT
_last_request = 0.0


def _retry_after(resp: requests.Response) -> float | None:
    try:
        return min(float(resp.headers.get("Retry-After", "")), 120.0)
    except ValueError:
        return None


def _ssrf_safe_get(url: str, **kwargs) -> requests.Response:
    """GET with the same SSRF guard as web.py, rechecked on every redirect hop."""
    for _ in range(6):
        err = _check_ssrf(url)
        if err:
            raise ValueError(err)
        resp = _session.get(url, timeout=60, allow_redirects=False, **kwargs)
        if resp.is_redirect:
            location = resp.headers.get("location")
            if not location:
                return resp
            url = urljoin(url, location)
            continue
        return resp
    raise ValueError("Error: Too many redirects while fetching arXiv URL.")


def polite_get(url: str, **kwargs) -> requests.Response:
    """GET with rate limiting and retry/backoff on 429, 5xx and network errors."""
    global _last_request
    for attempt in range(1, MAX_ATTEMPTS + 1):
        wait = REQUEST_DELAY - (time.time() - _last_request)
        if wait > 0:
            time.sleep(wait)
        try:
            resp = _ssrf_safe_get(url, **kwargs)
        except requests.RequestException as e:
            _last_request = time.time()
            if attempt == MAX_ATTEMPTS:
                raise
            log.warning(
                "request failed (%s); retry %d/%d", e, attempt, MAX_ATTEMPTS - 1
            )
            time.sleep(2**attempt)
            continue
        _last_request = time.time()
        if resp.status_code in (429, 500, 502, 503, 504) and attempt < MAX_ATTEMPTS:
            delay = _retry_after(resp) or 2**attempt * 2
            log.warning(
                "HTTP %d from %s; retrying in %.0fs", resp.status_code, url, delay
            )
            time.sleep(delay)
            continue
        return resp
    raise RuntimeError("unreachable")


# --------------------------------------------------------------------------
# IDs and metadata
# --------------------------------------------------------------------------

_ID_RE = re.compile(
    r"^(?P<base>\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?P<ver>v\d+)?$"
)


def normalize_id(raw: str) -> tuple[str, str | None]:
    """Return (base_id, version_or_None) from an ID or arXiv URL."""
    s = raw.strip().rstrip("/")
    s = re.sub(
        r"^https?://(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|html|e-print)/", "", s
    )
    s = re.sub(r"\.pdf$", "", s)
    s = re.sub(r"^arxiv:", "", s, flags=re.I)
    m = _ID_RE.match(s)
    if not m:
        raise ValueError(f"Doesn't look like an arXiv ID: {raw!r}")
    return m["base"], m["ver"]


def fetch_metadata(base_id: str) -> dict:
    resp = polite_get("https://export.arxiv.org/api/query", params={"id_list": base_id})
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    entry = root.find("a:entry", ATOM)
    id_el = entry.find("a:id", ATOM) if entry is not None else None
    if id_el is None or "/abs/" not in (id_el.text or ""):
        raise LookupError(f"No arXiv entry found for {base_id}")

    def text(tag: str) -> str:
        el = entry.find(tag, ATOM)
        return " ".join(el.text.split()) if el is not None and el.text else ""

    vm = re.search(r"(v\d+)$", id_el.text.strip())
    return {
        "latest_version": vm.group(1) if vm else "v1",
        "title": text("a:title"),
        "authors": [
            " ".join(a.find("a:name", ATOM).text.split())
            for a in entry.findall("a:author", ATOM)
        ],
        "abstract": text("a:summary"),
        "categories": [c.get("term") for c in entry.findall("a:category", ATOM)],
        "published": text("a:published"),
        "updated": text("a:updated"),
        "comment": text("ax:comment"),
    }


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------


def search_arxiv(
    query: str,
    max_results: int = 10,
    sort_by: str = "relevance",
) -> list[dict[str, Any]]:
    """Search arXiv for papers. Kept here so all arXiv access lives in one tool."""
    try:
        sort_criterion = {
            "relevance": _arxiv_sdk.SortCriterion.Relevance,
            "lastUpdatedDate": _arxiv_sdk.SortCriterion.LastUpdatedDate,
            "submittedDate": _arxiv_sdk.SortCriterion.SubmittedDate,
        }.get(sort_by, _arxiv_sdk.SortCriterion.Relevance)

        client = _arxiv_sdk.Client()
        search = _arxiv_sdk.Search(
            query=query,
            max_results=max_results,
            sort_by=sort_criterion,
        )
        return [
            {
                "title": paper.title,
                "url": paper.entry_id,
                "pdf_url": paper.pdf_url,
                "snippet": (
                    paper.summary[:500] + "..."
                    if len(paper.summary) > 500
                    else paper.summary
                ),
                "authors": [a.name for a in paper.authors[:5]],
                "published": (
                    paper.published.strftime("%Y-%m-%d") if paper.published else ""
                ),
                "updated": (
                    paper.updated.strftime("%Y-%m-%d") if paper.updated else ""
                ),
                "categories": paper.categories,
                "source": "arXiv",
            }
            for paper in client.results(search)
        ]
    except Exception as e:
        raise Exception(f"arXiv search failed: {e}") from e


# --------------------------------------------------------------------------
# HTML -> text
# --------------------------------------------------------------------------


def _table_to_markdown(table) -> str:
    """Convert a LaTeXML data table to a GFM table (rowspan is not handled)."""
    rows = []
    for tr in table.find_all("tr"):
        if tr.find_parent("table") is not table:
            continue  # row of a nested table
        row = []
        for cell in tr.find_all(["td", "th"], recursive=False):
            txt = " ".join(cell.get_text(" ", strip=True).split()).replace("|", "\\|")
            row.append(txt)
            try:
                span = int(cell.get("colspan", 1))
            except (TypeError, ValueError):
                span = 1
            row.extend([""] * (span - 1))
        if row:
            rows.append(row)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
    lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(lines)


def html_to_text(html: str) -> tuple[str, dict]:
    """Convert an arXiv LaTeXML page to Markdown-ish text. Returns (text, counts)."""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.find("article") or soup.find("main")
    if root is None:
        return "", {}

    counts = {
        "figures": len(root.select("figure.ltx_figure")),
        "tables": len(root.select("figure.ltx_table")),
        "conversion_errors": len(root.select(".ltx_ERROR")),
        "missing_refs": len(root.select('[class*="ltx_missing"]')),
    }

    for t in list(root.select("script, style, nav, button, .ltx_phantom")):
        t.extract()

    # Math: LaTeXML keeps the TeX source in `alttext`.
    for m in root.find_all("math"):
        tex = (m.get("alttext") or m.get_text()).strip()
        block = m.get("display") == "block"
        m.replace_with(NavigableString(f"\n$${tex}$$\n" if block else f"${tex}$"))

    # Footnotes: mark them explicitly rather than splicing into the sentence.
    for note in list(root.select("span.ltx_note")):
        content = note.select_one(".ltx_note_content") or note
        note.replace_with(
            NavigableString(f" [footnote: {content.get_text(' ', strip=True)}]")
        )

    # Non-text content: say so, so the reader knows something is missing.
    for img in root.find_all("img"):
        img.replace_with(NavigableString("[image omitted]"))
    for svg in root.find_all("svg"):
        svg.replace_with(NavigableString("[drawing omitted]"))

    # Data tables only (equations are also <table>s in LaTeXML; leave those alone).
    for table in reversed(root.select("table.ltx_tabular")):
        table.replace_with(NavigableString("\n\n" + _table_to_markdown(table) + "\n\n"))

    for level in range(1, 7):
        for h in root.find_all(f"h{level}"):
            h.insert(0, "\n\n" + "#" * level + " ")
            h.append("\n\n")
    for br in root.find_all("br"):
        br.replace_with("\n")
    for tag in root.find_all(["p", "dt", "dd"]):
        tag.append("\n\n")
    for tag in root.find_all(["li", "figcaption", "caption"]):
        tag.append("\n")

    text = root.get_text().replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip(), counts


def fetch_html(pid: str):
    resp = polite_get(f"https://arxiv.org/html/{pid}")
    if resp.status_code != 200 or "/html/" not in resp.url or "ltx_" not in resp.text:
        return None
    text, counts = html_to_text(resp.text)
    if not text:
        return None
    notes = []
    if counts["conversion_errors"]:
        notes.append(
            f"HTML contains {counts['conversion_errors']} LaTeXML conversion "
            "error(s); some passages may be malformed"
        )
    if counts["missing_refs"]:
        notes.append(
            f"HTML contains {counts['missing_refs']} unresolved reference/citation marker(s)"
        )
    return text, notes, counts


# --------------------------------------------------------------------------
# LaTeX source -> text
# --------------------------------------------------------------------------


def _decode(raw: bytes, name: str, notes: list[str]) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        notes.append(f"{name}: not valid UTF-8, decoded as latin-1")
        return raw.decode("latin-1")


def read_eprint(data: bytes, notes: list[str]):
    """Return ({name: tex}, {name: bbl}) or None if the source isn't LaTeX."""
    if data[:4] == b"%PDF":
        return None  # PDF-only submission
    tex, bbl = {}, {}

    def add(name: str, raw: bytes):
        low = name.lower()
        if low.endswith(".tex"):
            tex[name] = _decode(raw, name, notes)
        elif low.endswith(".bbl"):
            bbl[name] = _decode(raw, name, notes)

    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
            for member in tar.getmembers():
                if member.isfile() and member.size <= MAX_MEMBER_BYTES:
                    add(member.name, tar.extractfile(member).read())
        return (tex, bbl) if tex else None
    except tarfile.TarError:
        pass

    try:  # single gzipped .tex file
        raw = gzip.decompress(data)
    except (OSError, EOFError):
        return None
    if b"\\documentclass" in raw or b"\\begin{document}" in raw:
        tex["main.tex"] = _decode(raw, "main.tex", notes)
        return tex, bbl
    return None


def _strip_comments(tex: str) -> str:
    """Remove LaTeX comments, honouring \\% and \\\\% . (Verbatim blocks aren't special-cased.)"""
    out = []
    for line in tex.splitlines():
        i = 0
        while i < len(line):
            c = line[i]
            if c == "\\":
                i += 2
                continue
            if c == "%":
                line = line[:i]
                break
            i += 1
        out.append(line.rstrip())
    s = "\n".join(out)
    s = re.sub(r"\\begin\{comment\}.*?\\end\{comment\}", "", s, flags=re.S)
    return re.sub(r"\n{3,}", "\n\n", s)


def flatten_tex(tex_files: dict, bbl_files: dict, notes: list[str]) -> str:
    cleaned = {n: _strip_comments(c) for n, c in tex_files.items()}

    lookup = {}
    for name in cleaned:
        p = name.removeprefix("./")
        for key in (p, p.removesuffix(".tex"), Path(p).name, Path(p).stem):
            lookup.setdefault(key, name)

    mains = [n for n, c in cleaned.items() if "\\begin{document}" in c]
    if not mains:
        mains = [n for n, c in cleaned.items() if "\\documentclass" in c]
    if not mains:
        return "\n\n".join(cleaned.values())
    mains.sort(key=lambda n: len(cleaned[n]), reverse=True)
    main = mains[0]
    if len(mains) > 1:
        notes.append(f"{len(mains)} candidate top-level .tex files; used {main!r}")

    unresolved: list[str] = []
    pattern = re.compile(r"\\(?:input|include|subfile)\s*\{([^}]+)\}")

    def expand(name: str, depth: int, stack: frozenset) -> str:
        def repl(m):
            ref = m.group(1).strip().removeprefix("./")
            target = (
                lookup.get(ref)
                or lookup.get(ref.removesuffix(".tex"))
                or lookup.get(Path(ref).name)
            )
            if target and target not in stack and depth < 10:
                return "\n" + expand(target, depth + 1, stack | {target}) + "\n"
            if not target:
                unresolved.append(ref)
            return m.group(0)

        return pattern.sub(repl, cleaned[name])

    text = expand(main, 0, frozenset({main}))

    if unresolved:
        shown = ", ".join(sorted(set(unresolved))[:8])
        notes.append(
            f"{len(set(unresolved))} \\input/\\include target(s) not in the source "
            f"and left unexpanded: {shown}"
        )
    if re.search(r"\\(?:import|subimport|InputIfFileExists)\b", text):
        notes.append("source uses \\import/\\InputIfFileExists, which are not expanded")
    if "\\iffalse" in text:
        notes.append(
            "source contains \\iffalse blocks; disabled text may still be present"
        )

    if bbl_files:
        stem = Path(main).stem
        pick = next(
            (n for n in bbl_files if Path(n).stem == stem), next(iter(bbl_files))
        )
        text += "\n\n% ---- bibliography (from .bbl) ----\n" + _strip_comments(
            bbl_files[pick]
        )
    elif "\\bibliography{" in text:
        notes.append(
            "bibliography comes from a .bib file that is not included in the output"
        )
    return text


def fetch_latex(pid: str):
    resp = polite_get(f"https://arxiv.org/e-print/{pid}")
    if resp.status_code != 200:
        return None
    notes: list[str] = []
    files = read_eprint(resp.content, notes)
    if not files:
        return None
    text = flatten_tex(files[0], files[1], notes)
    counts = {
        "figures": len(re.findall(r"\\begin\{figure\*?\}", text)),
        "tables": len(re.findall(r"\\begin\{table\*?\}", text)),
    }
    return text, notes, counts


# --------------------------------------------------------------------------
# PDF (reference copy for verification, and last-resort text)
# --------------------------------------------------------------------------


def download_pdf(pid: str, path: Path) -> Path | None:
    resp = polite_get(f"https://arxiv.org/pdf/{pid}")
    if resp.status_code != 200 or not resp.content.startswith(b"%PDF"):
        return None
    path.write_bytes(resp.content)
    return path


def extract_pdf_text(path: Path) -> tuple[str | None, int | None]:
    try:
        import pymupdf
    except ImportError:
        try:
            import fitz as pymupdf  # older PyMuPDF releases
        except ImportError:
            return None, None
    with pymupdf.open(path) as doc:
        pages = [f"--- page {i} ---\n{p.get_text()}" for i, p in enumerate(doc, 1)]
    return "\n\n".join(pages), len(pages)


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

_WORD = re.compile(r"[a-z]{5,}")


def _words(text: str) -> set[str]:
    text = unicodedata.normalize("NFKC", text).replace("\u00ad", "")
    text = re.sub(r"-\n\s*", "", text)  # PDF end-of-line hyphenation
    return set(_WORD.findall(text.lower()))


def coverage(pdf_text: str, candidate: str) -> float | None:
    """Fraction of the PDF's distinct 5+ letter words that appear in the candidate."""
    ref = _words(pdf_text)
    if len(ref) < 200:
        return None  # too little reference text to judge
    return len(ref & _words(candidate)) / len(ref)


def validate_text(text: str, fmt: str) -> list[str]:
    problems = []
    n = len(text.split())
    if n < MIN_BODY_WORDS:
        problems.append(f"only {n} words")
    if fmt == "latex" and "\\begin{document}" not in text:
        problems.append("no \\begin{document} found (fragment or non-LaTeX source)")
    return problems


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


@dataclass
class PaperResult:
    arxiv_id: str
    version: str
    title: str
    authors: list
    abstract: str
    categories: list
    published: str
    updated: str
    comment: str
    format: str  # html | latex | pdf
    text: str  # the content to send to the LLM
    verified: (
        bool | None
    )  # True: passed PDF cross-check; False: failed it; None: couldn't check
    coverage: float | None
    figures: int | None  # figures the text can't show; consider attaching the PDF
    tables: int | None
    pdf_pages: int | None
    warnings: list
    attempts: dict  # per-format outcome, for debugging
    sha256: str
    fetched_at: str
    text_file: str
    pdf_file: str | None

    def manifest(self) -> dict:
        d = asdict(self)
        d.pop("text")
        return d


def fetch_paper(
    raw_id: str,
    out_dir: str | Path = "arxiv_papers",
    *,
    force: str | None = None,
    verify: bool = True,
    min_coverage: float = MIN_COVERAGE,
) -> PaperResult:
    base, req_version = normalize_id(raw_id)
    meta = fetch_metadata(base)
    version = req_version or meta["latest_version"]
    pid = base + version
    stem = pid.replace("/", "_")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    log.info("%s: %s", pid, meta["title"])

    warnings: list[str] = []
    if req_version and req_version != meta["latest_version"]:
        warnings.append(
            f"{req_version} requested but {meta['latest_version']} is the latest; "
            "title/abstract metadata is from the latest version"
        )
    if "withdrawn" in (meta["abstract"][:300] + " " + meta["comment"]).lower():
        warnings.append("paper appears to be WITHDRAWN")

    # Reference PDF (also lets the harness attach page images for figures).
    pdf_path, pdf_text, pdf_pages = None, None, None
    if verify or force == "pdf":
        pdf_path = download_pdf(pid, out_dir / f"{stem}.pdf")
        if pdf_path is None:
            warnings.append("PDF could not be downloaded; output is unverified")
        else:
            pdf_text, pdf_pages = extract_pdf_text(pdf_path)
            if pdf_text is None:
                warnings.append("PyMuPDF not installed; output is unverified")
    elif not verify:
        warnings.append("verification disabled; output is unverified")

    fetchers = {"html": fetch_html, "latex": fetch_latex}
    formats = [] if force == "pdf" else ([force] if force else ["html", "latex"])
    attempts = {f: "not tried" for f in ("html", "latex", "pdf")}

    chosen = None  # (fmt, text, notes, counts, coverage)
    rejected = []  # candidates that failed the coverage check
    for fmt in formats:
        log.info("trying %s...", fmt)
        try:
            got = fetchers[fmt](pid)
        except requests.RequestException as e:
            attempts[fmt] = f"error: {e}"
            continue
        if got is None:
            attempts[fmt] = "unavailable"
            continue
        text, notes, counts = got
        problems = validate_text(text, fmt)
        if problems:
            attempts[fmt] = "rejected: " + "; ".join(problems)
            continue
        cov = coverage(pdf_text, text) if pdf_text else None
        if cov is not None and cov < min_coverage:
            attempts[fmt] = f"rejected: PDF coverage {cov:.2f} < {min_coverage}"
            rejected.append((cov, fmt, text, notes, counts))
            continue
        attempts[fmt] = "ok" + (f" (coverage {cov:.2f})" if cov is not None else "")
        chosen = (fmt, text, notes, counts, cov)
        break

    if chosen is None:
        pdf_usable = (
            pdf_text and not validate_text(pdf_text, "pdf") and force in (None, "pdf")
        )
        if pdf_usable:
            attempts["pdf"] = "ok (fallback)"
            chosen = ("pdf", pdf_text, [], {}, None)
            warnings.append(
                "using raw PDF text extraction: equations, tables and "
                "column order may be degraded"
            )
        elif rejected:
            cov, fmt, text, notes, counts = max(rejected, key=lambda r: r[0])
            chosen = (fmt, text, notes, counts, cov)
            warnings.append(
                f"{fmt} output FAILED the PDF cross-check "
                f"(coverage {cov:.2f}); content may be incomplete"
            )
        else:
            raise RuntimeError(
                f"Could not obtain usable text for {pid}: {attempts}"
                + (f" (PDF saved at {pdf_path})" if pdf_path else "")
            )

    fmt, text, notes, counts, cov = chosen
    warnings.extend(notes)
    verified = None if cov is None else cov >= min_coverage

    text_path = out_dir / f"{stem}{EXT[fmt]}"
    text_path.write_text(text, encoding="utf-8")
    result = PaperResult(
        arxiv_id=base,
        version=version,
        title=meta["title"],
        authors=meta["authors"],
        abstract=meta["abstract"],
        categories=meta["categories"],
        published=meta["published"],
        updated=meta["updated"],
        comment=meta["comment"],
        format=fmt,
        text=text,
        verified=verified,
        coverage=None if cov is None else round(cov, 4),
        figures=counts.get("figures"),
        tables=counts.get("tables"),
        pdf_pages=pdf_pages,
        warnings=warnings,
        attempts=attempts,
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        text_file=str(text_path),
        pdf_file=str(pdf_path) if pdf_path else None,
    )
    (out_dir / f"{stem}.json").write_text(
        json.dumps(result.manifest(), indent=2), encoding="utf-8"
    )
    log.info("done: format=%s verified=%s coverage=%s", fmt, verified, result.coverage)
    return result


def download_paper(raw_id: str, out_dir: str | Path = "arxiv_papers") -> dict:
    """Fetch just the PDF for an arXiv paper and return its metadata + path."""
    base, req_version = normalize_id(raw_id)
    meta = fetch_metadata(base)
    version = req_version or meta["latest_version"]
    pid = base + version
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = download_pdf(pid, out / f"{pid.replace('/', '_')}.pdf")
    if path is None:
        raise RuntimeError(f"Could not download PDF for {pid}")
    return {
        "arxiv_id": base,
        "version": version,
        "pdf_file": str(path),
        **meta,
    }


# --------------------------------------------------------------------------
# Built-in tool
# --------------------------------------------------------------------------


def _resolve_out_dir(out_dir: str | None) -> Path:
    return (
        Path(out_dir).expanduser().resolve() if out_dir else Path.cwd() / "arxiv_papers"
    )


def _require(value: Any, key: str, action: str) -> Any:
    if value is None or value == "":
        raise ValueError(f"action={action!r} requires '{key}'")
    return value


def _arxiv_dispatch(
    action: str,
    query: str | None = None,
    arxiv_id: str | None = None,
    max_results: int = 10,
    sort_by: str = "relevance",
    out_dir: str | None = None,
    force: str = "auto",
    verify: bool = True,
    min_coverage: float = MIN_COVERAGE,
    include_text: bool = True,
):
    if action == "search":
        return search_arxiv(
            str(_require(query, "query", action)),
            max_results=max_results,
            sort_by=sort_by,
        )

    raw_id = str(_require(arxiv_id, "arxiv_id", action))
    if action == "metadata":
        base, requested_version = normalize_id(raw_id)
        meta = fetch_metadata(base)
        resolved = base + (requested_version or meta["latest_version"])
        return {
            "arxiv_id": base,
            "requested_version": requested_version,
            "resolved_id": resolved,
            "abs_url": f"https://arxiv.org/abs/{resolved}",
            "pdf_url": f"https://arxiv.org/pdf/{resolved}",
            **meta,
        }

    target_dir = _resolve_out_dir(out_dir)
    if action == "download":
        result = download_paper(raw_id, target_dir)
        return result

    if action == "read":
        paper = fetch_paper(
            raw_id,
            target_dir,
            force=None if force == "auto" else force,
            verify=verify,
            min_coverage=min_coverage,
        )
        payload = paper.manifest()
        if include_text:
            payload["text"] = paper.text
        return payload

    raise ValueError(
        f"Unknown action {action!r}; expected one of: search, metadata, read, download"
    )


async def _arxiv_handler(
    action: str,
    query: str | None = None,
    arxiv_id: str | None = None,
    max_results: int = 10,
    sort_by: str = "relevance",
    out_dir: str | None = None,
    force: str = "auto",
    verify: bool = True,
    min_coverage: float = MIN_COVERAGE,
    include_text: bool = True,
):
    return await asyncio.to_thread(
        _arxiv_dispatch,
        action=action,
        query=query,
        arxiv_id=arxiv_id,
        max_results=max_results,
        sort_by=sort_by,
        out_dir=out_dir,
        force=force,
        verify=verify,
        min_coverage=min_coverage,
        include_text=include_text,
    )


def register_tools(manager: BuiltinToolManager) -> None:
    manager.register_tool(
        name="arxiv",
        description=(
            "Work with arXiv papers. Use action='search' to find papers, "
            "'metadata' for details by arXiv ID/URL, 'read' to fetch and parse "
            "full text, or 'download' to save the PDF. All actions need network "
            "access; 'read' and 'download' also write files into out_dir."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["search", "metadata", "read", "download"],
                    "description": (
                        "Operation to perform. 'search' requires 'query'; "
                        "'metadata', 'read' and 'download' require 'arxiv_id'."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": "Search query (action='search').",
                },
                "arxiv_id": {
                    "type": "string",
                    "description": (
                        "arXiv ID or URL, e.g. '2401.12345', "
                        "'hep-th/9901001v2', or an arxiv.org/abs/... URL."
                    ),
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum search results. Defaults to 10.",
                    "default": 10,
                    "minimum": 1,
                },
                "sort_by": {
                    "type": "string",
                    "description": "Search sort order. Defaults to 'relevance'.",
                    "enum": ["relevance", "lastUpdatedDate", "submittedDate"],
                    "default": "relevance",
                },
                "out_dir": {
                    "type": "string",
                    "description": (
                        "Directory for saved files (default: ./arxiv_papers). "
                        "Outside the workspace this requires permission."
                    ),
                },
                "force": {
                    "type": "string",
                    "description": (
                        "Preferred text format for action='read'. 'auto' tries "
                        "HTML then LaTeX source; 'pdf' extracts PDF text."
                    ),
                    "enum": ["auto", "html", "latex", "pdf"],
                    "default": "auto",
                },
                "verify": {
                    "type": "boolean",
                    "description": (
                        "Cross-check parsed text against the PDF for action='read'. "
                        "Defaults to true."
                    ),
                    "default": True,
                },
                "min_coverage": {
                    "type": "number",
                    "description": (
                        "Minimum PDF word coverage for action='read'. Defaults to 0.85."
                    ),
                    "default": MIN_COVERAGE,
                    "minimum": 0,
                    "maximum": 1,
                },
                "include_text": {
                    "type": "boolean",
                    "description": (
                        "Include full paper text in the result for action='read'. "
                        "Defaults to true; the harness may truncate long text."
                    ),
                    "default": True,
                },
            },
            "required": ["action"],
        },
        handler=_arxiv_handler,
    )
