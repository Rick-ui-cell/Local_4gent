"""Microsoft Office automation via COM. Requires Windows + Office installed + pywin32
(`pip install pywin32`). Every function fails loudly with ERROR: ... if Office/COM
isn't available — never fake an Office file by writing plain text with a .docx/.xlsx name.
"""
import os
import json

try:
    import win32com.client as win32
    _OFFICE_OK = True
except ImportError:
    _OFFICE_OK = False


def _require_office():
    if not _OFFICE_OK:
        raise RuntimeError("pywin32 not installed — run: pip install pywin32")


# ── Word ──────────────────────────────────────────────────────────────────

def word_write_document(path, content, title=""):
    """Create a Word document: optional bold title, then content with one paragraph
    per newline-separated line. Saves and closes. Returns the real saved path."""
    try:
        _require_office()
        word = win32.gencache.EnsureDispatch("Word.Application")
        word.Visible = False
        doc = word.Documents.Add()
        if title:
            p = doc.Content.Paragraphs.Add()
            p.Range.Text = title + "\n"
            p.Range.Font.Bold = True
            p.Range.Font.Size = 16
        for line in content.split("\n"):
            doc.Content.InsertAfter(line + "\n")
        path = os.path.abspath(path)
        doc.SaveAs(path)
        doc.Close()
        word.Quit()
        return f"SUCCESS: saved Word doc to {path}"
    except Exception as e:
        return f"ERROR writing Word doc: {e}"


# ── Excel ─────────────────────────────────────────────────────────────────

def excel_write_sheet(path, rows_json, sheet_name="Sheet1"):
    """Write tabular data to a new .xlsx and save. rows_json is a JSON-encoded
    list of rows, each a list of cell values, e.g. '[["Name","Age"],["Nova",1]]'."""
    try:
        _require_office()
        rows = json.loads(rows_json)
        excel = win32.gencache.EnsureDispatch("Excel.Application")
        excel.Visible = False
        wb = excel.Workbooks.Add()
        ws = wb.Worksheets(1)
        ws.Name = sheet_name
        for r, row in enumerate(rows, start=1):
            for c, val in enumerate(row, start=1):
                ws.Cells(r, c).Value = val
        path = os.path.abspath(path)
        wb.SaveAs(path)
        wb.Close()
        excel.Quit()
        return f"SUCCESS: saved Excel file to {path}"
    except Exception as e:
        return f"ERROR writing Excel file: {e}"


def excel_read_range(path, cell_range="A1:Z50", sheet_name=""):
    """Read a cell range (e.g. 'A1:D20') from an existing Excel file, read-only."""
    try:
        _require_office()
        excel = win32.gencache.EnsureDispatch("Excel.Application")
        excel.Visible = False
        wb = excel.Workbooks.Open(os.path.abspath(path), ReadOnly=True)
        ws = wb.Worksheets(sheet_name) if sheet_name else wb.Worksheets(1)
        data = ws.Range(cell_range).Value
        wb.Close(False)
        excel.Quit()
        rows = data if isinstance(data, tuple) else ((data,),)
        return "\n".join("\t".join("" if v is None else str(v) for v in row) for row in rows)
    except Exception as e:
        return f"ERROR reading Excel file: {e}"


# ── PowerPoint ────────────────────────────────────────────────────────────

def powerpoint_create(path, slides_json):
    """Create a .pptx. slides_json is a JSON-encoded list of {"title":..,"content":..}."""
    try:
        _require_office()
        slides = json.loads(slides_json)
        ppt = win32.gencache.EnsureDispatch("PowerPoint.Application")
        pres = ppt.Presentations.Add()
        for s in slides:
            slide = pres.Slides.Add(pres.Slides.Count + 1, 1)  # ppLayoutText
            slide.Shapes.Title.TextFrame.TextRange.Text = s.get("title", "")
            if len(slide.Shapes) > 1:
                slide.Shapes[2].TextFrame.TextRange.Text = s.get("content", "")
        path = os.path.abspath(path)
        pres.SaveAs(path)
        pres.Close()
        ppt.Quit()
        return f"SUCCESS: saved presentation to {path}"
    except Exception as e:
        return f"ERROR creating presentation: {e}"


# ── Outlook ───────────────────────────────────────────────────────────────

def outlook_send_email(to, subject, body, cc=""):
    """Send an email via the user's signed-in Outlook desktop account. Risky."""
    try:
        _require_office()
        outlook = win32.gencache.EnsureDispatch("Outlook.Application")
        mail = outlook.CreateItem(0)  # olMailItem
        mail.To = to
        if cc:
            mail.CC = cc
        mail.Subject = subject
        mail.Body = body
        mail.Send()
        return f"SUCCESS: email sent to {to}"
    except Exception as e:
        return f"ERROR sending email: {e}"


# ── Schemas + Registry ────────────────────────────────────────────────────

TOOL_SCHEMAS = [
    {"type": "function", "function": {"name": "word_write_document", "description": "Create a Word document (optional bold title + content, one paragraph per line) and save it. Requires Word installed.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}, "title": {"type": "string"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "excel_write_sheet", "description": "Write tabular data to a new Excel file and save. rows_json is a JSON-encoded list of rows (each a list of cell values).", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "rows_json": {"type": "string"}, "sheet_name": {"type": "string"}}, "required": ["path", "rows_json"]}}},
    {"type": "function", "function": {"name": "excel_read_range", "description": "Read a cell range (e.g. 'A1:D20') from an existing Excel file.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "cell_range": {"type": "string"}, "sheet_name": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "powerpoint_create", "description": "Create a .pptx from slides_json, a JSON-encoded list of {title, content} objects, and save.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "slides_json": {"type": "string"}}, "required": ["path", "slides_json"]}}},
    {"type": "function", "function": {"name": "outlook_send_email", "description": "Send an email through the user's Outlook desktop account. Risky.", "parameters": {"type": "object", "properties": {"to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}, "cc": {"type": "string"}}, "required": ["to", "subject", "body"]}}},
]

FUNCTIONS = {
    "word_write_document": word_write_document,
    "excel_write_sheet": excel_write_sheet,
    "excel_read_range": excel_read_range,
    "powerpoint_create": powerpoint_create,
    "outlook_send_email": outlook_send_email,
}
