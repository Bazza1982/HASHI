# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "pypdf>=5.0.0",
#   "fonttools>=4.50.0",
#   "python-docx>=1.1.0",
#   "openpyxl>=3.1.0",
# ]
# ///
# -*- coding: utf-8 -*-
"""Small-model-friendly local Research / Corpus helper CLI (HASHI corpus-research skill).

Run zero-config via uv:
  uv run scripts/research_helper.py <command> ...

Commands:
  inspect-docx   --path <file.docx> [--out <file.md>]
  inspect-xlsx   --path <file.xlsx> [--sheet <name>] [--sample 3]
  pdf-inventory  --dir <folder> [--out <inventory.json>] [--limit 0]
  pdf-extract    --dir <folder> --out <corpus.jsonl> [--strip-refs] [--limit 0]
  batch-code     --corpus <corpus.jsonl> --system-prompt <prompt.md> --out <coded.jsonl>
                 [--endpoint <url>] [--model qwen4-35b-a3b-q8-0] [--limit 10]
                 [--max-chars 75000] [--temperature 0.1]
  audit-coded    --coded <coded.jsonl> [--group-by <field>]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import time
import urllib.request
from collections import Counter
from pathlib import Path

DEFAULT_LLM_URL = os.environ.get(
    "HASHI_CORPUS_LLM_URL", "http://127.0.0.1:13100/v1/chat/completions"
)

_REF_HEADING_RE = re.compile(
    r"(?im)^\s*(?:\[p\.\d+\]\s*)?(?:\d+(?:\.\d+)*\.?\s+)?(references|bibliography|works\s+cited)\s*:?\s*$"
)
_PAGE_MARKER_RE = re.compile(r"\[p\.(\d+)\]")
_LOCATOR_TOKEN_RE = re.compile(
    r"^\s*(?:\[\s*)?(?:(?:pp?|pages?|pg)\.?\s*)?(\d+)(?:\s*[-–—]\s*(?:(?:pp?|pages?|pg)\.?\s*)?(\d+))?(?:\s*\])?\s*$",
    re.IGNORECASE,
)

_EXCERPT_KEYS = (
    "excerpt", "verbatim_excerpt", "quote", "source_excerpt",
    "object_source_extract", "evidence", "evidence_quote",
)
_LOCATOR_KEYS = ("locator", "page", "page_locator", "source_locator", "pages")
_CONFIDENCE_KEYS = ("confidence", "confidence_level")


def _same_path(a: Path, b: Path) -> bool:
    if a.exists() and b.exists():
        try:
            if os.path.samefile(a, b):
                return True
        except OSError:
            pass
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def _record_matches_kind(obj: dict, expected_kind: str) -> bool:
    kind = obj.get("record_kind")
    if kind:
        return kind == expected_kind
    if expected_kind == "extract":
        return ("text" in obj or "pages" in obj) and "coding" not in obj
    if expected_kind == "coded":
        return ("coding" in obj or "error" in obj) and "text" not in obj
    return True


def _assert_safe_output(
    out_path: Path,
    protected_inputs: list[Path],
    *,
    allow_resume_jsonl: bool = False,
    expected_kind: str = "",
) -> None:
    """Prevent overwriting or appending into any source input file (including hardlinks) or mismatched JSONL."""
    resolved_out = out_path.resolve()
    for inp in protected_inputs:
        if _same_path(out_path, inp):
            raise SystemExit(f"Refusing to overwrite protected input file: {out_path}")
        if inp.is_dir():
            if out_path.exists():
                for candidate in inp.rglob("*.pdf"):
                    if _same_path(out_path, candidate):
                        raise SystemExit(f"Refusing to overwrite source PDF file: {out_path}")
            try:
                resolved_out.relative_to(inp.resolve())
                if out_path.exists() and (not allow_resume_jsonl or out_path.suffix.lower() == ".pdf"):
                    raise SystemExit(f"Refusing to overwrite existing file inside input directory: {out_path}")
            except ValueError:
                pass

    if not allow_resume_jsonl and out_path.exists():
        raise SystemExit(f"Refusing to overwrite existing output file (choose a new path): {out_path}")

    if allow_resume_jsonl and out_path.exists():
        try:
            for line in out_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise ValueError("non-object line")
                if expected_kind and not _record_matches_kind(obj, expected_kind):
                    raise ValueError(f"existing JSONL does not match expected '{expected_kind}' record schema")
        except Exception as exc:
            raise SystemExit(f"Refusing to resume incompatible output file {out_path}: {exc}")


def _ensure_trailing_newline(path: Path) -> None:
    """Ensure an existing non-empty JSONL file ends with a newline before appending."""
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("rb+") as fh:
        fh.seek(-1, os.SEEK_END)
        if fh.read(1) != b"\n":
            fh.write(b"\n")


def _assert_valid_dir(dir_path: Path) -> Path:
    if not dir_path.exists() or not dir_path.is_dir():
        raise SystemExit(f"Input directory does not exist or is not a directory: {dir_path}")
    return dir_path


def strip_references(text: str) -> tuple[str, bool]:
    """Strip trailing References section only if it appears as a standalone heading in the second half."""
    matches = list(_REF_HEADING_RE.finditer(text))
    if not matches:
        return text, False
    pos = matches[-1].start()
    if pos > len(text) * 0.55:
        return text[:pos].rstrip() + "\n\n[References stripped for coding]", True
    return text, False


def _first_nonempty(mapping: dict, candidates: tuple[str, ...]):
    for k in candidates:
        val = mapping.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return val
        if isinstance(val, list) and any(str(x).strip() for x in val):
            return val
    return None


def _parse_locator_pages(locator_val) -> list[int]:
    if isinstance(locator_val, int) and not isinstance(locator_val, bool):
        return [locator_val] if locator_val > 0 else []
    if isinstance(locator_val, list):
        pages: list[int] = []
        for item in locator_val:
            parsed = _parse_locator_pages(item)
            if not parsed:
                return []
            pages.extend(parsed)
        return pages
    text = str(locator_val or "").strip()
    if not text:
        return []
    pages = []
    for part in re.split(r"[,;]+", text):
        m = _LOCATOR_TOKEN_RE.fullmatch(part)
        if not m:
            return []
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else start
        if start <= 0 or end < start or (end - start) > 200:
            return []
        pages.extend(range(start, end + 1))
    return pages


def _split_source_pages(source_text: str) -> dict[int, str]:
    matches = list(_PAGE_MARKER_RE.finditer(source_text))
    if not matches:
        return {}
    pages: dict[int, str] = {}
    for idx, m in enumerate(matches):
        pnum = int(m.group(1))
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(source_text)
        pages[pnum] = source_text[start:end].strip()
    return pages


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def validate_coding_payload(
    payload: object,
    *,
    source_text: str | None = None,
    total_pages: int | None = None,
) -> tuple[bool, list[str]]:
    """Validate that a coded LLM JSON response is non-empty and audit its evidence fields.

    Returns (is_valid_object, audit_issues).
    """
    if not isinstance(payload, dict) or not payload:
        return False, ["empty_coding_payload"]

    issues: list[str] = []
    excerpt_val = _first_nonempty(payload, _EXCERPT_KEYS)
    locator_val = _first_nonempty(payload, _LOCATOR_KEYS)
    conf_val = _first_nonempty(payload, _CONFIDENCE_KEYS)

    if excerpt_val is None:
        issues.append("missing_excerpt")
    if locator_val is None:
        issues.append("missing_locator")
    if conf_val is None:
        issues.append("missing_confidence")

    locator_pages: list[int] = []
    if locator_val is not None:
        locator_pages = _parse_locator_pages(locator_val)
        if not locator_pages:
            issues.append("invalid_locator_format")
        elif total_pages and total_pages > 0 and any(p > total_pages for p in locator_pages):
            issues.append("locator_page_out_of_range")

    if source_text is not None and excerpt_val is not None and locator_pages:
        excerpts = excerpt_val if isinstance(excerpt_val, list) else [str(excerpt_val)]
        page_map = _split_source_pages(source_text)
        if page_map:
            cited_haystack = _norm_ws(" ".join(page_map.get(p, "") for p in locator_pages))
            if not cited_haystack:
                issues.append("locator_page_missing_in_source")
            else:
                for ex in excerpts:
                    needle = _norm_ws(str(ex))
                    if not needle or needle not in cited_haystack:
                        issues.append("excerpt_not_found_on_cited_page")
                        break

    return True, issues


def _resolve_existing_extract_doc_id(obj: dict, root: Path) -> str:
    if obj.get("doc_id"):
        return str(obj["doc_id"])
    raw_path = obj.get("path")
    if raw_path:
        try:
            return Path(raw_path).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    raise SystemExit(
        f"Cannot uniquely identify legacy extract record without doc_id under {root}: {obj.get('file') or obj.get('path')}"
    )


def cmd_inspect_docx(args):
    import docx
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    p = Path(args.path)
    if not p.is_file():
        raise SystemExit(f"DOCX file not found: {p}")
    if args.out:
        _assert_safe_output(Path(args.out), [p], allow_resume_jsonl=False)

    doc = docx.Document(p)
    lines = []
    body = doc.element.body
    for child in body.iterchildren():
        if isinstance(child, CT_P):
            para = Paragraph(child, doc)
            t = para.text.strip()
            if not t:
                continue
            style = (para.style.name or "").lower()
            if style.startswith("heading 1") or style == "title":
                lines.append(f"# {t}")
            elif style.startswith("heading 2") or style == "subtitle":
                lines.append(f"## {t}")
            elif style.startswith("heading 3"):
                lines.append(f"### {t}")
            elif "list" in style or "bullet" in style:
                lines.append(f"- {t}")
            else:
                lines.append(t)
        elif isinstance(child, CT_Tbl):
            tbl = Table(child, doc)
            rows = [[c.text.strip().replace("\n", " ") for c in r.cells] for r in tbl.rows]
            if not rows:
                continue
            lines.append("")
            lines.append("| " + " | ".join(rows[0]) + " |")
            lines.append("| " + " | ".join(["---"] * len(rows[0])) + " |")
            for r in rows[1:]:
                lines.append("| " + " | ".join(r) + " |")
            lines.append("")

    md = "\n".join(lines) + "\n"
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        with out_p.open("x", encoding="utf-8") as fh:
            fh.write(md)
        print(json.dumps({
            "ok": True,
            "source": str(p),
            "out": str(out_p),
            "chars": len(md),
            "lines": len(lines),
            "tables": len(doc.tables),
        }, ensure_ascii=False, indent=2))
    else:
        print(md[:12000])


def cmd_inspect_xlsx(args):
    import openpyxl

    p = Path(args.path)
    if not p.is_file():
        raise SystemExit(f"XLSX file not found: {p}")
    wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
    targets = [args.sheet] if args.sheet else wb.sheetnames
    result = {"source": str(p), "sheets": {}}
    for name in targets:
        if name not in wb.sheetnames:
            result["sheets"][name] = {"error": "sheet not found"}
            continue
        ws = wb[name]
        preview = []
        header_row_idx = None
        headers = []
        non_empty_rows = 0
        for r_idx, row in enumerate(ws.iter_rows(values_only=True), 1):
            vals = ["" if v is None else str(v).strip() for v in row]
            non_empty = [v for v in vals if v]
            if not non_empty:
                continue
            non_empty_rows += 1
            if header_row_idx is None and len(non_empty) >= 3:
                header_row_idx = r_idx
                headers = [v[:60] for v in vals if v][:40]
            elif header_row_idx is not None and len(preview) < args.sample:
                preview.append([v[:80] for v in vals[:len(headers)]])
        result["sheets"][name] = {
            "non_empty_rows": non_empty_rows,
            "header_row": header_row_idx,
            "columns": headers,
            "sample_rows": preview,
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))


def _read_pdf_pages(pdf_path: Path) -> tuple[list[str], str | None]:
    from pypdf import PdfReader

    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        reader = PdfReader(str(pdf_path))
        pages = []
        for pg in reader.pages:
            try:
                pages.append((pg.extract_text() or "").strip())
            except Exception:
                pages.append("")
        return pages, None
    except Exception as e:
        return [], str(e)


def cmd_pdf_inventory(args):
    root = _assert_valid_dir(Path(args.dir))
    if args.out:
        _assert_safe_output(Path(args.out), [root], allow_resume_jsonl=False)

    pdfs = sorted(root.rglob("*.pdf"))
    if args.limit and args.limit > 0:
        pdfs = pdfs[:args.limit]

    items = []
    scanned = []
    errors = []
    total_pages = 0
    total_chars = 0

    for pdf in pdfs:
        doc_id = pdf.relative_to(root).as_posix()
        pages, err = _read_pdf_pages(pdf)
        if err:
            errors.append({"doc_id": doc_id, "file": pdf.name, "error": err})
            continue
        n_pages = len(pages)
        n_chars = sum(len(x) for x in pages)
        avg_chars = (n_chars / n_pages) if n_pages else 0
        is_scan = (n_pages > 0 and avg_chars < 200) or n_chars < 500
        if is_scan:
            scanned.append(doc_id)
        total_pages += n_pages
        total_chars += n_chars
        first_snippet = re.sub(r"\s+", " ", pages[0])[:240] if pages else ""
        items.append({
            "doc_id": doc_id,
            "file": pdf.name,
            "path": str(pdf),
            "size_kb": pdf.stat().st_size // 1024,
            "pages": n_pages,
            "chars": n_chars,
            "est_tokens": n_chars // 4,
            "likely_scanned": is_scan,
            "snippet": first_snippet,
        })

    summary = {
        "dir": str(root),
        "pdf_count": len(pdfs),
        "parsed_ok": len(items),
        "parse_errors": len(errors),
        "likely_scanned_count": len(scanned),
        "likely_scanned_files": scanned[:20],
        "total_pages": total_pages,
        "est_total_tokens": total_chars // 4,
        "avg_tokens_per_pdf": (total_chars // 4 // len(items)) if items else 0,
    }
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        with out_p.open("x", encoding="utf-8") as fh:
            fh.write(json.dumps({"summary": summary, "errors": errors, "items": items}, ensure_ascii=False, indent=2))
        summary["inventory_file"] = str(out_p)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_pdf_extract(args):
    root = _assert_valid_dir(Path(args.dir))
    out_p = Path(args.out)
    _assert_safe_output(out_p, [root], allow_resume_jsonl=True, expected_kind="extract")
    out_p.parent.mkdir(parents=True, exist_ok=True)

    done_ids = set()
    if out_p.exists():
        for line in out_p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            if obj.get("ok") is True or (obj.get("ok") is None and not obj.get("error") and obj.get("text")):
                done_ids.add(_resolve_existing_extract_doc_id(obj, root))
        _ensure_trailing_newline(out_p)

    pdfs = sorted(root.rglob("*.pdf"))
    extracted = 0
    skipped = 0
    failed = 0
    processed_now = 0
    with out_p.open("a", encoding="utf-8") as fh:
        for pdf in pdfs:
            doc_id = pdf.relative_to(root).as_posix()
            if doc_id in done_ids:
                skipped += 1
                continue
            if args.limit and args.limit > 0 and processed_now >= args.limit:
                break
            pages, err = _read_pdf_pages(pdf)
            if err:
                failed += 1
                rec = {
                    "record_kind": "extract",
                    "doc_id": doc_id,
                    "file": pdf.name,
                    "path": str(pdf),
                    "ok": False,
                    "error": err,
                    "pages": 0,
                    "text": "",
                }
            else:
                joined = "\n\n".join(f"[p.{i}] {txt}" for i, txt in enumerate(pages, 1) if txt)
                stripped = False
                if args.strip_refs:
                    joined, stripped = strip_references(joined)
                rec = {
                    "record_kind": "extract",
                    "doc_id": doc_id,
                    "file": pdf.name,
                    "path": str(pdf),
                    "ok": True,
                    "pages": len(pages),
                    "chars": len(joined),
                    "est_tokens": len(joined) // 4,
                    "refs_stripped": stripped,
                    "text": joined,
                }
                extracted += 1
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            processed_now += 1

    print(json.dumps({
        "ok": True,
        "out": str(out_p),
        "extracted_now": extracted,
        "skipped_existing": skipped,
        "failed": failed,
    }, ensure_ascii=False, indent=2))


def _call_llm_json(
    endpoint: str, model: str, system_prompt: str, user_text: str, temperature: float, timeout: int = 240
) -> dict:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
        "temperature": temperature,
        "response_format": {"type": "json_object"},
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = data["choices"][0]["message"]["content"].strip()
    if content.startswith("```"):
        lines = content.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        content = "\n".join(lines).strip()
    return json.loads(content)


def cmd_batch_code(args):
    corpus_p = Path(args.corpus)
    prompt_p = Path(args.system_prompt)
    out_p = Path(args.out)
    if not corpus_p.is_file():
        raise SystemExit(f"Corpus file not found: {corpus_p}")
    if not prompt_p.is_file():
        raise SystemExit(f"System prompt file not found: {prompt_p}")
    _assert_safe_output(out_p, [corpus_p, prompt_p], allow_resume_jsonl=True, expected_kind="coded")

    prompt_text = prompt_p.read_text(encoding="utf-8")
    out_p.parent.mkdir(parents=True, exist_ok=True)

    done = set()
    if out_p.exists():
        for line in out_p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                obj = json.loads(line)
                if obj.get("ok") is True:
                    key = obj.get("doc_id") or obj.get("file")
                    if key:
                        done.add(key)
        _ensure_trailing_newline(out_p)

    corpus_records: dict[str, dict] = {}
    for line in corpus_p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        key = rec.get("doc_id") or rec.get("path") or rec.get("file")
        if not key:
            continue
        if key not in corpus_records or rec.get("ok") is True:
            corpus_records[key] = rec

    processed = 0
    succeeded = 0
    failed = 0
    needs_review = 0
    t0 = time.time()

    with out_p.open("a", encoding="utf-8") as fh:
        for doc_id, rec in corpus_records.items():
            if doc_id in done:
                continue
            if args.limit and processed >= args.limit:
                break
            fname = rec.get("file") or doc_id
            raw_text = rec.get("text") or ""
            if not raw_text.strip():
                out_rec = {
                    "record_kind": "coded",
                    "doc_id": doc_id,
                    "file": fname,
                    "ok": False,
                    "error": "empty_text_or_scanned_pdf",
                }
                fh.write(json.dumps(out_rec, ensure_ascii=False) + "\n")
                fh.flush()
                failed += 1
                processed += 1
                continue

            text = raw_text
            truncated = False
            if len(text) > args.max_chars:
                head = int(args.max_chars * 0.75)
                tail = args.max_chars - head
                text = text[:head] + "\n\n[... middle truncated due to length limit ...]\n\n" + text[-tail:]
                truncated = True

            user_msg = f"DOC_ID: {doc_id}\nFILE: {fname}\nPAGES: {rec.get('pages')}\n\n{text}"
            last_err = None
            result_obj = None
            for _attempt in range(2):
                try:
                    result_obj = _call_llm_json(
                        args.endpoint, args.model, prompt_text, user_msg, args.temperature
                    )
                    break
                except Exception as e:
                    last_err = str(e)
                    time.sleep(2)

            if result_obj is not None:
                valid_obj, audit_issues = validate_coding_payload(
                    result_obj,
                    source_text=raw_text,
                    total_pages=int(rec.get("pages") or 0) or None,
                )
                if not valid_obj:
                    out_rec = {
                        "record_kind": "coded",
                        "doc_id": doc_id,
                        "file": fname,
                        "ok": False,
                        "error": "invalid_or_empty_coding_payload",
                        "audit_issues": audit_issues,
                    }
                    failed += 1
                else:
                    flag_review = bool(audit_issues)
                    if flag_review:
                        needs_review += 1
                    out_rec = {
                        "record_kind": "coded",
                        "doc_id": doc_id,
                        "file": fname,
                        "ok": True,
                        "truncated": truncated,
                        "model": args.model,
                        "needs_review": flag_review,
                        "audit_issues": audit_issues,
                        "coding": result_obj,
                    }
                    succeeded += 1
            else:
                out_rec = {
                    "record_kind": "coded",
                    "doc_id": doc_id,
                    "file": fname,
                    "ok": False,
                    "error": last_err,
                }
                failed += 1

            fh.write(json.dumps(out_rec, ensure_ascii=False) + "\n")
            fh.flush()
            processed += 1

    print(json.dumps({
        "ok": True,
        "out": str(out_p),
        "processed_now": processed,
        "succeeded": succeeded,
        "failed": failed,
        "needs_review": needs_review,
        "already_done": len(done),
        "elapsed_s": round(time.time() - t0, 1),
    }, ensure_ascii=False, indent=2))


def summarize_coded_rows(rows: list[dict], group_by: str = "") -> dict:
    latest: dict[str, dict] = {}
    for idx, r in enumerate(rows):
        key = r.get("doc_id") or r.get("file") or f"row_{idx}"
        latest[key] = r
    deduped = list(latest.values())

    ok_rows = []
    err_rows = []
    dist = Counter()
    low_conf = []
    audit_flagged = []

    for r in deduped:
        key = r.get("doc_id") or r.get("file")
        c = r.get("coding")
        if not r.get("ok"):
            err_rows.append(r)
            continue
        valid_obj, fresh_issues = validate_coding_payload(c)
        if not valid_obj:
            err_rows.append(r)
            continue
        ok_rows.append(r)
        if group_by:
            dist[str(c.get(group_by, "<missing>"))] += 1
        conf = str(c.get("confidence", c.get("confidence_level", ""))).lower()
        if conf in ("low", "uncertain") or c.get("uncertain") is True:
            low_conf.append(key)
        combined_issues = list(dict.fromkeys([*(r.get("audit_issues") or []), *fresh_issues]))
        if combined_issues or r.get("needs_review"):
            audit_flagged.append({"doc_id": key, "issues": combined_issues})

    review_queue = list(dict.fromkeys([*low_conf, *(m["doc_id"] for m in audit_flagged)]))
    return {
        "total_records": len(deduped),
        "ok": len(ok_rows),
        "failed": len(err_rows),
        "failed_files": [r.get("doc_id") or r.get("file") for r in err_rows[:20]],
        "group_distribution": dict(dist) if group_by else {},
        "low_confidence_count": len(low_conf),
        "low_confidence_files": low_conf[:20],
        "audit_flagged_count": len(audit_flagged),
        "audit_flagged_files": audit_flagged[:20],
        "review_queue_count": len(review_queue),
        "review_queue": review_queue[:20],
    }


def cmd_audit_coded(args):
    p = Path(args.coded)
    if not p.is_file():
        raise SystemExit(f"Coded JSONL file not found: {p}")
    rows = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
    print(json.dumps(summarize_coded_rows(rows, group_by=args.group_by), ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser(description="HASHI corpus-research helper CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("inspect-docx")
    p1.add_argument("--path", required=True)
    p1.add_argument("--out", default="")
    p1.set_defaults(func=cmd_inspect_docx)

    p2 = sub.add_parser("inspect-xlsx")
    p2.add_argument("--path", required=True)
    p2.add_argument("--sheet", default="")
    p2.add_argument("--sample", type=int, default=3)
    p2.set_defaults(func=cmd_inspect_xlsx)

    p3 = sub.add_parser("pdf-inventory")
    p3.add_argument("--dir", required=True)
    p3.add_argument("--out", default="")
    p3.add_argument("--limit", type=int, default=0)
    p3.set_defaults(func=cmd_pdf_inventory)

    p4 = sub.add_parser("pdf-extract")
    p4.add_argument("--dir", required=True)
    p4.add_argument("--out", required=True)
    p4.add_argument("--strip-refs", action="store_true")
    p4.add_argument("--limit", type=int, default=0)
    p4.set_defaults(func=cmd_pdf_extract)

    p5 = sub.add_parser("batch-code")
    p5.add_argument("--corpus", required=True)
    p5.add_argument("--system-prompt", required=True)
    p5.add_argument("--out", required=True)
    p5.add_argument("--endpoint", default=DEFAULT_LLM_URL)
    p5.add_argument("--model", default="qwen4-35b-a3b-q8-0")
    p5.add_argument("--limit", type=int, default=10)
    p5.add_argument("--max-chars", type=int, default=75000)
    p5.add_argument("--temperature", type=float, default=0.1)
    p5.set_defaults(func=cmd_batch_code)

    p6 = sub.add_parser("audit-coded")
    p6.add_argument("--coded", required=True)
    p6.add_argument("--group-by", default="")
    p6.set_defaults(func=cmd_audit_coded)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
