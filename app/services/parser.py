"""Transaction parser using Gemini 2.5 Flash Structured Output with offline fallback."""

import asyncio
import logging
import re
import threading
from datetime import date as date_type
from datetime import datetime
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from app.config import get_settings
from app.models import Transaction, TransactionCategory, TransactionType

logger = logging.getLogger(__name__)

_genai_lock = threading.Lock()
_cached_genai_client: Optional[genai.Client] = None
_cached_genai_key: str = ""


def _get_gemini_client() -> genai.Client:
    """Return a cached thread-safe genai.Client instance for the configured API key."""
    global _cached_genai_client, _cached_genai_key
    settings = get_settings()
    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    with _genai_lock:
        if _cached_genai_client is None or _cached_genai_key != settings.gemini_api_key:
            _cached_genai_client = genai.Client(api_key=settings.gemini_api_key)
            _cached_genai_key = settings.gemini_api_key
        return _cached_genai_client

VALID_TYPES = {t.value for t in TransactionType}
VALID_CATEGORIES = {c.value for c in TransactionCategory}


class ParsedTransactionItem(BaseModel):
    """Single parsed transaction item returned by Gemini or fallback parser."""

    date: Optional[str] = Field(
        default=None,
        description="Tanggal transaksi dalam format YYYY-MM-DD. Kosongkan jika tidak disebutkan.",
    )
    type: Literal["Pemasukan", "Pengeluaran", "Tabungan"] = Field(
        default="Pengeluaran",
        description="Jenis transaksi: Pemasukan, Pengeluaran, atau Tabungan.",
    )
    category: Literal["Makan", "Transport", "Tagihan", "Belanja", "Gaji", "Lainnya"] = Field(
        default="Lainnya",
        description="Kategori transaksi.",
    )
    amount: float = Field(
        description="Nominal transaksi dalam Rupiah (angka positif lebih besar dari 0 tanpa pemisah ribuan).",
    )
    notes: str = Field(
        default="",
        description="Deskripsi singkat transaksi.",
    )


class ParsedTransactionList(BaseModel):
    """Structured list of one or more transactions extracted from text or receipt image."""

    transactions: list[ParsedTransactionItem] = Field(
        default_factory=list,
        description="Daftar seluruh transaksi yang ditemukan pada input.",
    )


def _today_in_tz(tz_name: Optional[str] = None) -> date_type:
    """Return today's date in the given timezone (or configured default timezone)."""
    settings = get_settings()
    target_tz = (tz_name or settings.timezone or "Asia/Makassar").strip()
    try:
        return datetime.now(ZoneInfo(target_tz)).date()
    except Exception:
        return date_type.today()


def resolve_transaction_date(
    raw_date: Optional[str],
    tz_name: Optional[str] = None,
) -> date_type:
    """Parse YYYY-MM-DD date string or default to today in local timezone."""
    if raw_date:
        try:
            return date_type.fromisoformat(raw_date.strip())
        except ValueError:
            pass
    return _today_in_tz(tz_name)


def _build_text_prompt(message_text: str, today_str: str) -> str:
    return (
        "Kamu adalah asisten pencatatan keuangan pribadi Indonesia (CAFI).\n"
        f"Tanggal hari ini: {today_str}.\n"
        "Ekstrak SEMUA item transaksi keuangan dari pesan pengguna berikut.\n"
        "Aturan:\n"
        "- Satu pesan bisa berisi lebih dari satu transaksi (contoh: 'beli kopi 25rb dan parkir 2rb').\n"
        "- Konversi singkatan nominal Indonesia: rb/k = ribu (1.000), jt = juta (1.000.000).\n"
        "- Tipe transaksi harus salah satu dari: Pemasukan, Pengeluaran, Tabungan.\n"
        "- Kategori harus salah satu dari: Makan, Transport, Tagihan, Belanja, Gaji, Lainnya.\n"
        "- Jika tanggal tidak disebut, isi dengan tanggal hari ini.\n"
        "- Jika pesan tidak mengandung transaksi keuangan sama sekali, kembalikan list kosong.\n\n"
        f"Pesan pengguna:\n{message_text}"
    )


