---
name: corpus-research
description: Use when analyzing, coding, extracting, or auditing large collections of PDFs (5+ files or >5 MB), academic systematic literature reviews (SLRs), interview transcripts, or regulatory/compliance document corpora—especially on local/small models to prevent context window overflow.
---

# Corpus Research — small-model anti-overflow guide

Use this skill whenever a task involves bulk PDF/Word/Excel literature analysis,
systematic literature review (SLR) coding, interview coding, or multi-document
compliance review.

## Hard guardrails (always enforce)

1. **Anti-overflow threshold**: When a folder contains **5+ PDFs or >5 MB total**,
   never read full PDF texts directly into the chat context. Always switch to
   isolated per-document batch processing (Map-Reduce).
2. **Pilot before full run**: For any bulk coding task, always run a small pilot
   first (`--limit 5` or `--limit 10`), run `audit-coded`, and report sample
   results, edge cases, and ambiguities to the user for calibration before
   running the full corpus.
3. **Auditability and blind independence**:
   - In blind re-coding protocols, never consult legacy classifications or old
     notes.
   - Require every coded record to include a **verbatim source excerpt**,
     **page locator (`[p.X]`)**, and **confidence level**.
4. **Never overwrite source files**: Always write extracted corpora, JSONL
   results, and populated Excel workbooks to new output copies.

## Helper CLI (`scripts/research_helper.py`)

Run with `uv run` (PEP 723 inline metadata handles `pypdf`, `fonttools`,
`python-docx`, and `openpyxl` automatically without touching HASHI's runtime
venv), or with any Python environment that has those packages installed:

```text
uv run <skill_dir>/scripts/research_helper.py <command> ...
```

### 6 commands (compact JSON stdout, resumable)

1. **Inspect Word codebook/instrument (preserves all tables in order)**:
   `uv run <skill_dir>/scripts/research_helper.py inspect-docx --path "<file.docx>" --out instrument.md`
2. **Inspect Excel workbook structure, header row, columns, and sample rows**:
   `uv run <skill_dir>/scripts/research_helper.py inspect-xlsx --path "<file.xlsx>" [--sheet "<name>"] --sample 3`
3. **Inventory PDF corpus (counts pages/tokens and flags scanned/image-only PDFs)**:
   `uv run <skill_dir>/scripts/research_helper.py pdf-inventory --dir "<pdf_folder>" --out inventory.json`
4. **Extract page-marked text corpus once for reuse (`[p.1]`, `[p.2]`, optional `--strip-refs`)**:
   `uv run <skill_dir>/scripts/research_helper.py pdf-extract --dir "<pdf_folder>" --out corpus.jsonl --strip-refs`
5. **Isolated per-document stateless LLM coding (context resets to zero every document, JSONL resumable)**:
   `uv run <skill_dir>/scripts/research_helper.py batch-code --corpus corpus.jsonl --system-prompt rule.md --out coded.jsonl --model qwen4-35b-a3b-q8-0 --limit 10`
   *(Override OpenAI-compatible endpoint via `--endpoint` or `HASHI_CORPUS_LLM_URL`; defaults to local HLI `http://127.0.0.1:13100/v1/chat/completions`.)*
6. **Audit coded JSONL (completion counts, category distribution, failed & low-confidence review queue)**:
   `uv run <skill_dir>/scripts/research_helper.py audit-coded --coded coded.jsonl [--group-by <field>]`
