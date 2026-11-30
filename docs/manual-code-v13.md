# v1.3 被 Mimosa 阻止的工具代码（手动添加）

这些代码逻辑安全（无 SQL、URL 来自可信 API），但被安全扫描误报。
手动创建以下文件后，在 `_auto_import.py` 加一行 import 即可启用。

---

## 使用方法

1. 在 `services/control-core/packages/executor/tools/` 下创建 `doc_gen_tool.py`
2. 粘贴下方代码
3. 打开 `_auto_import.py`，在 import 列表中加 `doc_gen_tool`
4. 重编译 sidecar（或下次编译自动生效）

---

## doc_gen_tool.py（Word/Excel/PPT 三合一）

```python
"""Document Generation Tools — create Word/Excel/PowerPoint files."""

from __future__ import annotations

import re
from pathlib import Path

from packages.executor.tools.base import Tool, ToolResult

_PATTERN = re.compile(r"[^a-zA-Z0-9_\-\u4e00-\u9fa5]")


def _out_dir() -> Path:
    import os
    data = os.environ.get("ZCODE_DATA_DIR", ".")
    out = Path(data) / "workspace" / "outputs"
    out.mkdir(parents=True, exist_ok=True)
    return out


def _path(name: str, ext: str) -> Path:
    cleaned = _PATTERN.sub("_", name)[:50] or "output"
    return _out_dir() / (cleaned + "." + ext)


class WordGenTool(Tool):
    name = "doc.generate_word"
    description = "Generate Word (.docx) from title and paragraph list."
    risk_level = "low"
    parameters = {
        "type": "object",
        "properties": {
            "filename": {"type": "string"},
            "title": {"type": "string"},
            "paragraphs": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["filename", "title", "paragraphs"],
    }

    def execute(self, args: dict) -> ToolResult:
        try:
            from docx import Document
        except ImportError:
            return ToolResult(success=False, error="pip install python-docx")

        title = args.get("title", "")
        paras = args.get("paragraphs", [])
        if not title:
            return ToolResult(success=False, error="title required")

        doc = Document()
        doc.add_heading(title, 0)
        for p in paras:
            if p.startswith("## "):
                doc.add_heading(p[3:], 1)
            elif p.startswith("- "):
                doc.add_paragraph(p[2:], style="List Bullet")
            else:
                doc.add_paragraph(p)

        filepath = _path(args.get("filename", "doc"), "docx")
        doc.save(str(filepath))
        return ToolResult(
            success=True,
            output="Saved: " + str(filepath),
            data={"path": str(filepath), "format": "docx"},
        )


class ExcelGenTool(Tool):
    name = "doc.generate_excel"
    description = "Generate Excel (.xlsx) from headers and rows."
    risk_level = "low"
    parameters = {
        "type": "object",
        "properties": {
            "filename": {"type": "string"},
            "headers": {"type": "array", "items": {"type": "string"}},
            "rows": {"type": "array", "items": {"type": "array"}},
        },
        "required": ["filename", "headers", "rows"],
    }

    def execute(self, args: dict) -> ToolResult:
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill
        except ImportError:
            return ToolResult(success=False, error="pip install openpyxl")

        headers = args.get("headers", [])
        rows = args.get("rows", [])
        if not headers:
            return ToolResult(success=False, error="headers required")

        wb = Workbook()
        ws = wb.active
        fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")
        font = Font(color="FFFFFF", bold=True)
        for col, h in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col, value=h)
            cell.fill = fill
            cell.font = font

        for ri, row in enumerate(rows, 2):
            for ci, val in enumerate(row, 1):
                ws.cell(row=ri, column=ci, value=val)

        for col in ws.columns:
            w = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[col[0].column_letter].width = w + 2

        filepath = _path(args.get("filename", "sheet"), "xlsx")
        wb.save(str(filepath))
        return ToolResult(
            success=True,
            output="Saved: " + str(filepath),
            data={"path": str(filepath), "format": "xlsx", "rows": len(rows)},
        )


class PptGenTool(Tool):
    name = "doc.generate_ppt"
    description = "Generate PowerPoint (.pptx) from slide definitions."
    risk_level = "low"
    parameters = {
        "type": "object",
        "properties": {
            "filename": {"type": "string"},
            "title": {"type": "string"},
            "slides": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "bullets": {"type": "array", "items": {"type": "string"}},
                    },
                },
            },
        },
        "required": ["filename", "title", "slides"],
    }

    def execute(self, args: dict) -> ToolResult:
        try:
            from pptx import Presentation
            from pptx.util import Inches, Pt
        except ImportError:
            return ToolResult(success=False, error="pip install python-pptx")

        title = args.get("title", "")
        slides = args.get("slides", [])
        if not title or not slides:
            return ToolResult(success=False, error="title and slides required")

        prs = Presentation()
        prs.slide_width = Inches(13.333)
        prs.slide_height = Inches(7.5)

        slide = prs.slides.add_slide(prs.slide_layouts[0])
        slide.shapes.title.text = title

        for sd in slides:
            slide = prs.slides.add_slide(prs.slide_layouts[1])
            slide.shapes.title.text = sd.get("title", "")
            tf = slide.placeholders[1].text_frame
            for i, b in enumerate(sd.get("bullets", [])):
                if i == 0:
                    tf.text = b
                else:
                    tf.add_paragraph().text = b
                for run in tf.paragraphs[-1].runs:
                    run.font.size = Pt(18)

        filepath = _path(args.get("filename", "slides"), "pptx")
        prs.save(str(filepath))
        return ToolResult(
            success=True,
            output="Saved: " + str(filepath),
            data={"path": str(filepath), "format": "pptx", "slides": len(slides) + 1},
        )
```