def _build_receipt_prompt(caption: str, today_str: str) -> str:
    extra = f"\nCatatan tambahan pengguna: {caption}" if caption else ""
    return (
        "Kamu adalah asisten OCR pencatatan keuangan pribadi Indonesia (CAFI).\n"
        f"Tanggal hari ini: {today_str}.\n"
        "Baca foto struk belanja/pembayaran ini dan ekstrak transaksi keuangannya.\n"
        "Aturan:\n"
        "- Gunakan total akhir pembayaran (grand total) sebagai 1 transaksi utama, "
        "kecuali struk jelas berisi beberapa transaksi terpisah dengan kategori sangat berbeda.\n"
        "- Isi notes dengan nama merchant dan ringkasan item utama.\n"
        "- Gunakan tanggal yang tertera di struk (format YYYY-MM-DD), atau tanggal hari ini jika tidak terbaca.\n"
        "- Tipe biasanya Pengeluaran (atau Pemasukan/Tabungan jika bukti transfer masuk/setoran).\n"
        "- Kategori harus salah satu dari: Makan, Transport, Tagihan, Belanja, Gaji, Lainnya.\n"
        f"{extra}"
    )


def _build_voice_prompt(today_str: str) -> str:
    return (
        "Kamu adalah asisten pencatatan keuangan pribadi Indonesia (CAFI).\n"
        f"Tanggal hari ini: {today_str}.\n"
        "Dengarkan pesan suara (voice note) bahasa Indonesia berikut dan ekstrak SEMUA transaksi keuangan yang disebutkan.\n"
        "Aturan:\n"
        "- Satu voice note bisa berisi lebih dari satu transaksi.\n"
        "- Konversi angka ucapan Indonesia dengan akurat (misal 'lima puluh ribu' = 50000, 'satu setengah juta' = 1500000).\n"
        "- Tipe transaksi harus salah satu dari: Pemasukan, Pengeluaran, Tabungan.\n"
        "- Kategori harus salah satu dari: Makan, Transport, Tagihan, Belanja, Gaji, Lainnya.\n"
        "- Jika tanggal tidak disebut, isi dengan tanggal hari ini.\n"
        "- Jika audio tidak mengandung transaksi keuangan, kembalikan list kosong.\n"
    )


def _call_gemini_text_sync(
    message_text: str,
    tz_name: Optional[str] = None,
) -> ParsedTransactionList:
    """Synchronous Gemini Structured Output call for free-form text."""
    settings = get_settings()
    client = _get_gemini_client()
    prompt = _build_text_prompt(message_text, _today_in_tz(tz_name).isoformat())

    response = client.models.generate_content(
        model=settings.gemini_model,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ParsedTransactionList,
            temperature=0.1,
        ),
    )

    if response.parsed is not None:
        parsed = ParsedTransactionList.model_validate(response.parsed)
        parsed.transactions = [tx for tx in parsed.transactions if tx.amount > 0]
        return parsed
    if response.text:
        parsed = ParsedTransactionList.model_validate_json(response.text)
        parsed.transactions = [tx for tx in parsed.transactions if tx.amount > 0]
        return parsed
    return ParsedTransactionList(transactions=[])


def _call_gemini_receipt_sync(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    caption: str = "",
    tz_name: Optional[str] = None,
) -> ParsedTransactionList:
    """Synchronous Gemini Structured Output call for receipt OCR."""
    settings = get_settings()
    client = _get_gemini_client()
    prompt = _build_receipt_prompt(caption, _today_in_tz(tz_name).isoformat())
    image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)

    response = client.models.generate_content(
        model=settings.gemini_model,
        contents=[prompt, image_part],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ParsedTransactionList,
            temperature=0.1,
        ),
    )

    if response.parsed is not None:
        parsed = ParsedTransactionList.model_validate(response.parsed)
        parsed.transactions = [tx for tx in parsed.transactions if tx.amount > 0]
        return parsed
    if response.text:
        parsed = ParsedTransactionList.model_validate_json(response.text)
        parsed.transactions = [tx for tx in parsed.transactions if tx.amount > 0]
        return parsed
    return ParsedTransactionList(transactions=[])


# --- Simple Offline Fallback Parser ---

_AMOUNT_PATTERN = re.compile(
    r"(?:rp\.?\s*)?(\d+(?:[.,]\d+)?)\s*(jt|juta|rb|ribu|k)?\b",
    re.IGNORECASE,
)

