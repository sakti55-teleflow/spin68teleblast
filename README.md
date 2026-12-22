# Spin68 Teleblast

Project FastAPI + Telegram Bot Admin Panel untuk SPIN68.

## Setup pertama — service SPIN68 yang terpisah

1. Buat repository GitHub baru, misalnya `Spin68-Teleblast`, lalu upload **isi** folder project ini.
2. Buat Web Service Render baru dari repository tersebut. Pilih Runtime **Python 3** (bukan Node), Branch main, dan Root Directory kosong jika app.py serta requirements.txt berada langsung di root repository.
3. Gunakan Build Command `pip install -r requirements.txt` dan Start Command `uvicorn app:app --host 0.0.0.0 --port $PORT`.
4. Buat database PostgreSQL/Supabase khusus SPIN68 dan isi `DATABASE_URL` milik database tersebut. Jangan menggunakan database brand lain. Buat bot Telegram khusus SPIN68 dan isi `BOT_TOKEN`. Gunakan `ADMIN_PASSWORD` yang unik.
5. Deploy dan cek `/health`. Setelah service aktif, atur webhook Telegram ke URL Render **baru** dengan akhiran `/telegram/webhook`. Izinkan update `message`, `edited_message`, dan `my_chat_member`. Jangan publikasikan token.
6. Login → Bot Reply Settings, isi URL resmi SPIN68 pada Link Gacor. Secara default belum ada URL agar tidak mengarahkan member ke website brand lain.
7. Logo bawaan sementara adalah wordmark SPIN68. Ganti file `static/spin68-logo.png` dengan logo resmi bila tersedia, tanpa mengubah nama file. Pada widget bonus, logo juga bisa diatur melalui Pengaturan Widget.

Gunakan database dan runtime service terpisah untuk setiap brand. File ini tidak membawa data atau token brand lain. Untuk widget bonus, isi `WIDGET_SECRET` baru yang sama dengan backend website SPIN68; integrasi saldo otomatis memerlukan endpoint resmi website. 


## Fitur
- Login admin
- Dashboard realtime
- Inbox auto-refresh
- Foto Telegram masuk bisa dibuka
- Quick Reply
- Status UNREAD / HANDLING / RESOLVED
- Broadcast teks/foto/video
- CTA button
- Schedule broadcast
- Follow Up
- Flows
- Tracking link
- Campaign History
- Bot Management
- Jam Ramai
- Label Member
- Agent Management
- Settings
- Navbar seragam dari `templates/_navbar.html`

## Jalankan lokal
```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
uvicorn app:app --reload
```

## Render
Build command:
```bash
pip install -r requirements.txt
```

Start command:
```bash
uvicorn app:app --host 0.0.0.0 --port $PORT
```

Environment wajib:
- `BOT_TOKEN`
- `ADMIN_PASSWORD`
- `DATABASE_URL` (PostgreSQL)

Environment opsional:
- `UPLOAD_DIR`
- `WIDGET_SECRET` (wajib diisi untuk mengaktifkan integrasi bonus website)

Aplikasi pada source ini menggunakan PostgreSQL melalui `DATABASE_URL`; bukan SQLite/`DB_PATH`.


## Bonus scratch-card (website Spin68)

Fitur bonus tersedia di halaman admin `/bonus-admin` setelah login. Halaman permainan publik ada di `/bonus`, dan harus dibuka dengan tautan bertanda tangan dari backend website Spin68. Permainan memakai hadiah/peluang di PostgreSQL, hasil ditentukan server, cooldown dicek di server, dan klaim masuk ke tabel `bonus_claims` dengan status `pending`. Tombol Kirim/Tolak pada admin mengubah status klaim; tombol Kirim **belum otomatis menambah saldo di website** karena endpoint kredit saldo Spin68 belum disediakan.

### Environment Render

Tambahkan `WIDGET_SECRET` dengan nilai acak panjang (minimal 32 byte) yang sama persis pada backend website Spin68 dan service Render. Jangan pernah memasukkan secret ini ke JavaScript/browser atau mengirimkannya ke publik. Pastikan `DATABASE_URL`, `BOT_TOKEN`, dan `ADMIN_PASSWORD` yang sudah digunakan tetap tersedia.

Aktifkan bonus dari Admin → Bonus Claim setelah nominal dan total peluang hadiah aktif berjumlah tepat 100%. Default hadiah awal mengikuti contoh konfigurasi pada referensi: Rp5.000 (85%), Rp10.000 (10%), Rp25.000 (3%), Rp50.000 (1%), Rp100.000 (1%). Bonus awalnya nonaktif sampai admin mengaktifkannya.

### Membuat link dari backend website (Python)

Website harus membuat signature di sisi server setelah member login. Jangan menerima username bebas dari browser. Contoh backend Python:

