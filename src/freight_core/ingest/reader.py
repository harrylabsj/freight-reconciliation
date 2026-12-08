"""安全文件读取（§6.1）：先校验后解析，全部限额硬性执行。

- 后缀 + 文件头（magic bytes）双重校验；加密/OLE 容器、XLS/XLSM、宏、外部连接拒绝。
- 压缩炸弹防御：zip 解包后总大小与压缩比上限。
- 枚举全部工作表（含隐藏表）与隐藏行/列；隐藏行不默认跳过，仅标记。
- 公式单元格：只采用已存在缓存值并显式标注；无缓存的公式单元格判解析失败。
- 原行号从文件第一行起算，跳过标题与表头后不重排。
"""
from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from ..domain import (MAX_CELL_TEXT, MAX_DETAIL_ROWS_PER_FILE, MAX_FILE_BYTES,
                      XLSX_MAX_SHEETS)
from ..errors import FeatureUnsupported, InvalidInput, LimitExceeded

XLSX_SUFFIXES = {".xlsx"}
CSV_SUFFIXES = {".csv"}
ZIP_UNCOMPRESSED_CAP = 512 * 1024 * 1024
ZIP_BOMB_RATIO = 200

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # 加密 MS Office / OLE 容器
_XLSX_MAGIC = b"PK\x03\x04"


@dataclass
class SheetData:
    name: str
    header: list[str]
    rows: list[dict[str, str | None]] = field(default_factory=list)  # 列名 -> 原始文本
    row_numbers: list[int] = field(default_factory=list)  # 文件内 1 起算的物理行
    hidden_rows: set[int] = field(default_factory=set)
    hidden: bool = False  # 整表隐藏
    formula_cells: list[str] = field(default_factory=list)  # 使用了缓存值的单元格
    no_cache_formula_cells: list[str] = field(default_factory=list)  # 无缓存 → 所在行失败
    sheet_index: int = 1  # 工作簿原顺序，选择单表也保留原索引
    header_row: int = 1
    column_count: int = 0
    # 字典表示会丢失重复/多出的列，或公式失败行的其他原值。仅为这些行保留按列编号的值。
    source_cells: dict[int, dict[int, str]] = field(default_factory=dict)
    row_errors: dict[int, str] = field(default_factory=dict)


@dataclass
class ParsedFile:
    path: str
    container: str  # csv / xlsx
    sha256: str
    byte_size: int
    sheets: list[SheetData]
    warnings: list[str] = field(default_factory=list)
    rejected_reason: str | None = None


def _read_source(path: Path, suffix: str) -> bytes:
    with path.open("rb") as file:
        raw = file.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise LimitExceeded(f"File exceeds {MAX_FILE_BYTES} bytes limit.")
    head = raw[:8]
    if head.startswith(_OLE_MAGIC):
        raise FeatureUnsupported("Encrypted or legacy OLE container is rejected.")
    if suffix in CSV_SUFFIXES:
        return raw  # CSV 无容器魔数约束；内容编码错误由解码步骤拒绝
    if suffix in XLSX_SUFFIXES:
        if not head.startswith(_XLSX_MAGIC):
            raise InvalidInput("File header does not match .xlsx container.")
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                entries = z.infolist()
        except zipfile.BadZipFile as exc:
            raise InvalidInput("Invalid .xlsx archive.") from exc
        if any(entry.flag_bits & 1 for entry in entries):
            raise FeatureUnsupported("Encrypted workbook entries are rejected.")
        names = [entry.filename for entry in entries]
        if any(n.endswith("vbaProject.bin") for n in names):
            raise FeatureUnsupported("Macro project detected; macros are rejected.")
        if any(n.startswith("xl/externalLinks") or n == "xl/connections.xml" for n in names):
            raise FeatureUnsupported("External data connections are rejected.")
        total = sum(entry.file_size for entry in entries)
        if total > ZIP_UNCOMPRESSED_CAP:
            raise LimitExceeded(f"Uncompressed content {total} bytes exceeds cap.")
        if total // len(raw) > ZIP_BOMB_RATIO:
            raise LimitExceeded("Compression ratio exceeds bomb threshold.")
    return raw


