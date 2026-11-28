"""Unit tests for in-memory Excel export and fallback transaction parser."""

from datetime import date
from io import BytesIO

from openpyxl import load_workbook

from app.models import Transaction
from app.services.excel import RUPIAH_NUMBER_FORMAT, generate_monthly_excel
from app.services.parser import fallback_parse_text


def test_generate_monthly_excel_valid_workbook():
    """Verify .xlsx is generated in-memory with navy header, Rupiah format, and SUMIF formulas."""
    sample_transactions = [
        Transaction(
            id=1,
            telegram_user_id=123456,
            date=date(2026, 11, 1),
            type="Pemasukan",
            category="Gaji",
            amount=5_000_000,
            notes="Gajian bulanan",
            is_synced=True,
        ),
        Transaction(
            id=2,
            telegram_user_id=123456,
            date=date(2026, 11, 2),
            type="Pengeluaran",
            category="Makan",
            amount=25_000,
            notes="Beli kopi",
            is_synced=False,
        ),
        Transaction(
            id=3,
            telegram_user_id=123456,
            date=date(2026, 11, 2),
            type="Pengeluaran",
            category="Transport",
            amount=2_000,
            notes="Parkir motor",
            is_synced=False,
        ),
        Transaction(
            id=4,
            telegram_user_id=123456,
            date=date(2026, 11, 3),
            type="Tabungan",
            category="Lainnya",
            amount=500_000,
            notes="Dana darurat",
            is_synced=True,
        ),
    ]

    buffer = generate_monthly_excel(sample_transactions, "2026-11")
    assert isinstance(buffer, BytesIO)
    assert buffer.getbuffer().nbytes > 0

    wb = load_workbook(buffer, data_only=False)
    ws = wb.active
    assert ws.title == "Rekap 2026-11"

    # Verify header styling: navy (#111827) background, white bold text
    header_cell = ws["A1"]
    assert header_cell.value == "No"
    assert header_cell.font.bold is True
    assert header_cell.font.color.rgb.endswith("FFFFFF")
    assert header_cell.fill.start_color.rgb.endswith("111827")

    # Verify transaction row data and Rupiah number formatting
    assert ws["C2"].value == "Pemasukan"
    assert ws["E2"].value == 5_000_000
    assert ws["E2"].number_format == RUPIAH_NUMBER_FORMAT
    assert ws["G2"].value == "Tersinkron"
    assert ws["G3"].value == "Lokal"

    # Verify summary block formulas (=SUMIF)
    # 4 transactions -> rows 2..5, blank row 6, summary starts at row 7
    assert ws["D7"].value == "Total Pemasukan"
    assert ws["E7"].value == '=SUMIF(C2:C5,"Pemasukan",E2:E5)'
    assert ws["E7"].number_format == RUPIAH_NUMBER_FORMAT

    assert ws["D8"].value == "Total Pengeluaran"
    assert ws["E8"].value == '=SUMIF(C2:C5,"Pengeluaran",E2:E5)'

    assert ws["D9"].value == "Total Tabungan"
    assert ws["E9"].value == '=SUMIF(C2:C5,"Tabungan",E2:E5)'

    assert ws["D10"].value == "Saldo Bersih"
    assert ws["E10"].value == '=SUMIF(C2:C5,"Pemasukan",E2:E5)-SUMIF(C2:C5,"Pengeluaran",E2:E5)'

    # Verify auto-fit column widths are populated
    for col_letter in ("A", "B", "C", "D", "E", "F", "G"):
        assert ws.column_dimensions[col_letter].width is not None
        assert ws.column_dimensions[col_letter].width >= 10


def test_fallback_parser_multi_item_and_income():
    """Verify offline fallback parser handles multi-item messages and Indonesian units."""
    res_multi = fallback_parse_text("beli kopi 25rb dan parkir 2rb")
    assert len(res_multi.transactions) == 2
    assert res_multi.transactions[0].amount == 25_000
    assert res_multi.transactions[0].category == "Makan"
    assert res_multi.transactions[1].amount == 2_000
    assert res_multi.transactions[1].category == "Transport"

    res_income = fallback_parse_text("gajian 5jt")
    assert len(res_income.transactions) == 1
    assert res_income.transactions[0].type == "Pemasukan"
    assert res_income.transactions[0].category == "Gaji"
    assert res_income.transactions[0].amount == 5_000_000
