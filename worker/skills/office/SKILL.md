---
name: office
description: Read, create, edit and verify Word (.docx), Excel (.xlsx) and PowerPoint (.pptx) files. Use whenever a task involves one of these formats, as input or as a deliverable.
---

# Office documents

You cannot open these files directly: convert them to text, or run code against them. Never `cat` them.

## Reading

| Format | Quick look | Exact access |
|---|---|---|
| .docx | `pandoc -t markdown --wrap=none f.docx` | `python-docx` |
| .pptx | `pandoc -t plain f.pptx` (text only; no layout) | `python-pptx` (`slide.shapes`, `.notes_slide`) |
| .xlsx | `python3 -c "import pandas as pd; [print(n, d.head(20).to_string()) for n, d in pd.read_excel('f.xlsx', sheet_name=None).items()]"` | `openpyxl` (formulas: default; cached values: `data_only=True`) |
| any | `soffice --headless --convert-to pdf f.ext`, then `pdftotext -layout f.pdf -` | |

For large files read an outline first (headings, sheet names and dimensions, slide titles), then only the part you need.
If the `office` MCP tools are available (`office_inspect`, `office_read`), they do this in one call.

## Creating new files

- Report or letter (.docx): write Markdown, then `pandoc in.md -o out.docx` (add `--reference-doc=ref.docx` to control styles).
  Use `python-docx` when you need exact layout, tables with styling, headers/footers or images.
- Spreadsheet (.xlsx): `openpyxl`. Put raw data and inputs in cells and compute with real formulas (`=SUM(B2:B9)`), not
  hard-coded results. Set column widths, number formats and a frozen header row. Charts: `openpyxl.chart`.
- Presentation (.pptx): `python-pptx` (blank `Presentation()`, layouts 0-6), or `pptxgenjs` from node
  (`require('pptxgenjs')`) for nicer output. One idea per slide, max ~6 bullets, a title on every slide, 16:9.
  Put detail in the speaker notes, not on the slide.

## Editing existing files

- Change the file in place with the library for its format and keep everything you do not touch (styles, headers, comments).
- Prefer `office_patch` with `mode: "dry_run"` first when the MCP tools exist.
- python-docx: edit `run.text` rather than `paragraph.text` when the paragraph has mixed formatting, or you lose it.
- Tracked changes, comments and signature blocks are not preserved reliably by programmatic edits: say so in your
  artifact when the input has them, and do not silently strip them.
- Never overwrite an uploaded input file; write the result under a new name in the deliverables folder.

## Pitfalls

- docx: python-docx default page size is Letter; set `section.page_width/height` for A4. Table cell shading needs XML (`w:shd`, fill colour, val `clear`; `solid` renders black).
- xlsx: openpyxl does not calculate formulas. Run the check below, which recalculates in LibreOffice and reports `#REF!`, `#DIV/0!` etc.
  If you need cached values in the delivered file, convert it: `soffice --headless --convert-to xlsx --outdir out/ f.xlsx`.
- pptx: python-pptx cannot render; text that overflows a box will not be reported by it. Keep titles under ~60 characters and bodies short.
- Do not edit .docx/.xlsx/.pptx XML with `xml.etree` (it rewrites namespace prefixes and corrupts the file); use `lxml` or the libraries.
- Legacy .doc/.xls/.ppt: convert first (`soffice --headless --convert-to docx|xlsx|pptx`).

## Verify before you finish (required for every delivered file)

```
python3 ~/.qwen/skills/office/scripts/check.py .factory/out/deliverables/*
```

It reopens each file, prints its structure (headings, sheets and formula counts, slide titles), recalculates spreadsheets,
flags empty documents, placeholder text, formula errors and shapes outside the slide, and confirms LibreOffice can render
the file. Fix every `PROBLEM` line and re-run until it prints `OK`. Add `--png DIR` to also write page images.
The check cannot judge visual quality; compare the printed structure against the brief.