def read_csv_file(path: Path, *, sheet_name: str | None = None, header_row: int = 1) -> ParsedFile:
    if sheet_name is not None and sheet_name != path.name:
        raise InvalidInput("CSV sheet name must match the source file name.", field_path="sheet_name")
    raw = _read_source(path, ".csv")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise InvalidInput("CSV must use UTF-8 encoding.") from exc
    reader = csv.reader(io.StringIO(text, newline=""))
    sheet = None
    next_line = 1
    try:
        for index, record in enumerate(reader, start=1):
            if index > MAX_DETAIL_ROWS_PER_FILE + 1:
                raise LimitExceeded(f"CSV rows exceed {MAX_DETAIL_ROWS_PER_FILE}.")
            row_number, next_line = next_line, reader.line_num + 1
            if any(len(value) > MAX_CELL_TEXT for value in record):
                raise LimitExceeded("Cell text exceeds cap.")
            if row_number < header_row:
                continue
            if row_number == header_row:
                header = [value.strip() for value in record]
                if header_row != 1 and not any(header):
                    raise InvalidInput("CSV header row is blank.", field_path="header_row")
                sheet = SheetData(name=path.name, header=header, header_row=header_row,
                                  column_count=len(header))
                repeated_columns = len(header) != len(set(header))
                continue
            if sheet is None:
                break  # 选中的行位于一个包含换行符的字段内
            if not any(value.strip() for value in record):
                continue
            sheet.rows.append({name: record[column] if column < len(record) else None
                               for column, name in enumerate(header)})
            sheet.row_numbers.append(row_number)
            sheet.column_count = max(sheet.column_count, len(record))
            if repeated_columns or len(record) > len(header):
                sheet.source_cells[row_number] = dict(enumerate(record, start=1))
    except csv.Error as exc:
        if "field larger than field limit" in str(exc):
            raise LimitExceeded("Cell text exceeds cap.") from exc
        raise InvalidInput("Invalid CSV data.") from exc
    if sheet is None:
        raise InvalidInput("CSV header row does not identify a record.", field_path="header_row")
    return ParsedFile(path=str(path), container="csv", sha256=hashlib.sha256(raw).hexdigest(),
                      byte_size=len(raw), sheets=[sheet])


def _read_worksheet(ws, formulas, sheet_index: int, header_row: int, warnings: list[str]) -> SheetData:
    name = ws.title
    max_row = max(ws.max_row, formulas.max_row)
    if max_row - 1 > MAX_DETAIL_ROWS_PER_FILE:
        raise LimitExceeded(f"Sheet {name} rows exceed {MAX_DETAIL_ROWS_PER_FILE}.")
    if header_row > max_row:
        raise InvalidInput(f"Header row lies outside worksheet {name}.", field_path="header_row")
    max_col = max(ws.max_column, formulas.max_column)
    sheet = SheetData(name=name, header=[], hidden=(ws.sheet_state != "visible"),
                      sheet_index=sheet_index, header_row=header_row, column_count=max_col)
    if sheet.hidden:
        warnings.append(f"Hidden worksheet included: {name}")
    for letter, dim in ws.column_dimensions.items():
        if dim.hidden:
            warnings.append(f"Hidden column {letter} in sheet {name}")

    values_by_row: dict[int, dict[int, str]] = defaultdict(dict)
    # openpyxl 3.1.5 的已载入单元格，避免把大面积空白跨区转换成稠密网格。
    for (row, column), cell in ws._cells.items():
        if row >= header_row and cell.value is not None:
            text_value = str(cell.value)
            if len(text_value) > MAX_CELL_TEXT:
                raise LimitExceeded("Cell text exceeds cap.")
            values_by_row[row][column] = text_value
    header = values_by_row.pop(header_row, {})
    if header_row != 1 and not any(value.strip() for value in header.values()):
        raise InvalidInput(f"Header row is blank in worksheet {name}.", field_path="header_row")
    sheet.header = [header[column].strip() if column in header else f"列{column}"
                    for column in range(1, max_col + 1)]
    repeated_columns = len(sheet.header) != len(set(sheet.header))

    formula_cells = ((position, cell) for position, cell in formulas._cells.items()
                     if position[0] >= header_row and cell.data_type == "f")
    for (row, column), cell in sorted(formula_cells):
        address = f"{name}!{cell.coordinate}"
        if column in (header if row == header_row else values_by_row.get(row, {})):
            sheet.formula_cells.append(address)
        else:
            sheet.no_cache_formula_cells.append(address)
            if row == header_row:
                warnings.append(f"Header formula without cached value: {address}")
            else:
                sheet.row_errors[row] = f"formula without cached value: {address}"

    for row in sorted(values_by_row.keys() | sheet.row_errors.keys()):
        dimension = ws.row_dimensions.get(row)
        if dimension is not None and dimension.hidden:
            sheet.hidden_rows.add(row)
            warnings.append(f"Hidden row {name}!{row} included (not skipped)")
        cells = values_by_row.get(row, {})
        if repeated_columns or row in sheet.row_errors:
            sheet.source_cells[row] = cells
        sheet.row_numbers.append(row)
        if row in sheet.row_errors:
            sheet.rows.append({"__parse_error__": sheet.row_errors[row]})
        else:
            sheet.rows.append({sheet.header[column - 1]: cells[column] for column in sorted(cells)})
    return sheet