```python
import os, time, hmac, hashlib
from urllib.parse import urlencode

WIDGET_SECRET = os.environ["WIDGET_SECRET"]  # secret server-side yang sama dengan Render
BONUS_BASE_URL = os.environ["BONUS_BASE_URL"]  # URL service SPIN68 yang berakhiran /bonus

def create_bonus_url(authenticated_username: str) -> str:
    username = authenticated_username.strip()
    expires = str(int(time.time()) + 600)  # berlaku 10 menit
    payload = f"{username.lower()}|{expires}".encode("utf-8")
    sig = hmac.new(WIDGET_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return BONUS_BASE_URL + "?" + urlencode({"username": username, "expires": expires, "sig": sig})
```

Arahkan tombol Bonus di website ke URL hasil `create_bonus_url()` atau tampilkan URL itu dalam iframe. Server Render memvalidasi signature dan masa berlaku sebelum permainan dibuka. Link hanya berlaku 15 menit.

### Alur klaim

1. Member login ke Spin68; backend website membuat link bertanda tangan.
2. Member membuka `/bonus` dan memilih satu dari sembilan kupon.
3. Render memvalidasi identitas, status bonus, cooldown, dan total peluang.
4. Server memilih hadiah berdasarkan peluang aktif lalu menyimpan klaim `pending` di PostgreSQL.
5. Member menggosok lapisan kupon; hasil yang sudah ditetapkan server ditampilkan.
6. Admin memeriksa klaim di `/bonus-admin`, lalu menandai Kirim atau Tolak.

**Integrasi saldo otomatis belum aktif.** Untuk itu dibutuhkan endpoint resmi dari website Spin68 untuk memvalidasi username dan mengkredit saldo, termasuk autentikasi server-to-server dan idempotency key. Jangan menganggap perubahan status klaim sebagai bukti saldo telah dikreditkan.


### Google Tag Manager (GTM)
Set the Render environment variable `GTM_ID` to your Google Tag Manager container ID, for example `GTM-ABC1234`. Leave it blank to disable GTM. The GTM container snippet is added to the admin pages and the public bonus page. The bonus page pushes these custom events to `dataLayer`: `bonus_page_view`, `coupon_select`, `scratch_start`, `scratch_complete`, and `bonus_claim`. Event payloads do not include the member username. In GTM, create Custom Event triggers with the exact event names and attach the GA4/Event tags you want. Do not put the GTM container ID in place of the secret `WIDGET_SECRET`.

The scratch-card page uses a fixed 3-column grid for all nine coupons (3 rows × 3 columns), including narrow screens.


### Admin-only widget preview (GTM testing)

The sidebar button **Lihat Widget** opens `/bonus-admin/widget-preview`. This route requires an admin login and creates a short-lived signed preview link (10 minutes) using `WIDGET_SECRET`. It can be opened while the public bonus is switched off.

Preview mode:
- Loads the same public `/bonus` page and the configured GTM container.
- Emits the five `dataLayer` events for Tag Assistant testing.
- Uses a simulated Rp5.000 result and does not create a real row in `bonus_claims` or credit member balance.
- Adds the parameter `preview_mode=true` to events so preview traffic can be distinguished in GA4.

For live members, the main Spin68 website must still generate a signed URL after member login using the same server-side `WIDGET_SECRET`. Do not expose that secret in browser JavaScript.


## Bonus admin navigation update

The bonus administration pages are separate:
- `/bonus-admin` — Klaim Hadiah
- `/bonus-admin/rewards` — Hadiah & Peluang
- `/bonus-admin/widget-settings` — Pengaturan Widget

The older `/bonus-rewards` and `/widget-settings` URLs remain available as compatibility aliases. The sidebar uses the canonical admin-prefixed paths.


## Widget settings UI refresh

The widget settings page now uses a two-column layout with:
- Brand label for the admin panel
- Widget enable/disable and per-user cooldown
- Widget title and subtitle
- Optional external logo URL with live preview
- Gold, red neon, blue, and green themes
- Optional post-win Claim URL using `{username}`, `{hadiah}`, and `{id}` placeholders
- Option to open the Claim URL in a new tab

These values are stored in `app_settings` and applied to the public bonus widget. Existing settings are retained; new settings receive defaults during database initialization.


## Scratch coupon overlap and Spin68 logo fix

- Coupon cards now use a centered vertical flex layout.
- The scratch instruction and coin badge stay on one line inside the silver label.
- Responsive sizing keeps the label and coin badge within each coupon on mobile.
- The Spin68 logo is displayed above the game and again in the scratch/claim popup.

## Perbaikan dashboard Teleblast (23 Desember 2026)

Halaman utama menampilkan data PostgreSQL dari tabel `members`, `member_events`
dan `broadcasts`:
- Total member terdaftar, aktif terakhir, diblokir terdeteksi, dan member baru.
  Klik kartu total/aktif/blocked untuk membuka daftar sesuai filter.
- 10 riwayat broadcast terakhir, target, sukses, gagal, waktu dan tipe
  manual/terjadwal. Klik **Lihat semua history** untuk riwayat lebih lengkap.
- Refresh otomatis setiap 15 detik melalui `/api/dashboard-stats` (wajib login),
  tombol Refresh, dan pesan status jika koneksi gagal. Data terakhir dipertahankan
  ketika API tidak tersedia.
- Grafik member baru dan kejadian block 30 hari. Ringkasan bonus/widget tetap ada.

