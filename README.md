# CAFI (Catatan Finansial) — Bot Telegram Keuangan Multi-Tenant

Backend Bot Telegram pencatatan keuangan pribadi berbasis Python dengan arsitektur **Multi-Tenant Database-per-Tenant** (1 Bot Telegram + 1 Service Account untuk banyak klien, masing-masing klien memiliki file SQLite dan Google Sheets terpisah):
1. **Isolasi Database-per-Tenant (SQLite WAL + SQLModel)**:
   - `data/master.db`: Hanya berisi tabel `users` untuk kontrol akses klien, role (`admin`/`client`), timezone, dan mapping Google Sheets.
   - `data/tenants/user_<telegram_user_id>.db`: Database SQLite fisik terpisah untuk tiap klien yang hanya berisi tabel `transactions` dan `budgets`.
   - Engine cache tenant dibatasi menggunakan **LRU Cache (maks 100 engine)** dengan `engine.dispose()` otomatis agar hemat file descriptor di VPS Linux.
2. **Background Sync ke Google Sheets Dinamis (`gspread`)** menggunakan 1 file `credentials.json` Service Account yang sama, diarahkan secara dinamis ke `spreadsheet_id` & `sheet_name` milik tiap klien. Jika klien belum menautkan Google Sheets (`spreadsheet_id` kosong), transaksi tetap aman tersimpan di SQLite lokal (`is_synced=False`) tanpa error.
3. **AI Parser, OCR Struk & Voice Note (Gemini 2.5 Flash Structured Output)** dengan fallback parser lokal otomatis jika API sedang offline.
4. **Export Excel (`.xlsx`) In-Memory (`openpyxl`)** dengan styling rapi, format Rupiah, dan rumus Excel asli (`=SUMIF`).
5. **Scheduler Multi-Tenant**: Pengingat harian & rekap mingguan otomatis berdasarkan `timezone` masing-masing klien aktif.

---

## Struktur Proyek

```text
finance-bot/
├── app/
│   ├── main.py              # Entrypoint FastAPI + selector mode webhook/polling + auto-seed admin
│   ├── config.py            # Settings dari .env via pydantic-settings (ADMIN_TELEGRAM_IDS, DATA_DIR)
│   ├── database.py          # Master DB, LRU Tenant DB engine cache, WAL pragmas, & safe backup
│   ├── models.py            # Model User (master), Transaction & Budget (tenant), & domain enums
│   ├── bot/
│   │   ├── dispatcher.py    # Setup Bot, Dispatcher aiogram v3 & TenantAuthMiddleware
│   │   └── handlers.py      # Command klien, perintah Admin, teks/foto/voice note & callback hapus
│   └── services/
│       ├── parser.py        # Gemini 2.5 Flash Structured Output (teks, struk, voice) + fallback
│       ├── sheets.py        # Integrasi gspread dinamis per klien + background sync/delete + /pull
│       ├── scheduler.py     # Pengingat harian & rekap mingguan per timezone klien
│       └── excel.py         # Generator .xlsx in-memory dengan openpyxl
├── scripts/
│   └── migrate_to_multitenant.py  # Skrip migrasi non-destruktif & idempoten dari cafi_finance.db
├── data/                    # Dibuat otomatis (di-ignore git)
│   ├── master.db            # Tabel users saja
│   └── tenants/
│       └── user_<id>.db     # Tabel transactions & budgets khusus tiap klien
├── tests/
│   ├── test_database_and_webhook.py
│   ├── test_excel.py
│   ├── test_multitenant.py  # Tes isolasi tenant, hak akses admin vs client, & migrasi
│   ├── test_new_features.py
│   └── test_sheets_and_auth.py
├── .env.example
├── .gitignore
├── Dockerfile
├── docker-compose.yml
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
- `ADMIN_TELEGRAM_IDS`: ID Telegram Admin (pisahkan koma jika lebih dari satu). Jika dikosongkan, otomatis mengambil ID pertama dari `ALLOWED_TELEGRAM_IDS` (kompatibel dengan `.env` lama).
- `DATA_DIR`: Direktori penyimpanan `master.db` dan `tenants/` (default: `data`).
- `GEMINI_API_KEY`: API key dari Google AI Studio untuk parsing teks bebas, OCR foto struk, & Voice Note.
- `GOOGLE_CREDENTIALS_FILE` & `GOOGLE_SPREADSHEET_ID`: File JSON Service Account Google Cloud dan ID Spreadsheet default untuk Admin. Setiap klien baru cukup men-*Share* Google Spreadsheet miliknya ke email Service Account yang sama sebagai **Editor**.

Saat bot pertama kali dijalankan dan tabel `users` di `data/master.db` masih kosong, bot akan otomatis mendaftarkan ID dari `ADMIN_TELEGRAM_IDS` sebagai `role="admin"` dengan `GOOGLE_SPREADSHEET_ID` dari `.env`.

---

## Cara Migrasi dari Single-DB (`cafi_finance.db`) ke Multi-Tenant

Jika sebelumnya Anda sudah memiliki data di `cafi_finance.db`, jalankan skrip migrasi otomatis sebelum menjalankan bot versi multi-tenant:

```bash
python scripts/migrate_to_multitenant.py
```

Opsi tambahan yang tersedia:
```bash
# Menentukan path sumber & folder target secara eksplisit
python scripts/migrate_to_multitenant.py --source cafi_finance.db --data-dir data