_INCOME_KEYWORDS = (
    "gaji", "gajian", "bonus", "terima", "dapat", "pemasukan",
    "masuk", "freelance", "project", "proyek", "dividen", "refund", "cashback",
)
_SAVING_KEYWORDS = (
    "tabung", "nabung", "tabungan", "invest", "investasi",
    "reksadana", "saham", "emas", "deposito", "dana darurat",
)
_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    TransactionCategory.MAKAN.value: (
        "makan", "kopi", "coffee", "minum", "sarapan", "lunch", "dinner",
        "bakso", "mie", "nasi", "soto", "ayam", "cafe", "kafe", "warteg",
        "jajan", "snack", "teh", "boba", "resto", "gofood", "grabfood",
        "air mineral", "air kelapa", "jus", "es teh", "es jeruk",
    ),
    TransactionCategory.TRANSPORT.value: (
        "parkir", "bensin", "bbm", "pertalite", "pertamax", "ojek", "gojek",
        "grab", "goride", "gocar", "taxi", "taksi", "kereta", "krl", "mrt",
        "bus", "transjakarta", "tol", "tiket", "angkot",
    ),
    TransactionCategory.TAGIHAN.value: (
        "listrik", "pln", "pdam", "tagihan air", "bayar air", "wifi", "internet",
        "pulsa", "paket data", "kuota", "kos", "kontrakan", "sewa", "cicilan",
        "bpjs", "asuransi", "tagihan", "pajak", "netflix", "spotify",
    ),
    TransactionCategory.BELANJA.value: (
        "belanja", "beli", "indomaret", "alfamart", "supermarket", "tokopedia",
        "shopee", "baju", "sepatu", "sabun", "skincare", "elektronik", "buku",
        "keran", "peralatan",
    ),
    TransactionCategory.GAJI.value: (
        "gaji", "gajian", "thr", "bonus", "upah", "honor",
    ),
}


def _parse_indonesian_amount(num_str: str, unit: Optional[str]) -> float:
    """Convert Indonesian shorthand number strings (e.g. '25rb', '5.5jt', '25.000') to float."""
    unit_lower = (unit or "").lower()
    if unit_lower in ("jt", "juta"):
        normalized = num_str.replace(",", ".")
        return float(normalized) * 1_000_000
    if unit_lower in ("rb", "ribu", "k"):
        normalized = num_str.replace(",", ".")
        return float(normalized) * 1_000

    # Plain number: handle Indonesian thousand separators like 25.000 or 1.500.000
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", num_str):
        return float(num_str.replace(".", ""))
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+", num_str):
        return float(num_str.replace(",", ""))
    return float(num_str.replace(",", "."))


def _infer_type(segment_lower: str) -> Literal["Pemasukan", "Pengeluaran", "Tabungan"]:
    if any(kw in segment_lower for kw in _SAVING_KEYWORDS):
        return "Tabungan"
    if any(kw in segment_lower for kw in _INCOME_KEYWORDS):
        return "Pemasukan"
    return "Pengeluaran"


def _infer_category(
    segment_lower: str,
    tx_type: str,
) -> Literal["Makan", "Transport", "Tagihan", "Belanja", "Gaji", "Lainnya"]:
    if tx_type == TransactionType.PEMASUKAN.value and any(
        kw in segment_lower for kw in _CATEGORY_KEYWORDS[TransactionCategory.GAJI.value]
    ):
        return "Gaji"

    for category, keywords in _CATEGORY_KEYWORDS.items():
        if category == TransactionCategory.GAJI.value and tx_type != TransactionType.PEMASUKAN.value:
            continue
        if any(kw in segment_lower for kw in keywords):
            return category  # type: ignore[return-value]
    return "Lainnya"


def fallback_parse_text(
    message_text: str,
    tz_name: Optional[str] = None,
) -> ParsedTransactionList:
    """Regex-based offline fallback parser for Indonesian free-form transaction messages."""
    today_str = _today_in_tz(tz_name).isoformat()
    # Split multi-item messages like "beli kopi 25rb dan parkir 2rb" or newline/comma lists
    segments = re.split(r"\s+(?:dan|&|\+)\s+|[\n;]+|,\s*(?=[a-zA-Z])", message_text.strip())
    items: list[ParsedTransactionItem] = []

    for segment in segments:
        cleaned = segment.strip()
        if not cleaned:
            continue

        matches = list(_AMOUNT_PATTERN.finditer(cleaned))
        if not matches:
            continue

        # Pick the last numeric token with a unit, or the last numeric token overall
        chosen = next((m for m in reversed(matches) if m.group(2)), matches[-1])
        try:
            amount = _parse_indonesian_amount(chosen.group(1), chosen.group(2))
        except ValueError:
            continue

        if amount <= 0:
            continue

        note_text = (cleaned[: chosen.start()] + cleaned[chosen.end() :]).strip(" -:,.")
        if not note_text:
            note_text = cleaned

        lower_text = cleaned.lower()
        tx_type = _infer_type(lower_text)
        category = _infer_category(lower_text, tx_type)

        items.append(
            ParsedTransactionItem(
                date=today_str,
                type=tx_type,
                category=category,
                amount=round(amount, 2),
                notes=note_text[:500],
            )
        )

    return ParsedTransactionList(transactions=items)


