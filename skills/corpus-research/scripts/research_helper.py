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
    r"(?im)^\s*(?:\d+(?:\.\d+)*\s+)?(references|bibliography|works\s+cited)\s*$"
)


def strip_references(text: str) -> tuple[str, bool]:
    """Strip trailing References section only if it appears in the second half of the paper."""
    matches = list(_REF_HEADING_RE.finditer(text))
    if not matches:
        return text, False
    pos = matches[-1].start()
    if pos > len(text) * 0.55:
        return text[:pos].rstrip() + "\n\n[References stripped for coding]", True
    return text, False


def cmd_inspect_docx(args):
    import docx
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    p = Path(args.path)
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
        out_p.write_text(md, encoding="utf-8")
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
    root = Path(args.dir)
    pdfs = sorted(root.rglob("*.pdf"))
    if args.limit and args.limit > 0:
        pdfs = pdfs[:args.limit]

    items = []
    scanned = []
    errors = []
    total_pages = 0
    total_chars = 0

    for pdf in pdfs:
        pages, err = _read_pdf_pages(pdf)
        if err:
            errors.append({"file": pdf.name, "error": err})
            continue
        n_pages = len(pages)
        n_chars = sum(len(x) for x in pages)
        avg_chars = (n_chars / n_pages) if n_pages else 0
        is_scan = (n_pages > 0 and avg_chars < 200) or n_chars < 500
        if is_scan:
            scanned.append(pdf.name)
        total_pages += n_pages
        total_chars += n_chars
        first_snippet = re.sub(r"\s+", " ", pages[0])[:240] if pages else ""
        items.append({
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
        out_p.write_text(
            json.dumps({"summary": summary, "errors": errors, "items": items}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        summary["inventory_file"] = str(out_p)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def cmd_pdf_extract(args):
    root = Path(args.dir)
    out_p = Path(args.out)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    done_files = set()
    if out_p.exists():
        for line in out_p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    done_files.add(json.loads(line).get("file"))
                except Exception:
                    pass

    pdfs = sorted(root.rglob("*.pdf"))
    if args.limit and args.limit > 0:
        pdfs = pdfs[:args.limit]

    extracted = 0
    skipped = 0
    failed = 0
    with out_p.open("a", encoding="utf-8") as fh:
        for pdf in pdfs:
            if pdf.name in done_files:
                skipped += 1
                continue
            pages, err = _read_pdf_pages(pdf)
            if err:
                failed += 1
                rec = {"file": pdf.name, "path": str(pdf), "error": err, "pages": 0, "text": ""}
            else:
                joined = "\n\n".join(f"[p.{i}] {txt}" for i, txt in enumerate(pages, 1) if txt)
                stripped = False
                if args.strip_refs:
                    joined, stripped = strip_references(joined)
                rec = {
                    "file": pdf.name,
                    "path": str(pdf),
                    "pages": len(pages),
                    "chars": len(joined),
                    "est_tokens": len(joined) // 4,
                    "refs_stripped": stripped,
                    "text": joined,
                }
                extracted += 1
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()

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
    prompt_text = Path(args.system_prompt).read_text(encoding="utf-8")
    out_p = Path(args.out)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    done = set()
    if out_p.exists():
        for line in out_p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    obj = json.loads(line)
                    if obj.get("ok"):
                        done.add(obj.get("file"))
                except Exception:
                    pass

    processed = 0
    succeeded = 0
    failed = 0
    t0 = time.time()

    with out_p.open("a", encoding="utf-8") as fh:
        for line in corpus_p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            fname = rec.get("file")
            if fname in done:
                continue
            if args.limit and processed >= args.limit:
                break
            text = rec.get("text") or ""
            if not text.strip():
                out_rec = {"file": fname, "ok": False, "error": "empty_text_or_scanned_pdf"}
                fh.write(json.dumps(out_rec, ensure_ascii=False) + "\n")
                fh.flush()
                failed += 1
                processed += 1
                continue

            truncated = False
            if len(text) > args.max_chars:
                head = int(args.max_chars * 0.75)
                tail = args.max_chars - head
                text = text[:head] + "\n\n[... middle truncated due to length limit ...]\n\n" + text[-tail:]
                truncated = True

            user_msg = f"FILE: {fname}\nPAGES: {rec.get('pages')}\n\n{text}"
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
                out_rec = {
                    "file": fname,
                    "ok": True,
                    "truncated": truncated,
                    "model": args.model,
                    "coding": result_obj,
                }
                succeeded += 1
            else:
                out_rec = {"file": fname, "ok": False, "error": last_err}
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
        "already_done": len(done),
        "elapsed_s": round(time.time() - t0, 1),
    }, ensure_ascii=False, indent=2))


def summarize_coded_rows(rows: list[dict], group_by: str = "") -> dict:
    ok_rows = [r for r in rows if r.get("ok")]
    err_rows = [r for r in rows if not r.get("ok")]
    dist = Counter()
    low_conf = []
    for r in ok_rows:
        c = r.get("coding") or {}
        if group_by:
            dist[str(c.get(group_by, "<missing>"))] += 1
        conf = str(c.get("confidence", "")).lower()
        if conf in ("low", "uncertain") or c.get("uncertain") is True:
            low_conf.append(r.get("file"))
    return {
        "total_records": len(rows),
        "ok": len(ok_rows),
        "failed": len(err_rows),
        "failed_files": [r.get("file") for r in err_rows[:20]],
        "group_distribution": dict(dist) if group_by else {},
        "low_confidence_count": len(low_conf),
        "low_confidence_files": low_conf[:20],
    }


def cmd_audit_coded(args):
    p = Path(args.coded)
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