# Menimpa ulang data tenant yang sudah terisi (default: skip otomatis jika sudah ada data)
python scripts/migrate_to_multitenant.py --force
```

Jaminan keamanan skrip migrasi:
1. **Non-Destruktif**: File `cafi_finance.db` dibuka dalam mode *read-only* (`?mode=ro`) dan **tidak pernah diubah atau dihapus**.
2. **Idempoten**: Aman dijalankan berkali-kali — tenant yang tabel `transactions`-nya sudah berisi data akan otomatis dilewati (*skip*) agar tidak terjadi duplikasi (kecuali jika `--force` diberikan).
3. **Skema `budgets` Otomatis**: Jika tabel `budgets` lama memiliki kolom `telegram_user_id`, budget dipisahkan per user; jika tidak, seluruh budget lama otomatis disalin ke tenant Admin utama.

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

### Perintah Klien & Pengguna Terdaftar

| Perintah / Input | Fungsi |
|---|---|
| `/start` atau `/help` | Menampilkan panduan penggunaan bot (beserta menu Admin jika berstatus Admin) |
| Teks bebas (mis. `beli kopi 25rb dan parkir 2rb`, `gajian 5jt`) | Mencatat 1 atau beberapa transaksi otomatis ke database tenant pribadi |
| Pertanyaan natural (mis. `rincikan tabungan bulan ini apa saja?`) | Menjawab pertanyaan finansial berdasarkan data SQLite pribadi |
| Kirim foto struk | Membaca struk dengan Gemini Vision OCR & mencatat transaksi |
| Kirim Voice Note (pesan suara) | Mengubah suara menjadi transaksi otomatis via Gemini 2.5 Flash |
| `/riwayat [N]` | Menampilkan N transaksi terakhir (default 5) beserta tombol **Hapus** |
| `/rekap [YYYY-MM]` | Ringkasan pemasukan, pengeluaran, tabungan, saldo bersih & breakdown kategori |
| `/detail <Tipe/Kategori/Kata Kunci>` | Menampilkan rincian transaksi bulan berjalan berdasarkan filter |
| `/budget [Kategori nominal]` | Mengatur & memantau budget bulanan (peringatan otomatis di 80% & 100%) |
| `/export [YYYY-MM]` | Mengirim file `.xlsx` rapi dengan rumus `=SUMIF` langsung ke chat |
| `/sync` | Sinkronisasi ulang semua transaksi lokal (`is_synced=False`) ke Google Sheets pribadi |
| `/pull` | Menarik & menyamakan data dari Google Sheets pribadi ke database tenant lokal |
| `/backup` | Mengunduh salinan aman database pribadi `user_<id>.db` langsung ke Telegram |
| Tombol inline **Hapus** | Menghapus transaksi terkait dari database lokal & Google Sheets pribadi |

> **Catatan Aktivasi Klien Baru:** Jika pengguna yang belum terdaftar atau sedang nonaktif mengirim pesan ke bot, bot akan membalas secara sopan dan menampilkan **ID Telegram** pengirim agar mudah diteruskan ke Admin untuk aktivasi.

### Perintah Khusus Admin (`role == "admin"`)

Perintah berikut otomatis ditolak jika dipanggil oleh pengguna dengan `role != "admin"`:

| Perintah Admin | Fungsi |
|---|---|
| `/addclient <telegram_id> <spreadsheet_id\|-> <nama lengkap>` | Mendaftarkan klien baru ke `master.db` (atau mengaktifkan ulang jika sudah ada) sekaligus menginisialisasi `data/tenants/user_<telegram_id>.db`. Isi `<spreadsheet_id>` dengan `-` jika klien belum menautkan Google Sheets. |
| `/setclient <telegram_id> <spreadsheet_id\|-> [sheet_name]` | Mengubah `spreadsheet_id` (dan opsional `sheet_name`) milik klien. Gunakan `-` untuk melepas tautan Sheet. |
| `/toggleclient <telegram_id>` | Mengubah status `is_active` klien (`True` <-> `False`) tanpa menghapus file database miliknya. |
| `/listclients` | Menampilkan daftar seluruh pengguna di `master.db` (Nama, Telegram ID, Role, Status Aktif, dan 6 karakter awal Spreadsheet ID). |
| `/backup_master` | Mengirim backup aman file `data/master.db` langsung ke chat Admin. |

**Contoh Alur Onboarding Klien Baru:**
1. Klien mengirim `/start` ke bot -> bot membalas dengan ID Telegram klien (mis. `987654321`).
2. (Opsional) Klien membuat Google Spreadsheet baru dan men-*Share* ke email Service Account sebagai **Editor**, lalu mengirim ID Spreadsheet ke Admin.
3. Admin menjalankan:
   ```text
   /addclient 987654321 1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms Budi Santoso
   ```
   *(Atau `/addclient 987654321 - Budi Santoso` jika hanya ingin mode lokal SQLite dulu.)*
4. Klien langsung dapat mencatat transaksi dengan database SQLite dan Google Sheets yang terisolasi penuh.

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
   mkdir -p data/tenants
   ```
   Upload file rahasia `.env`, `credentials.json`, dan (opsional) hasil folder `data/` atau `cafi_finance.db` untuk dimigrasi:
   ```powershell
   scp finance-bot\.env user@IP_VPS:~/finance-bot/.env
   scp finance-bot\credentials.json user@IP_VPS:~/finance-bot/credentials.json
   ```

3. **Jalankan migrasi (jika upgrade dari single-DB lama):**
   ```bash
   docker compose run --rm cafi-bot python scripts/migrate_to_multitenant.py --source /app/data/cafi_finance.db --data-dir /app/data
   ```

4. **Jalankan bot di background (auto-restart saat VPS reboot):**
   ```bash
   docker compose up -d --build
   ```

5. **Cek log & status:**
   ```bash
   docker compose logs -f
   docker compose ps
   ```

6. **Update kode di kemudian hari:**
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

2. **(Opsional) Jalankan migrasi jika sebelumnya memakai single-DB:**
   ```bash
   .venv/bin/python scripts/migrate_to_multitenant.py
   ```

3. **Pasang service `systemd`** (sesuaikan `User` dan path di `deploy/cafi-bot.service` jika bukan `ubuntu`):
   ```bash
   sudo cp deploy/cafi-bot.service /etc/systemd/system/cafi-bot.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now cafi-bot
   ```

4. **Cek status & log:**
   ```bash
   sudo systemctl status cafi-bot
   journalctl -u cafi-bot -f
   ```