async def parse_text_transactions(
    message_text: str,
    tz_name: Optional[str] = None,
) -> tuple[list[ParsedTransactionItem], bool]:
    """Parse free-form text using Gemini 2.5 Flash, falling back to regex parser on failure.

    Returns:
        Tuple of (parsed_items, used_fallback).
    """
    try:
        result = await asyncio.to_thread(_call_gemini_text_sync, message_text, tz_name)
        return result.transactions, False
    except Exception as exc:
        logger.warning("Gemini text parsing failed (%s). Falling back to local regex parser.", exc)
        fallback_result = fallback_parse_text(message_text, tz_name=tz_name)
        return fallback_result.transactions, True


def _call_gemini_voice_sync(
    audio_bytes: bytes,
    mime_type: str = "audio/ogg",
    tz_name: Optional[str] = None,
) -> ParsedTransactionList:
    """Synchronous Gemini Structured Output call for voice note audio."""
    settings = get_settings()
    client = _get_gemini_client()
    prompt = _build_voice_prompt(_today_in_tz(tz_name).isoformat())
    audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)

    response = client.models.generate_content(
        model=settings.gemini_model,
        contents=[prompt, audio_part],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ParsedTransactionList,
            temperature=0.1,
        ),
    )

    if response.parsed is not None:
        parsed = ParsedTransactionList.model_validate(response.parsed)
        parsed.transactions = [tx for tx in parsed.transactions if tx.amount > 0]
        return parsed
    if response.text:
        parsed = ParsedTransactionList.model_validate_json(response.text)
        parsed.transactions = [tx for tx in parsed.transactions if tx.amount > 0]
        return parsed
    return ParsedTransactionList(transactions=[])


def parse_single_amount(raw_text: str) -> Optional[float]:
    """Parse a standalone Indonesian amount string (e.g. '1.5jt', '500rb', '250.000')."""
    match = _AMOUNT_PATTERN.search(raw_text.strip())
    if not match:
        return None
    try:
        value = _parse_indonesian_amount(match.group(1), match.group(2))
        return round(value, 2) if value > 0 else None
    except ValueError:
        return None


async def parse_voice_transactions(
    audio_bytes: bytes,
    mime_type: str = "audio/ogg",
    tz_name: Optional[str] = None,
) -> tuple[list[ParsedTransactionItem], bool]:
    """Parse Telegram voice note audio using Gemini 2.5 Flash native audio understanding."""
    try:
        result = await asyncio.to_thread(
            _call_gemini_voice_sync,
            audio_bytes,
            mime_type,
            tz_name,
        )
        return result.transactions, False
    except Exception as exc:
        logger.warning("Gemini voice parsing failed (%s).", exc)
        return [], True


async def parse_receipt_transactions(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    caption: str = "",
    tz_name: Optional[str] = None,
) -> tuple[list[ParsedTransactionItem], bool]:
    """Parse receipt image using Gemini 2.5 Flash OCR.

    If Gemini fails and a caption with amounts exists, falls back to parsing the caption.
    """
    try:
        result = await asyncio.to_thread(
            _call_gemini_receipt_sync,
            image_bytes,
            mime_type,
            caption,
            tz_name,
        )
        return result.transactions, False
    except Exception as exc:
        logger.warning("Gemini receipt OCR failed (%s).", exc)
        if caption.strip():
            fallback_result = fallback_parse_text(caption, tz_name=tz_name)
            return fallback_result.transactions, True
        return [], True


# --- Natural Financial Q&A Assistant ---

