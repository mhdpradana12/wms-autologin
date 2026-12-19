# WMS-AutoLogin

Program satu file (Python) yang **login otomatis ke captive portal WMS (wifi.id)** setiap kali koneksi dicegat portal, tanpa perlu membuka browser.

> **Penafian.** Proyek ini tidak resmi dan tidak berafiliasi dengan penyedia wifi.id. Cara loginnya diturunkan dari pengamatan halaman portal, jadi bisa berhenti bekerja kapan saja kalau portal berubah. Pakai hanya dengan akun milik sendiri dan patuhi ketentuan layanan penyedia. Tanpa jaminan apa pun.

**Diuji di:** STB HG680P dengan Armbian. Platform lain (OpenWrt, MikroTik, dll.) belum diuji; lihat [bagian khusus](#menjalankan-di-perangkat-lain-openwrt-mikrotik) di bawah.

## Cara kerja

1. Tiap 15 detik program meminta `http://connectivitycheck.gstatic.com/generate_204`.
2. Balasan **204** → internet bebas, tidak ada yang dilakukan.
3. Balasan HTML berisi `meta refresh` ke portal → status **portal** (dicegat WMS). Program memuat halaman login, merakit permintaan login seperti yang dilakukan JavaScript portal, lalu mengirimnya.
4. Login gagal → coba ulang (3 kali per siklus, jeda acak seperti manusia), lalu backoff 2, 4, 8 menit, dan seterusnya, maksimal 30 menit.
5. Halaman login berubah (parameter atau SID tidak ditemukan) → istirahat 10 menit dan menyimpan halamannya ke `portal_dump.html` untuk diagnosa.

Status yang dikenali: `online`, `portal`, `down` (tidak ada respons), dan `unknown` (balasan lain, misalnya redirect 302; detailnya dicatat di log).

Beberapa detail yang sengaja ada:

- **Jam server dipakai untuk token.** Token login memuat waktu. Program mengambilnya dari header `Date` server portal, bukan jam perangkat, supaya tetap valid di perangkat tanpa RTC yang jamnya masih salah sebelum NTP sinkron.
- **Satu instance saja.** Di Linux/macOS dipasang file lock (`wms.lock`).
- **Tidak ada tindakan pada router.** Program hanya login ke portal.
- Pesan error tak terduga hanya mencatat jenis dan lokasinya, bukan isinya, karena URL bisa memuat token.

## Persyaratan

- Python 3 (disarankan 3.8 ke atas) dan paket `requests`.
- Perangkat harus berada di jaringan yang dicegat portal WMS.

## Instalasi (Armbian / Debian / Ubuntu)

```bash
sudo apt update
sudo apt install -y python3 python3-requests
git clone <url-repo-ini> wms-login
cd wms-login
cp .env.example .env
nano .env            # isi WMS_PASS
chmod 600 .env
```

## Konfigurasi

Isi `.env` (satu baris):

```
WMS_PASS=password wifi WMS Anda
```

Pengaturan lain berupa konstanta di bagian atas `wms_login.py`:

| Konstanta | Bawaan | Fungsi |
|---|---|---|
| `PROBE_INTERVAL` | 15 | Detik antar pengecekan |
| `WMS_TRIES` | 3 | Percobaan login per siklus |
| `WMS_DELAY` | 8 | Jeda antar percobaan (detik) |
| `LOGIN_BACKOFF_BASE` / `LOGIN_BACKOFF_MAX` | 120 / 1800 | Awal dan batas atas backoff setelah gagal |
| `WMS_CHANGED_REST` | 600 | Istirahat bila halaman login berubah |

### Soal username (otomatis vs manual)

Program ini meniru jalur **otomatis**: pengguna tidak mengetik username. JavaScript portal merakitnya dari data halaman dengan pola `<password>.<id acak><realm>.<SID>.000`, sehingga program cukup butuh `WMS_PASS`.

Kalau akun Anda login **manual** (username dan password diketik di form), username-nya milik akun itu dan formatnya **tidak** ditiru program ini. Anda perlu mengganti nilai `username` di `wms_attempt()` (ada komentar penjelasan di sana). Cek dulu lewat DevTools browser (tab Network, request `check-login`) apa persisnya yang dikirim form manual.

## Pemakaian

```bash
python3 wms_login.py --check    # cek status sekali, tanpa login
python3 wms_login.py            # jalan terus (long-running)
```

Contoh keluaran `--check`: `status: online  http=120ms`.

## Menjalankan sebagai service (systemd)

Buat `/etc/systemd/system/wms-login.service` (sesuaikan `User` dan path):

```ini
[Unit]
Description=WMS auto login
After=network-online.target time-sync.target
Wants=network-online.target

[Service]
Type=simple
User=youruser
WorkingDirectory=/home/youruser/wms-login
ExecStart=/usr/bin/python3 /home/youruser/wms-login/wms_login.py
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now wms-login
journalctl -u wms-login -f        # atau: tail -f wms.log
```

Folder program harus bisa ditulis oleh user service (untuk `wms.log`, `wms.lock`, `portal_dump.html`). `systemctl stop` mengirim SIGTERM; program menangkapnya dan keluar rapi.

## Log dan pemecahan masalah

Log ada di `wms.log` (berotasi, maks ±300 KB × 3 file) dan juga tampil di layar/journal.

| Gejala | Kemungkinan penyebab dan langkah |
|---|---|
| `status: ... -> unknown (http=302 location=...)` | Portal atau jaringan memakai bentuk pencegatan lain (mis. redirect 302). Program hanya mengenali portal berbentuk HTML 200 dengan `meta refresh`. Lihat `location=` di log. |
| `halaman login WMS berubah: parameter portal atau SID tidak ketemu` | Format portal berubah. Periksa `portal_dump.html` dan bandingkan dengan halaman login di browser. |
| Login terus ditolak (`status=...` bukan 200, atau `statusCode` aneh) | Password salah, akun dibatasi, atau token/format login berubah di sisi portal (`WMS_TOKEN_SECRET` dan `makeid` ditiru dari JS portal). Cek request login asli lewat DevTools. |
| `instance lain sudah berjalan` | Ada proses lain yang memegang `wms.lock`. Cek `systemctl status wms-login` atau `ps`. |
| Peringatan jam sistem belum sinkron | Normal di perangkat tanpa RTC sesaat setelah boot. Token memakai jam server portal, jadi tidak terpengaruh. |

> **Privasi:** `portal_dump.html` berisi MAC address dan session id Anda. Hapus atau sensor sebelum dilampirkan di issue.

## Menjalankan di perangkat lain (OpenWrt, MikroTik)

Program ini hanya skrip Python yang butuh `requests` dan akses jaringan ke portal; tidak ada ketergantungan ke Armbian. Yang berbeda antar platform adalah **cara memasang Python** dan **cara menjalankannya sebagai service**. Bagian ini adalah arahan umum dan **belum diuji** penulis.

### Penting: perangkat mana yang terotorisasi

Portal mengotorisasi perangkat yang MAC-nya tercantum di URL portal (`client_mac`), yaitu perangkat yang oleh gateway WMS dilihat sebagai klien. Karena itu letak program menentukan siapa yang login:

- Di jaringan yang **langsung** terhubung ke WMS (perangkat menjadi klien WiFi/kabel WMS), yang terotorisasi adalah perangkat itu.
- Di **belakang router** yang menjadi klien WMS (misalnya router mode WISP/client), permintaan keluar lewat NAT, sehingga yang dilihat portal umumnya adalah router tersebut. Program yang berjalan di host di belakangnya akan menyelesaikan login atas nama router, dan semua perangkat di belakangnya ikut tembus. Ini setup yang dipakai penulis (STB di belakang router mode WISP).

Pastikan dengan `--check` dan log: status harus berpindah dari `portal` ke `online` setelah login.

### OpenWrt

Bisa berjalan langsung di router OpenWrt bila ruangnya cukup:

```sh
opkg update
opkg install python3 python3-requests     # rilis terbaru OpenWrt memakai apk, bukan opkg
```

Catatan:

- **Ruang flash.** Paket Python dapat memakan puluhan MB, sehingga sering tidak muat di router berflash kecil. Gunakan extroot/USB, atau jalankan program di perangkat lain di LAN (seperti di Armbian).
- **Keausan flash.** Program menulis log di folder skripnya. Letakkan folder di USB/extroot, hindari flash internal kecil.
- **Lock.** Kalau modul `fcntl` tidak tersedia, program otomatis berjalan tanpa lock.
- **Jam.** Banyak router tanpa RTC; sudah ditangani karena token memakai jam server portal.
- **Service.** OpenWrt memakai procd, bukan systemd. Contoh `/etc/init.d/wms-login` (belum diuji):

```sh
#!/bin/sh /etc/rc.common
START=99
USE_PROCD=1

start_service() {
    procd_open_instance
    procd_set_param command /usr/bin/python3 /opt/wms-login/wms_login.py
    procd_set_param respawn 3600 30 0
    procd_set_param stdout 1
    procd_set_param stderr 1
    procd_close_instance
}
```

Lalu: `chmod +x /etc/init.d/wms-login && /etc/init.d/wms-login enable && /etc/init.d/wms-login start`.

### MikroTik (RouterOS)

RouterOS tidak menjalankan Python secara langsung. Pilihan, dari yang paling disarankan:

1. **Jalankan di perangkat lain di LAN** (STB/SBC, Raspberry Pi, PC, atau server) persis seperti panduan Armbian di atas. Pastikan lalu lintas perangkat itu keluar lewat MikroTik (NAT/masquerade) dan lihat bagian "perangkat mana yang terotorisasi" di atas.
2. **Fitur Container RouterOS v7** (hanya di perangkat dengan arsitektur ARM/ARM64/x86, perlu paket `container`, mode perangkat diaktifkan, dan sebaiknya storage eksternal). Pakai image Python yang sudah ditambah `requests`, lalu mount folder berisi `wms_login.py` dan `.env`. Tidak semua model mampu, dan belum diuji.
3. **Scripting RouterOS** (`/tool fetch`) tidak disarankan: login ini butuh parsing HTML, perakitan username, dan token MD5 dengan jam server, yang tidak praktis ditiru di sana.

## Batasan

- Hanya jalur login otomatis (lihat bagian username di atas).
- Pengenalan portal hanya untuk bentuk HTML 200 dengan `meta refresh`.
- Lock instance hanya di Linux/macOS.
- Bergantung pada format portal dan token yang bisa berubah sewaktu-waktu.
