"""In-memory Excel (.xlsx) report generator using openpyxl."""

import asyncio
from io import BytesIO
from typing import Sequence

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.models import Transaction

HEADER_FILL = PatternFill(start_color="111827", end_color="111827", fill_type="solid")
HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
SUMMARY_LABEL_FONT = Font(name="Calibri", size=11, bold=True, color="111827")
SUMMARY_VALUE_FONT = Font(name="Calibri", size=11, bold=True, color="111827")
SUMMARY_FILL = PatternFill(start_color="F3F4F6", end_color="F3F4F6", fill_type="solid")
NET_FILL = PatternFill(start_color="E5E7EB", end_color="E5E7EB", fill_type="solid")
BODY_FONT = Font(name="Calibri", size=11, color="1F2937")

THIN_SIDE = Side(border_style="thin", color="D1D5DB")
CELL_BORDER = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE)

RUPIAH_NUMBER_FORMAT = '"Rp "#,##0'

COLUMNS = [
    "No",
    "Tanggal",
    "Tipe",
    "Kategori",
    "Nominal",
    "Catatan",
    "Status Sync",
]


def generate_monthly_excel(
    transactions: Sequence[Transaction],
    period_label: str,
) -> BytesIO:
    """Generate a styled monthly financial report .xlsx completely in-memory.

    Args:
        transactions: Sequence of Transaction records for the target period.
        period_label: Period label string such as '2026-11'.

    Returns:
        BytesIO buffer positioned at byte 0 containing the .xlsx workbook.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = f"Rekap {period_label}"[:31]

    # Header row (row 1)
    ws.append(COLUMNS)
    ws.row_dimensions[1].height = 24
    for col_idx in range(1, len(COLUMNS) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = CELL_BORDER

    # Transaction rows (row 2 .. N)
    for idx, tx in enumerate(transactions, start=1):
        row_num = idx + 1
        row_values = [
            idx,
            tx.date.isoformat(),
            tx.type,
            tx.category,
            float(tx.amount),
            tx.notes or "-",
            "Tersinkron" if tx.is_synced else "Lokal",
        ]
        ws.append(row_values)

        for col_idx in range(1, len(COLUMNS) + 1):
            cell = ws.cell(row=row_num, column=col_idx)
            cell.font = BODY_FONT
            cell.border = CELL_BORDER
            if col_idx == 1:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx in (2, 3, 4, 7):
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx == 5:
                cell.number_format = RUPIAH_NUMBER_FORMAT
                cell.alignment = Alignment(horizontal="right", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")

    last_data_row = len(transactions) + 1
    formula_end_row = max(last_data_row, 2)

    # Summary block below the table using native Excel =SUMIF formulas
    summary_start_row = last_data_row + 2
    type_range = f"C2:C{formula_end_row}"
    amount_range = f"E2:E{formula_end_row}"

    summary_rows = [
        ("Total Pemasukan", f'=SUMIF({type_range},"Pemasukan",{amount_range})', SUMMARY_FILL),
        ("Total Pengeluaran", f'=SUMIF({type_range},"Pengeluaran",{amount_range})', SUMMARY_FILL),
        ("Total Tabungan", f'=SUMIF({type_range},"Tabungan",{amount_range})', SUMMARY_FILL),
        (
            "Saldo Bersih",
            f'=SUMIF({type_range},"Pemasukan",{amount_range})-SUMIF({type_range},"Pengeluaran",{amount_range})',
            NET_FILL,
        ),
    ]

    for offset, (label, formula, fill) in enumerate(summary_rows):
        row_num = summary_start_row + offset
        label_cell = ws.cell(row=row_num, column=4, value=label)
        value_cell = ws.cell(row=row_num, column=5, value=formula)

        label_cell.font = SUMMARY_LABEL_FONT
        label_cell.fill = fill
        label_cell.alignment = Alignment(horizontal="left", vertical="center")
        label_cell.border = CELL_BORDER

        value_cell.font = SUMMARY_VALUE_FONT
        value_cell.fill = fill
        value_cell.number_format = RUPIAH_NUMBER_FORMAT
        value_cell.alignment = Alignment(horizontal="right", vertical="center")
        value_cell.border = CELL_BORDER

    # Freeze top header row
    ws.freeze_panes = "A2"

    # Auto-fit column widths
    for col_idx in range(1, len(COLUMNS) + 1):
        col_letter = get_column_letter(col_idx)
        max_len = 0
        for row in ws.iter_rows(min_col=col_idx, max_col=col_idx, values_only=False):
            for cell in row:
                val = cell.value
                if val is None:
                    continue
                if isinstance(val, str) and val.startswith("="):
                    display_len = 18
                elif col_idx == 5 and isinstance(val, (int, float)):
                    display_len = len(f"Rp {val:,.0f}")
                else:
                    display_len = len(str(val))
                if display_len > max_len:
                    max_len = display_len
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 10), 48)

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output


async def generate_monthly_excel_async(
    transactions: Sequence[Transaction],
    period_label: str,
) -> BytesIO:
    """Non-blocking wrapper for Excel report generation."""
    return await asyncio.to_thread(generate_monthly_excel, transactions, period_label)
