"""Structural check of docx/xlsx/pptx files: reopen, summarise, flag problems, and prove LibreOffice can render them.

usage: check.py [--png DIR] FILE...      exit 1 when any file has a problem
"""
import glob
import os
import subprocess
import sys
import tempfile

ERRORS = ("#REF!", "#DIV/0!", "#NAME?", "#VALUE!", "#N/A", "#NULL!", "#NUM!")


def docx(path):
    from docx import Document
    d = Document(path)
    paras = [p for p in d.paragraphs if p.text.strip()]
    heads = [p.text.strip() for p in paras if p.style.name.lower().startswith(("heading", "title"))]
    print(f"  {len(paras)} paragraphs, {len(d.tables)} tables, {len(d.inline_shapes)} images, {len(heads)} headings")
    for h in heads[:15]:
        print(f"    # {h[:80]}")
    problems = [] if paras or d.tables else ["document has no text"]
    for p in paras:
        if "lorem ipsum" in p.text.lower() or "TODO" in p.text or "[placeholder" in p.text.lower():
            problems.append(f"placeholder text: {p.text[:60]!r}")
    return problems


def xlsx(path):
    import openpyxl
    wb = openpyxl.load_workbook(path)
    problems = []
    with tempfile.TemporaryDirectory() as tmp:  # recalculate in LibreOffice so formulas carry cached values
        subprocess.run(["soffice", "--headless", "--convert-to", "xlsx", "--outdir", tmp, path], capture_output=True, timeout=180)
        calc = os.path.join(tmp, os.path.basename(path))
        values = openpyxl.load_workbook(calc, data_only=True) if os.path.exists(calc) else None
    for ws in wb.worksheets:
        formulas = sum(1 for row in ws.iter_rows() for c in row if isinstance(c.value, str) and c.value.startswith("="))
        print(f"  sheet {ws.title!r}: {ws.max_row} rows x {ws.max_column} cols, {formulas} formulas, {len(ws._charts)} charts")
        if values:
            for row in values[ws.title].iter_rows():
                for c in row:
                    if isinstance(c.value, str) and c.value in ERRORS:
                        problems.append(f"{ws.title}!{c.coordinate} evaluates to {c.value}")
        if ws.max_row <= 1 and ws.max_column <= 1 and ws["A1"].value is None:
            problems.append(f"sheet {ws.title!r} is empty")
    if values is None:
        problems.append("LibreOffice could not recalculate the workbook")
    return problems[:20]


def pptx(path):
    from pptx import Presentation
    prs = Presentation(path)
    w, h = prs.slide_width, prs.slide_height
    problems = []
    print(f"  {len(prs.slides)} slides")
    for i, s in enumerate(prs.slides, 1):
        texts = [sh.text_frame.text.strip() for sh in s.shapes if sh.has_text_frame and sh.text_frame.text.strip()]
        title = texts[0].splitlines()[0][:70] if texts else "(no text)"
        print(f"    {i}. {title}  [{len(s.shapes)} shapes]")
        if not texts and not any(sh.shape_type == 13 for sh in s.shapes):
            problems.append(f"slide {i} has no text or picture")
        for sh in s.shapes:
            if None not in (sh.left, sh.top, sh.width, sh.height) and (sh.left < 0 or sh.top < 0 or sh.left + sh.width > w or sh.top + sh.height > h):
                problems.append(f"slide {i}: shape {sh.name!r} extends past the slide edge")
    return problems[:20]


def render(path, png_dir):
    """LibreOffice -> PDF proves the file opens; optionally write one PNG per page for visual review."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["soffice", "--headless", "--convert-to", "pdf", "--outdir", tmp, path], capture_output=True, timeout=300)
        pdf = os.path.join(tmp, os.path.splitext(os.path.basename(path))[0] + ".pdf")
        if not os.path.exists(pdf):
            return ["LibreOffice failed to render the file"]
        info = subprocess.run(["pdfinfo", pdf], capture_output=True, text=True).stdout
        pages = next((l.split()[-1] for l in info.splitlines() if l.startswith("Pages:")), "?")
        print(f"  renders to {pages} pdf pages")
        if png_dir:
            os.makedirs(png_dir, exist_ok=True)
            stem = os.path.join(png_dir, os.path.splitext(os.path.basename(path))[0])
            subprocess.run(["pdftoppm", "-png", "-r", "60", pdf, stem], capture_output=True, timeout=300)
            print(f"  png previews: {stem}-*.png")
    return []


def main(argv):
    png_dir = None
    if argv[:1] == ["--png"]:
        png_dir, argv = argv[1], argv[2:]
    files = [f for a in argv for f in (glob.glob(a) or [a])]
    if not files:
        sys.exit(__doc__)
    bad = 0
    for path in files:
        print(path)
        kind = os.path.splitext(path)[1].lower()
        check = {".docx": docx, ".xlsx": xlsx, ".xlsm": xlsx, ".pptx": pptx}.get(kind)
        if not check:
            print("  skipped (not docx/xlsx/pptx)")
            continue
        try:
            problems = check(path) + render(path, png_dir)
        except Exception as e:  # noqa: BLE001  a file that cannot be reopened is the finding
            problems = [f"cannot be opened: {type(e).__name__}: {e}"]
        for p in problems:
            print(f"  PROBLEM: {p}")
        bad += bool(problems)
    print("OK" if not bad else f"{bad} file(s) with problems")
    sys.exit(1 if bad else 0)


main(sys.argv[1:])
