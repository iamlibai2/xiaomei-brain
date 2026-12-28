"""Bounded XLSX extraction with one section per worksheet."""

from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from xiaomei_brain.documents.models import DocumentExtraction, DocumentSection
from xiaomei_brain.documents.office_xml import bounded_text


MAX_ROWS = 10_000
MAX_COLUMNS = 200


def _value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")


class SpreadsheetExtractor:
    extractor_id = "document_spreadsheet"
    extractor_version = "1.0.0"
    suffixes = (".xlsx",)
    mime_types = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    def extract(self, path: Path) -> DocumentExtraction:
        try:
            from openpyxl import load_workbook

            workbook = load_workbook(filename=path, read_only=True, data_only=False)
        except ImportError as exc:
            raise ValueError("表格解析依赖 openpyxl 未安装") from exc
        except Exception as exc:
            raise ValueError(f"无法解析电子表格: {path.name}") from exc
        try:
            sections = []
            for index, sheet in enumerate(workbook.worksheets, start=1):
                lines: list[str] = []
                # Streaming XLSX writers may omit <dimension>. Infer the used
                # range in the same bounded pass, probing one row for overflow.
                rows = sheet.max_row or 0
                columns = sheet.max_column or 0
                records = sheet.iter_rows(
                    max_row=MAX_ROWS if sheet.max_row is not None else MAX_ROWS + 1,
                    max_col=min(columns or MAX_COLUMNS, MAX_COLUMNS),
                    values_only=True,
                )
                for row_index, row in enumerate(records, start=1):
                    rows = max(rows, row_index)
                    if row_index > MAX_ROWS:
                        break
                    values = [_value(value) for value in row]
                    while values and not values[-1]:
                        values.pop()
                    if values:
                        columns = max(columns, len(values))
                        lines.append("\t".join(values))
                truncated = rows > MAX_ROWS
                content = bounded_text("\n".join(lines) or "[工作表为空]")
                if truncated:
                    content += f"\n[仅提取前 {MAX_ROWS} 行]"
                sections.append(DocumentSection(
                    key=f"sheet:{index}",
                    title=sheet.title,
                    content=content,
                    metadata={
                        "sheet": index,
                        "rows": None if truncated and sheet.max_row is None else rows,
                        "columns": columns,
                        "truncated": truncated,
                    },
                ))
        finally:
            workbook.close()
        return DocumentExtraction(
            extractor_id=self.extractor_id,
            extractor_version=self.extractor_version,
            sections=tuple(sections),
            metadata={"format": "xlsx", "sheet_count": len(sections)},
        )