def read_xlsx_file(path: Path, *, sheet_name: str | None = None, header_row: int = 1) -> ParsedFile:
    from openpyxl import load_workbook  # 延迟导入，Core 其余部分不依赖
    raw = _read_source(path, ".xlsx")
    with io.BytesIO(raw) as source:
        wb_values = load_workbook(source, data_only=True, read_only=False)
        source.seek(0)
        wb_formulas = load_workbook(source, data_only=False, read_only=False)
    try:
        if len(wb_values.sheetnames) > XLSX_MAX_SHEETS:
            raise LimitExceeded("Too many worksheets.")
        worksheets = {ws.title for ws in wb_values.worksheets}
        if sheet_name is not None and sheet_name not in worksheets:
            raise InvalidInput(f"Unknown worksheet: {sheet_name}", field_path="sheet_name")
        parsed = ParsedFile(path=str(path), container="xlsx", sha256=hashlib.sha256(raw).hexdigest(),
                            byte_size=len(raw), sheets=[])
        for index, name in enumerate(wb_values.sheetnames, start=1):
            if name in worksheets and (sheet_name is None or name == sheet_name):
                parsed.sheets.append(
                    _read_worksheet(wb_values[name], wb_formulas[name], index, header_row, parsed.warnings))
        if not parsed.sheets:
            raise InvalidInput("The workbook has no data worksheets.")
    finally:
        wb_values.close()
        wb_formulas.close()
    return parsed


def read_any(path: str | Path, *, declared_kind: str | None = None,
             sheet_name: str | None = None, header_row: int = 1) -> ParsedFile:
    p = Path(path)
    if not p.is_file():
        raise InvalidInput("File does not exist.")
    if type(header_row) is not int or not 1 <= header_row <= MAX_DETAIL_ROWS_PER_FILE + 1:
        raise InvalidInput("Header row must be a positive source row number within the file limit.",
                           field_path="header_row")
    if sheet_name is not None and (not isinstance(sheet_name, str) or not sheet_name):
        raise InvalidInput("Sheet name must be nonempty text.", field_path="sheet_name")
    size = p.stat().st_size
    if size > MAX_FILE_BYTES:
        raise LimitExceeded(f"File exceeds {MAX_FILE_BYTES} bytes limit.")
    suffix = p.suffix.lower()
    if suffix == ".xls" or suffix == ".xlsm":
        raise FeatureUnsupported(f"{suffix} is rejected; provide xlsx/csv without macros.")
    if suffix in XLSX_SUFFIXES:
        return read_xlsx_file(p, sheet_name=sheet_name, header_row=header_row)
    if suffix in CSV_SUFFIXES:
        return read_csv_file(p, sheet_name=sheet_name, header_row=header_row)
    raise FeatureUnsupported(f"Unsupported file type: {suffix}")