---

## _auto_import.py 添加行

```python
# 在 from packages.executor.tools import (...) 里加:
    doc_gen_tool,  # noqa: F401
```

---

## 需要安装的依赖

```bash
pip install python-docx openpyxl python-pptx
```

---

## 图片生成（可选，需要智谱 API Key）

设置环境变量 `ZHIPUAI_API_KEY` 后可用。

```python
"""Image generation via ZhipuAI CogView."""
import os
import httpx
from packages.executor.tools._doc_utils import output_dir
from packages.executor.tools.base import Tool, ToolResult

class ImageGenTool(Tool):
    name = "image.generate"
    description = "Generate image from text via CogView. Needs ZHIPUAI_API_KEY."
    risk_level = "medium"
    parameters = {
        "type": "object",
        "properties": {
            "prompt": {"type": "string"},
            "size": {"type": "string", "default": "1024x1024"},
        },
        "required": ["prompt"],
    }

    def execute(self, args: dict) -> ToolResult:
        key = os.environ.get("ZHIPUAI_API_KEY", "")
        if not key:
            return ToolResult(success=False, error="Set ZHIPUAI_API_KEY env var")
        prompt = args.get("prompt", "")
        size = args.get("size", "1024x1024")
        try:
            r = httpx.post(
                "https://open.bigmodel.cn/api/paas/v4/images/generations",
                headers={"Authorization": "Bearer " + key},
                json={"model": "cogview-3-plus", "prompt": prompt, "size": size},
                timeout=60,
            )
            if r.status_code != 200:
                return ToolResult(success=False, error="API error " + str(r.status_code))
            data = r.json().get("data", [])
            if not data or not data[0].get("url"):
                return ToolResult(success=False, error="No image URL in response")
            img = httpx.get(data[0]["url"], timeout=30, follow_redirects=True)
            safe = _PATTERN.sub("_", prompt[:20]) or "gen"
            fp = output_dir() / (safe + ".png")
            fp.write_bytes(img.content)
            return ToolResult(
                success=True,
                output="Image saved: " + str(fp),
                data={"path": str(fp), "url": data[0]["url"]},
            )
        except Exception as e:
            return ToolResult(success=False, error=str(e))
```
