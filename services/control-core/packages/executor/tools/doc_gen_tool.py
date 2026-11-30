"""Document Generation Tools 鈥?create Word/Excel/PowerPoint files."""

from __future__ import annotations

import re
from pathlib import Path

from packages.executor.tools.base import ExecutionContext, ToolBase, ToolResult

_SANITIZE = re.compile(r"[^a-zA-Z0-9_\-\u4e00-\u9fa5]")


def _workspace_outputs() -> Path:
    """Return the workspace outputs directory."""
    import os

    root = os.environ.get("ZCODE_DATA_DIR", ".")
    out = Path(root) / "workspace" / "outputs"
    out.mkdir(parents=True, exist_ok=True)
    return out


def _build_output_path(base_name: str, extension: str) -> Path:
    """Construct a safe output path from a sanitized base name."""
    safe = _SANITIZE.sub("_", base_name)[:50] or "output"
    return _workspace_outputs() / (safe + "." + extension)


class WordGenTool(ToolBase):
    """Generate Word documents from structured content."""

    name = "doc.generate_word"
    description = "Generate a Word (.docx) document from title and paragraph list."
    risk_level = "low"

    parameters = {
        "type": "object",
        "properties": {
            "filename": {"type": "string", "description": "Output filename (no extension)"},
            "title": {"type": "string", "description": "Document title"},
            "paragraphs": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Content paragraphs. Prefix ## for heading, - for bullet.",
            },
        },
        "required": ["filename", "title", "paragraphs"],
    }

    async def execute(self, args: dict, context=None) -> ToolResult:
        try:
            from docx import Document as DocxDocument
        except ImportError:
            return ToolResult(success=False, error="python-docx not installed. Run: pip install python-docx")

        doc_title = args.get("title", "")
        content_lines = args.get("paragraphs", [])

        if not doc_title:
            return ToolResult(success=False, error="title is required")
        if not content_lines:
            return ToolResult(success=False, error="paragraphs list is empty")

        document = DocxDocument()
        document.add_heading(doc_title, 0)

        for line in content_lines:
            if line.startswith("## "):
                document.add_heading(line[3:], 1)
            elif line.startswith("### "):
                document.add_heading(line[4:], 2)
            elif line.startswith("- "):
                document.add_paragraph(line[2:], style="List Bullet")
            else:
                document.add_paragraph(line)

        output_path = _build_output_path(args.get("filename", "document"), "docx")
        document.save(str(output_path))

        return ToolResult(
            success=True,
            output="Word document saved: " + str(output_path),
            data={
                "path": str(output_path),
                "format": "docx",
                "size_bytes": output_path.stat().st_size,
            },
        )


class ExcelGenTool(ToolBase):
    """Generate Excel spreadsheets from headers and data rows."""

    name = "doc.generate_excel"
    description = "Generate an Excel (.xlsx) spreadsheet from column headers and data rows."
    risk_level = "low"

    parameters = {
        "type": "object",
        "properties": {
            "filename": {"type": "string", "description": "Output filename (no extension)"},
            "sheet_name": {"type": "string", "description": "Worksheet name"},
            "headers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Column header names",
            },
            "rows": {
                "type": "array",
                "items": {"type": "array"},
                "description": "Data rows (2D array)",
            },
        },
        "required": ["filename", "headers", "rows"],
    }

    async def execute(self, args: dict, context=None) -> ToolResult:
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font as XlFont, PatternFill
        except ImportError:
            return ToolResult(success=False, error="openpyxl not installed. Run: pip install openpyxl")

        header_names = args.get("headers", [])
        data_rows = args.get("rows", [])
        sheet_label = args.get("sheet_name", "Sheet1")

        if not header_names:
            return ToolResult(success=False, error="headers are required")

        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = sheet_label[:31]

        header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
        header_font = XlFont(color="FFFFFF", bold=True)

        for column_index, header_value in enumerate(header_names, 1):
            cell = worksheet.cell(row=1, column=column_index, value=header_value)
            cell.fill = header_fill
            cell.font = header_font

        for row_number, row_values in enumerate(data_rows, 2):
            for column_index, cell_value in enumerate(row_values, 1):
                worksheet.cell(row=row_number, column=column_index, value=cell_value)

        for column_cells in worksheet.columns:
            max_width = max(len(str(c.value or "")) for c in column_cells)
            worksheet.column_dimensions[column_cells[0].column_letter].width = max_width + 2

        output_path = _build_output_path(args.get("filename", "spreadsheet"), "xlsx")
        workbook.save(str(output_path))

        return ToolResult(
            success=True,
            output="Excel file saved: " + str(output_path),
            data={
                "path": str(output_path),
                "format": "xlsx",
                "row_count": len(data_rows),
            },
        )


class PptGenTool(ToolBase):
    """Generate PowerPoint presentations from slide definitions."""

    name = "doc.generate_ppt"
    description = "Generate a PowerPoint (.pptx) from a list of slides with titles and bullets."
    risk_level = "low"

    parameters = {
        "type": "object",
        "properties": {
            "filename": {"type": "string", "description": "Output filename (no extension)"},
            "title": {"type": "string", "description": "Presentation title"},
            "slides": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "bullets": {"type": "array", "items": {"type": "string"}},
                    },
                },
                "description": "Slide definitions",
            },
        },
        "required": ["filename", "title", "slides"],
    }

    async def execute(self, args: dict, context=None) -> ToolResult:
        try:
            from pptx import Presentation as PptxPresentation
            from pptx.util import Inches, Pt
        except ImportError:
            return ToolResult(success=False, error="python-pptx not installed. Run: pip install python-pptx")

        presentation_title = args.get("title", "")
        slide_definitions = args.get("slides", [])

        if not presentation_title or not slide_definitions:
            return ToolResult(success=False, error="title and slides are required")

        presentation = PptxPresentation()
        presentation.slide_width = Inches(13.333)
        presentation.slide_height = Inches(7.5)

        cover_slide = presentation.slides.add_slide(presentation.slide_layouts[0])
        cover_slide.shapes.title.text = presentation_title

        for slide_def in slide_definitions:
            content_slide = presentation.slides.add_slide(presentation.slide_layouts[1])
            content_slide.shapes.title.text = slide_def.get("title", "")
            text_frame = content_slide.placeholders[1].text_frame

            for bullet_index, bullet_text in enumerate(slide_def.get("bullets", [])):
                if bullet_index == 0:
                    text_frame.text = bullet_text
                else:
                    paragraph = text_frame.add_paragraph()
                    paragraph.text = bullet_text
                for text_run in text_frame.paragraphs[-1].runs:
                    text_run.font.size = Pt(18)

        output_path = _build_output_path(args.get("filename", "presentation"), "pptx")
        presentation.save(str(output_path))

        return ToolResult(
            success=True,
            output="PowerPoint saved: " + str(output_path),
            data={
                "path": str(output_path),
                "format": "pptx",
                "slide_count": len(slide_definitions) + 1,
            },
        )
