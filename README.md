# CAFI (Catatan Finansial) — Bot Telegram Pencatatan Keuangan Pribadi

Backend Bot Telegram pencatatan keuangan pribadi berbasis Python dengan **Arsitektur Pola Hybrid**:
1. **Database Lokal SQLite (SQLModel)** sebagai sumber kebenaran utama agar balasan bot sangat cepat (low-latency) dan siap migrasi ke PostgreSQL.
2. **Background Sync ke Google Sheets (`gspread`)** secara asynchronous tanpa memblokir event loop maupun membuat bot crash saat offline/limit API.
3. **AI Parser & OCR Struk (Gemini 2.5 Flash Structured Output)** dengan fallback parser lokal otomatis jika API sedang offline.
4. **Export Excel (`.xlsx`) In-Memory (`openpyxl`)** dengan styling rapi, format Rupiah, dan rumus Excel asli (`=SUMIF`).

---

## Struktur Proyek

```text
finance-bot/
├── app/
│   ├── main.py              # Entrypoint FastAPI + selector mode webhook/polling
│   ├── config.py            # Settings dari .env via pydantic-settings
│   ├── database.py          # Setup engine, init_db, dan async repository SQLModel
│   ├── models.py            # Tabel Transaction & domain enums
│   ├── bot/
│   │   ├── dispatcher.py    # Setup Bot, Dispatcher aiogram v3 & middleware auth
│   │   └── handlers.py      # Command, text/photo handler, & callback hapus
│   └── services/
│       ├── parser.py        # Gemini 2.5 Flash Structured Output + fallback parser
│       ├── sheets.py        # Integrasi gspread Service Account + batch sync
│       └── excel.py         # Generator .xlsx in-memory dengan openpyxl
├── tests/
│   └── test_excel.py        # Unit test export Excel & fallback parser
├── .env.example
├── .gitignore
├── requirements.txt
└── README.md
```

---

## Panduan Setup Lokal

### 1. Buat Virtual Environment & Install Dependencies
```bash
cd finance-bot
python -m venv .venv
```

Aktifkan virtual environment:
- **Windows (PowerShell):**
  ```powershell
  .\.venv\Scripts\Activate.ps1
  ```
- **macOS / Linux:**
  ```bash
  source .venv/bin/activate
  ```

Install seluruh dependency:
```bash
pip install -r requirements.txt
```

### 2. Konfigurasi `.env`
Salin `.env.example` menjadi `.env` lalu isi nilainya:
```bash
cp .env.example .env
```

Variabel penting:
- `TELEGRAM_BOT_TOKEN`: Token bot dari [@BotFather](https://t.me/BotFather).
- `ALLOWED_TELEGRAM_IDS`: ID Telegram Anda (cek via [@userinfobot](https://t.me/userinfobot)), pisahkan koma jika lebih dari satu. Kosongkan jika tidak ingin membatasi akses.
- `GEMINI_API_KEY`: API key dari Google AI Studio untuk parsing teks bebas & OCR foto struk.
- `GOOGLE_CREDENTIALS_FILE` & `GOOGLE_SPREADSHEET_ID`: File JSON Service Account Google Cloud dan ID Spreadsheet target (jangan lupa *Share* Spreadsheet ke email Service Account sebagai **Editor**).

---

## Cara Menjalankan Bot

### Mode 1: Polling (Disarankan untuk Development Lokal)
Pastikan `BOT_MODE=polling` di `.env`, lalu jalankan:
```bash
python -m app.main
```

### Mode 2: Webhook (Production / FastAPI)
Set `BOT_MODE=webhook`, `WEBHOOK_URL`, dan `WEBHOOK_SECRET` di `.env`, lalu jalankan:
```bash
python -m app.main
```
Atau langsung menggunakan Uvicorn:
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
Endpoint yang tersedia:
- `GET /health` — Status layanan
- `POST /webhook` — Endpoint webhook Telegram (memvalidasi header `X-Telegram-Bot-Api-Secret-Token`)

---

## Daftar Perintah Bot Telegram

| Perintah / Input | Fungsi |
|---|---|
| `/start` atau `/help` | Menampilkan panduan penggunaan bot |
| Teks bebas (mis. `beli kopi 25rb dan parkir 2rb`, `gajian 5jt`) | Mencatat 1 atau beberapa transaksi otomatis |
| Kirim foto struk | Membaca struk dengan Gemini Vision OCR & mencatat transaksi |
| Kirim Voice Note (pesan suara) | Mengubah suara menjadi transaksi otomatis via Gemini 2.5 Flash |
| `/riwayat [N]` | Menampilkan N transaksi terakhir (default 5) beserta tombol **Hapus** |
| `/rekap [YYYY-MM]` | Ringkasan pemasukan, pengeluaran, tabungan, saldo bersih & breakdown kategori |
| `/budget [Kategori nominal]` | Mengatur & memantau budget bulanan (peringatan otomatis di 80% & 100%) |
| `/export [YYYY-MM]` | Mengirim file `.xlsx` rapi dengan rumus `=SUMIF` langsung ke chat |
| `/sync` | Sinkronisasi ulang semua transaksi lokal (`is_synced=False`) ke Google Sheets |
| `/backup` | Mengunduh salinan aman database `cafi_finance.db` langsung ke Telegram |
| Tombol inline **Hapus** | Menghapus transaksi terkait dari database lokal |

---

## Menjalankan Unit Test
```bash
pytest
```

---

## Panduan Deploy 24/7 ke VPS Linux (Ubuntu/Debian)

### Cara A: Menggunakan Docker Compose (Direkomendasikan)

1. **Install Docker di VPS:**
   ```bash
   curl -fsSL https://get.docker.com | sh
   sudo usermod -aG docker $USER
   # Logout & login ulang SSH agar grup docker aktif
   ```

2. **Upload project ke VPS** (via Git clone atau `scp` dari laptop):
   ```bash
   git clone <URL_REPO_ANDA>
   cd finance-bot
   mkdir -p data
   ```
   Upload file rahasia `.env`, `credentials.json`, dan (opsional) `cafi_finance.db` dari laptop Anda:
   ```powershell
   scp finance-bot\.env user@IP_VPS:~/finance-bot/.env
   scp finance-bot\credentials.json user@IP_VPS:~/finance-bot/credentials.json
   scp finance-bot\cafi_finance.db user@IP_VPS:~/finance-bot/data/cafi_finance.db
   ```

3. **Jalankan bot di background (auto-restart saat VPS reboot):**
   ```bash
   docker compose up -d --build
   ```

4. **Cek log & status:**
   ```bash
   docker compose logs -f
   docker compose ps
   ```

5. **Update kode di kemudian hari:**
   ```bash
   git pull
   docker compose up -d --build
   ```

---

### Cara B: Tanpa Docker (Langsung dengan `systemd`)

1. **Siapkan Python & `.venv` di VPS:**
   ```bash
   sudo apt update && sudo apt install -y python3 python3-venv python3-pip
   cd ~/finance-bot
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

2. **Pasang service `systemd`** (sesuaikan `User` dan path di `deploy/cafi-bot.service` jika bukan `ubuntu`):
   ```bash
   sudo cp deploy/cafi-bot.service /etc/systemd/system/cafi-bot.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now cafi-bot
   ```

3. **Cek status & log:**
   ```bash
   sudo systemctl status cafi-bot
   journalctl -u cafi-bot -f
   ```