_QUESTION_TRIGGERS = (
    "apa saja",
    "berapa",
    "rincikan",
    "rincian",
    "detail",
    "daftar",
    "sebutkan",
    "tampilkan",
    "lihat",
    "cek ",
    "total ",
    "siapa",
    "kapan",
    "dapatkah",
    "bisakah",
    "tolong cek",
    "tolong rincikan",
)


def is_financial_question(text: str) -> bool:
    """Detect whether a free-form message is a question about recorded finances."""
    cleaned = text.strip().lower()
    if not cleaned:
        return False
    # If the message contains a clear numeric amount with a unit or >= 4 digits, treat as transaction
    if _AMOUNT_PATTERN.search(cleaned):
        for m in _AMOUNT_PATTERN.finditer(cleaned):
            if m.group(2) or len(re.sub(r"\D", "", m.group(1))) >= 4:
                return False
    if cleaned.endswith("?"):
        return True
    return any(trigger in cleaned for trigger in _QUESTION_TRIGGERS)


def _format_transactions_context(transactions: list[Transaction], period_label: str) -> str:
    if not transactions:
        return f"Periode {period_label}: Belum ada transaksi."
    lines = [f"Data transaksi periode {period_label} (total {len(transactions)} transaksi):"]
    for tx in transactions:
        lines.append(
            f"- {tx.date.isoformat()} | {tx.type} | {tx.category} | "
            f"Rp {int(round(tx.amount)):,} | {tx.notes}".replace(",", ".")
        )
    return "\n".join(lines)


def _call_gemini_qa_sync(
    question: str,
    transactions: list[Transaction],
    period_label: str,
) -> str:
    """Ask Gemini 2.5 Flash to answer a user's question strictly from local DB data."""
    settings = get_settings()
    client = _get_gemini_client()
    context = _format_transactions_context(transactions, period_label)
    prompt = (
        "Kamu adalah asisten keuangan pribadi CAFI. Jawab pertanyaan pengguna dengan singkat, "
        "jelas, dan akurat dalam Bahasa Indonesia HANYA berdasarkan data transaksi berikut. "
        "Jangan mengarang angka atau transaksi yang tidak ada di data. "
        "Gunakan format teks biasa / bullet sederhana (tanpa tag HTML).\n\n"
        f"{context}\n\n"
        f"Pertanyaan pengguna: {question}"
    )
    response = client.models.generate_content(
        model=settings.gemini_model,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.2),
    )
    return (response.text or "").strip()


def _fallback_answer_question(
    question: str,
    transactions: list[Transaction],
    period_label: str,
) -> str:
    """Offline fallback Q&A that filters transactions by mentioned type/category/keyword."""
    if not transactions:
        return f"Belum ada transaksi yang tercatat pada periode {period_label}."

    q_lower = question.lower()
    matched = [
        tx
        for tx in transactions
        if (
            tx.type.lower() in q_lower
            or tx.category.lower() in q_lower
            or any(
                word in (tx.notes or "").lower()
                for word in re.findall(r"[a-zA-Z]{4,}", q_lower)
                if word not in ("dapatkah", "anda", "merincikan", "rincikan", "rincian", "berapa", "total", "daftar", "bulan", "saja")
            )
        )
    ]

    if not matched:
        return (
            f"Ditemukan {len(transactions)} transaksi pada {period_label}. "
            "Gunakan /rekap untuk ringkasan atau /detail <Tabungan|Pemasukan|Makan|...> untuk rincian spesifik."
        )

    total = sum(tx.amount for tx in matched)
    lines = [f"Rincian transaksi ({period_label}) — {len(matched)} item:"]
    for idx, tx in enumerate(matched, start=1):
        amt = f"Rp {int(round(tx.amount)):,}".replace(",", ".")
        lines.append(f"{idx}. {tx.date.isoformat()} | {tx.notes} ({tx.category}) — {amt}")
    total_str = f"Rp {int(round(total)):,}".replace(",", ".")
    lines.append(f"\nTotal: {total_str}")
    return "\n".join(lines)


async def answer_financial_question(
    question: str,
    transactions: list[Transaction],
    period_label: str,
) -> str:
    """Answer natural-language financial questions using Gemini 2.5 Flash with offline fallback."""
    try:
        answer = await asyncio.to_thread(
            _call_gemini_qa_sync,
            question,
            transactions,
            period_label,
        )
        if answer:
            return answer
    except Exception as exc:
        logger.warning("Gemini Q&A failed (%s); using offline fallback.", exc)
    return _fallback_answer_question(question, transactions, period_label)
