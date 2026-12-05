"""Success paths of the five tools that used to build ``ToolResult(data=...)``.

``ToolResult`` has no ``data`` field, so each of those ``return`` statements
raised ``TypeError`` *after* the file had been written: ``doc.generate_*`` let
the exception escape, while ``file.export`` and ``image.generate`` swallowed it
into a ``success=False`` result.  Every test here runs the real success branch
up to ``return ToolResult(...)`` and pins what the caller gets back.

python-docx / openpyxl / python-pptx are not installed in the dev venv and must
not be: their modules are replaced by stubs whose ``save()`` writes a real file,
because the Word branch stats the file afterwards.  Outputs land under a temp
``ZCODE_DATA_DIR``; the image test fakes both HTTP legs, so there is no network
call and no real key involved.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from packages.executor.tools import _doc_utils, image_gen_tool
from packages.executor.tools.doc_gen_tool import ExcelGenTool, PptGenTool, WordGenTool
from packages.executor.tools.file_export_tool import FileExportTool
from packages.executor.tools.image_gen_tool import ImageGenTool

DOCX_BYTES = b"docx-bytes"
XLSX_BYTES = b"xlsx-bytes"
PPTX_BYTES = b"pptx-bytes"
PNG_BYTES = b"png-bytes"
IMAGE_URL = "https://8.8.8.8/out.png"  # IP literal only: no DNS, no outside world


def _writes(payload: bytes):
    """A ``save(path)`` stand-in: write a real file, like the real library does."""
    return lambda path: Path(path).write_bytes(payload)


@pytest.fixture
def fake_docx(monkeypatch):
    """Stub ``docx``; ``Document().save()`` writes ``DOCX_BYTES``."""
    module = MagicMock()
    module.Document.return_value.save.side_effect = _writes(DOCX_BYTES)
    monkeypatch.setitem(sys.modules, "docx", module)


@pytest.fixture
def fake_openpyxl(monkeypatch):
    """Stub ``openpyxl`` and ``openpyxl.styles``; ``Workbook().save()`` writes a file."""
    module = MagicMock()
    module.Workbook.return_value.save.side_effect = _writes(XLSX_BYTES)
    monkeypatch.setitem(sys.modules, "openpyxl", module)
    monkeypatch.setitem(sys.modules, "openpyxl.styles", MagicMock())


@pytest.fixture
def fake_pptx(monkeypatch):
    """Stub ``pptx`` and ``pptx.util``; ``Presentation().save()`` writes a file."""
    module = MagicMock()
    module.Presentation.return_value.save.side_effect = _writes(PPTX_BYTES)
    monkeypatch.setitem(sys.modules, "pptx", module)
    monkeypatch.setitem(sys.modules, "pptx.util", MagicMock())


@pytest.fixture
def outputs_dir(tmp_path, monkeypatch):
    # ZCODE_DATA_DIR decides where generated files land.  Point it at the temp
    # dir so nothing is written into the repo's workspace/outputs.
    monkeypatch.setenv("ZCODE_DATA_DIR", str(tmp_path))
    return tmp_path / "workspace" / "outputs"


class TestDocGenSuccessPaths:
    """doc.generate_word / doc.generate_excel / doc.generate_ppt."""

    @pytest.mark.asyncio
    async def test_word_document_reaches_success(self, outputs_dir, fake_docx):
        result = await WordGenTool().execute(
            {"filename": "report", "title": "Quarterly", "paragraphs": ["## Heading", "- item"]},
            None,
        )

        assert result.success is True, result.error
        assert result.error is None
        expected = outputs_dir / "report.docx"
        assert result.artifacts == [str(expected)]
        assert isinstance(result.output, str)
        assert result.output.startswith("Word document saved: ")
        assert str(expected) in result.output
        assert f"({len(DOCX_BYTES)} bytes)" in result.output

    @pytest.mark.asyncio
    async def test_excel_file_reaches_success(self, outputs_dir, fake_openpyxl):
        rows = [["a", 1], ["b", 2]]

        result = await ExcelGenTool().execute(
            {"filename": "sheet", "headers": ["name", "n"], "rows": rows}, None
        )

        assert result.success is True, result.error
        assert result.error is None
        expected = outputs_dir / "sheet.xlsx"
        assert result.artifacts == [str(expected)]
        assert isinstance(result.output, str)
        assert result.output.startswith("Excel file saved: ")
        assert str(expected) in result.output
        assert f"({len(rows)} rows)" in result.output

    @pytest.mark.asyncio
    async def test_powerpoint_reaches_success(self, outputs_dir, fake_pptx):
        slides = [{"title": "A", "bullets": ["x"]}, {"title": "B", "bullets": []}]

        result = await PptGenTool().execute(
            {"filename": "deck", "title": "Deck", "slides": slides}, None
        )

        assert result.success is True, result.error
        assert result.error is None
        expected = outputs_dir / "deck.pptx"
        assert result.artifacts == [str(expected)]
        assert isinstance(result.output, str)
        assert result.output.startswith("PowerPoint saved: ")
        assert str(expected) in result.output
        # 2 content slides + the cover slide
        assert f"({len(slides) + 1} slides)" in result.output


class TestFileExportSuccessPath:
    @pytest.mark.asyncio
    async def test_file_export_reaches_success(self, tmp_path):
        src = tmp_path / "sandbox" / "note.txt"
        src.parent.mkdir()
        payload = b"hello\n"
        src.write_bytes(payload)
        dest_dir = tmp_path / "desktop"  # absent on purpose: the tool creates it

        result = await FileExportTool().execute(
            {"source_path": str(src), "dest_dir": str(dest_dir)}, None
        )

        assert result.success is True, result.error
        assert result.error is None
        expected = dest_dir / "note.txt"
        assert result.artifacts == [str(expected)]
        assert isinstance(result.output, str)
        assert result.output.startswith("File exported to: ")
        assert str(expected) in result.output
        assert expected.read_bytes() == payload
        assert f"({len(payload)} bytes)" in result.output


class TestImageGenSuccessPath:
    @pytest.mark.asyncio
    async def test_image_generate_reaches_success(self, monkeypatch, outputs_dir):
        monkeypatch.setenv("ZHIPUAI_API_KEY", "test-key")
        monkeypatch.setattr(
            httpx,
            "post",
            lambda *args, **kwargs: httpx.Response(200, json={"data": [{"url": IMAGE_URL}]}),
        )
        monkeypatch.setattr(
            image_gen_tool,
            "get_guarded",
            lambda *args, **kwargs: httpx.Response(200, content=PNG_BYTES),
        )

        result = await ImageGenTool().execute({"prompt": "a cat"}, None)

        assert result.success is True, result.error
        assert result.error is None
        expected = outputs_dir / "a_cat.png"
        assert result.artifacts == [str(expected)]
        assert isinstance(result.output, str)
        assert result.output.startswith("Image saved: ")
        assert str(expected) in result.output
        assert expected.read_bytes() == PNG_BYTES
        # default size, since no ``size`` was passed
        assert f"(1024x1024, {len(PNG_BYTES)} bytes)" in result.output


class TestFailurePathsStayFailures:
    """A failure inside ``try`` must still come back as ``success=False``.

    The success ``return`` of ``file.export`` and ``image.generate`` now sits
    after their ``try/except``.  These pin that an exception raised inside the
    ``try`` is still caught and reported by the ``except`` branches, never
    allowed to escape or to reach that ``return``.
    """

    @pytest.mark.asyncio
    async def test_file_export_copy_failure_is_a_failed_result(self, tmp_path, monkeypatch):
        # The source must exist, or the tool returns before reaching the copy.
        src = tmp_path / "sandbox" / "note.txt"
        src.parent.mkdir()
        src.write_bytes(b"hello\n")

        def broken_copy(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(shutil, "copy2", broken_copy)

        result = await FileExportTool().execute(
            {"source_path": str(src), "dest_dir": str(tmp_path / "desktop")}, None
        )

        assert result.success is False
        assert result.error.startswith("Export failed:")

    @pytest.mark.asyncio
    async def test_image_generate_write_failure_is_a_failed_result(
        self, monkeypatch, outputs_dir
    ):
        monkeypatch.setenv("ZHIPUAI_API_KEY", "test-key")
        monkeypatch.setattr(
            httpx,
            "post",
            lambda *args, **kwargs: httpx.Response(200, json={"data": [{"url": IMAGE_URL}]}),
        )
        monkeypatch.setattr(
            image_gen_tool,
            "get_guarded",
            lambda *args, **kwargs: httpx.Response(200, content=PNG_BYTES),
        )

        def broken_make_path(*args, **kwargs):
            raise RuntimeError("outputs dir is read-only")

        # The tool imports make_path inside its body, so patching the module
        # attribute is what the next call picks up.
        monkeypatch.setattr(_doc_utils, "make_path", broken_make_path)

        result = await ImageGenTool().execute({"prompt": "a cat"}, None)

        assert result.success is False
        assert result.error.startswith("Image generation failed:")
