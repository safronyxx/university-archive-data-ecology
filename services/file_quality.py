"""Content-level quality checks for small UTF-8 CSV files."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import TextIO

import config


MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_CSV_DATA_ROWS = 10_000


def inspect_csv_quality(source_path: str | None) -> list[str]:
    """Report empty cells and malformed row shapes in a managed CSV file."""
    if not source_path or Path(source_path).suffix.casefold() != ".csv":
        return []

    root = config.DATA_FILES_DIR.resolve()
    relative_path = Path(source_path)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        return ["Содержимое CSV не проверено: некорректный путь к файлу"]

    try:
        file_path = (root / relative_path).resolve()
        file_path.relative_to(root)
    except (OSError, ValueError):
        return ["Содержимое CSV не проверено: файл находится вне data_files"]

    try:
        if not file_path.is_file():
            return ["Содержимое CSV недоступно для проверки"]
        if file_path.stat().st_size > MAX_CSV_BYTES:
            return ["Содержимое CSV не проверено: размер превышает лимит 2 МиБ"]
        with file_path.open("r", encoding="utf-8-sig", newline="") as csv_file:
            return _inspect_csv_stream(csv_file)
    except UnicodeDecodeError:
        return ["CSV не удалось прочитать: ожидается кодировка UTF-8"]
    except OSError:
        return ["CSV не удалось прочитать из-за ошибки доступа к файлу"]


def _inspect_csv_stream(csv_file: TextIO) -> list[str]:
    sample = csv_file.read(4096)
    csv_file.seek(0)
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    reader = csv.reader(csv_file, dialect)
    try:
        header = next(reader, None)
        if not header:
            return ["CSV пуст: отсутствуют заголовки и строки данных"]

        issues = []
        normalized_header = [column.strip().casefold() for column in header]
        if any(not column for column in normalized_header):
            issues.append("В заголовке CSV есть пустое имя столбца")
        if len(set(normalized_header)) != len(normalized_header):
            issues.append("В заголовке CSV есть повторяющиеся имена столбцов")

        missing_by_column: dict[str, list[int]] = {}
        malformed_rows: list[str] = []
        data_row_count = 0
        for row_number, row in enumerate(reader, start=2):
            if data_row_count >= MAX_CSV_DATA_ROWS:
                issues.append(
                    f"Проверены только первые {MAX_CSV_DATA_ROWS} строк CSV"
                )
                break
            data_row_count += 1
            if len(row) != len(header):
                malformed_rows.append(
                    f"{row_number} ({len(row)} вместо {len(header)})"
                )
                continue
            for column, value in zip(header, row):
                if not value.strip():
                    missing_by_column.setdefault(column.strip() or "без имени", []).append(
                        row_number
                    )

        if missing_by_column:
            examples = []
            for column, row_numbers in missing_by_column.items():
                displayed_rows = ", ".join(str(number) for number in row_numbers[:5])
                if len(row_numbers) > 5:
                    displayed_rows += ", …"
                examples.append(f"{column} (строки {displayed_rows})")
            issues.append(
                "Пустые значения в CSV-столбцах: " + "; ".join(examples)
            )
        if malformed_rows:
            issues.append(
                "Некорректное число столбцов в строках CSV: "
                + ", ".join(malformed_rows[:5])
                + ("; …" if len(malformed_rows) > 5 else "")
            )
        return issues
    except csv.Error:
        return ["CSV содержит некорректные кавычки или разделители"]