### Deploy tanpa kehilangan data

1. Untuk update SPIN68 setelah setup pertama, ekstrak ZIP dan update file project pada repository GitHub SPIN68 yang **sama**.
   Jangan membuat database baru atau menghapus tabel/data.
2. Pertahankan nilai `DATABASE_URL`, `BOT_TOKEN`, `ADMIN_PASSWORD`, dan
   environment lain di service Render. Lakukan deploy commit baru.
3. Buka Dashboard sesudah deploy. Buka `/health` untuk mengecek PostgreSQL dan
   **Bot Management** untuk melihat bot, URL webhook, pending updates, error,
   dan izin update block/unblock.
4. Pastikan konfigurasi webhook Telegram mengizinkan `my_chat_member`
   selain `message` dan `edited_message`, serta jenis update yang sudah
   diperlukan sebelumnya. Jangan menghapus jenis update yang masih dipakai.
   Jika `allowed_updates` tidak membatasi jenis tersebut, tidak perlu
   mengatur ulang webhook. Jangan share token bot atau URL database.
5. Uji menggunakan akun Telegram sendiri: kirim pesan ke bot, block, lalu
   unblock. Dashboard harus berubah setelah webhook diterima dan refresh.
   Tidak perlu mengirim broadcast pengujian ke semua member.

Total member adalah jumlah chat terdaftar di database bot, bukan jumlah
subscriber channel/grup Telegram. Status blocked merupakan status terakhir
yang benar-benar terdeteksi melalui webhook private chat atau respons
Telegram "bot was blocked by the user"; status historis dari versi lama
mungkin belum akurat dan tidak dapat ditelusuri otomatis ke seluruh akun.
Tidak ada broadcast otomatis baru atau probe pesan yang dikirim hanya
untuk menghitung blocked. Telegram tidak menyediakan daftar lengkap semua
orang yang pernah memblokir bot. Riwayat manual diperbarui berkala selama
pengiriman; riwayat terjadwal muncul di dashboard setelah proses selesai.
Status "Belum tuntas" berarti hasil belum mencapai seluruh target, bukan
jaminan bahwa pengiriman saat ini sedang berjalan.

### Pengujian lokal (tanpa bot/database asli)

`tests/test_dashboard.py` menggunakan database PostgreSQL sementara dan
mock Telegram. Untuk menjalankan pada Linux/Python yang didukung pgserver:
```bash
pip install -r requirements.txt pgserver==0.1.4
python tests/test_dashboard.py
```
Pengujian mencakup login, database kosong dan berisi data, status block/
unblock, filter member, broadcast manual/terjadwal, tampilan history,
kegagalan API, dan inisialisasi tanpa menghapus data. Jika Node.js tersedia,
sintaks JavaScript halaman ikut diperiksa. Dependency test pgserver tidak
dibutuhkan untuk deployment Render.

## Bot Reply Settings — lengkap

Menu **Bot Reply Settings** tersedia di sidebar Dashboard (`/bot-replies`).
Admin dapat mengedit sembilan balasan bawaan bot dan tiga nama tombol:

- Selamat datang: pesan setelah /start.
- Claim Bonus: nama tombol, permintaan User ID dan konfirmasi User ID.
- Kendala Depo/WD: nama tombol dan balasan.
- Link Gacor: nama tombol dan balasan beserta daftar URL.
- Klaim kupon gosok (bagian khusus): template detail klaim, catatan jika
  data cocok, catatan jika belum cocok, dan pesan link tidak valid.

Klik **Simpan Perubahan**. Semua pengaturan berada di tabel `app_settings`.
Balasan awal dan nama tombol menggunakan default dari versi lama.
Perubahan yang pernah disimpan dalam versi Bot Reply Settings sebelumnya
tetap dipakai. Tidak perlu restart atau deploy setiap kali menyimpan.
Jika nama tombol diubah, ketik /start di Telegram untuk menampilkan
keyboard terbaru. Nama tombol bawaan lama tetap diterima sebagai alias.
Nama tombol harus unik, satu baris, dan tidak boleh menjadi perintah /start.

Token `{user_id}` pada konfirmasi User ID dan token `{username}`,
`{nominal}`, `{claim_id}` serta `{note}` pada detail klaim wajib tetap
ada masing-masing tepat satu kali. Bot mengganti token tersebut sesuai data.
Logika cek klaim, data transaksi, hadiah dan status database tidak diubah.
Pesan tersimpan di inbox seperti sebelumnya. Untuk menambah auto-reply
berdasarkan kata kunci gunakan Flows; untuk balasan manual gunakan Quick Reply.

Deploy sekali di repository dan service Render yang sama. Pertahankan
DATABASE_URL, BOT_TOKEN, dan environment lama. Tidak perlu database baru
atau migrasi manual. Tes lokal `tests/test_dashboard.py` mencakup login,
CSRF, validasi semua field, konflik nama tombol, persistensi setelah init,
balasan dengan keyboard baru dan alias lama, serta semua cabang klaim
kupon (cocok, tidak cocok dan link tidak valid). Telegram dimock; pengujian
tidak mengirim pesan ke member sungguhan.
