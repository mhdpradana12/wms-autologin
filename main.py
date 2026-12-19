#!/usr/bin/env python3
"""main.py - login otomatis portal WMS (wifi.id) saat koneksi dicegat captive portal.

Yang dikerjakan:
  - Memantau koneksi lewat generate_204 tiap PROBE_INTERVAL detik.
  - Status "portal" (dicegat WMS) -> login otomatis, retry berjeda ala manusia.
  - Login gagal -> backoff eksponensial (120, 240, 480, ... maks 1800 detik).
  - Halaman login berubah -> istirahat lama, simpan bukti ke portal_dump.html.
  - TIDAK menyentuh router sama sekali (hanya login ke portal).

.env (satu folder dengan file ini, chmod 600):
  WMS_PASS=password wifi WMS

Pemakaian:
  python3 main.py --check    cek status sekali, tanpa login
  python3 main.py            jalan sungguhan (long-running)

Perlu: Python 3 dan `requests`.
"""
import hashlib                                   # md5 untuk token header login WMS
import html                                      # html.unescape untuk URL portal dari meta refresh
import logging                                   # logging ke file + layar
import os                                        # path dan env
import random                                    # jeda acak & id acak login WMS
import re                                        # regex untuk parsing HTML/URL
import signal                                    # tangkap SIGTERM dari systemd
import socket                                    # cari IP lokal (local_ip)
import sys                                       # argv dan sys.exit
import time                                      # sleep, time(), monotonic()
import traceback                                 # ambil lokasi error tanpa membocorkan pesan
from datetime import datetime, timedelta, timezone   # hitung jam server portal (WIB)
from logging.handlers import RotatingFileHandler     # log berotasi agar disk tidak penuh
from urllib.parse import parse_qs, urlparse          # parsing URL portal
from email.utils import parsedate_to_datetime        # parse header HTTP "Date"

import requests                                  # satu-satunya dependensi pihak ketiga

# ====================== KONFIGURASI ======================
CHECK_URL = "http://connectivitycheck.gstatic.com/generate_204"   # harus balas 204 kalau internet bebas
ROUTE_PROBE_HOST = "8.8.8.8"                     # hanya untuk memilih interface di local_ip(); tidak ada paket dikirim

PROBE_INTERVAL = 15          # detik antar pengecekan
HTTP_TIMEOUT = 10            # timeout generous: jaringan malam sering lambat

WMS_TRIES = 3                # percobaan login per siklus
WMS_DELAY = 8                # jeda antar percobaan (detik); manusia ~7 dtk
CHECK_WAIT = 3               # tunggu sesudah POST login sebelum cek internet
WMS_CHANGED_REST = 600       # jeda login berikutnya kalau halaman login WMS berubah (detik)
WMS_POST_TIMEOUT = 30        # timeout POST login; WMS bisa lambat menjawab kalau sinyal lemah

LOGIN_BACKOFF_BASE = 120     # backoff login WMS: 120, 240, 480, ... maks 1800 detik
LOGIN_BACKOFF_MAX = 1800     # batas atas backoff login WMS
STILL_EVERY = 300            # selama status bukan online, ingatkan di log tiap sekian detik
# =========================================================

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")   # User-Agent meniru browser biasa

# Login WMS (dari JS portal Next.js welcome2.wifi.id)
WMS_API = "https://americano2.wifi.id/luwak_wifi/wpwms/check-login"   # endpoint login portal
WMS_TOKEN_SECRET = "foJ8gEuuMWG4NgKjBSooOAnDr3g0rawU"    # rahasia token dari JS portal; kalau login tiba-tiba
                                                         # ditolak terus, cek apakah ini berubah di JS portal
WMS_TOKEN_UA = "External User-Agent from WP"             # string tetap yang ikut di-hash ke token

HERE = os.path.dirname(os.path.abspath(__file__))        # folder tempat file ini berada

log = logging.getLogger("wms")                   # logger program ini (wms.log + layar)


# ---------------------------------------------------------------- util
def setup_logging():
    fmt = logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")   # format: jam + pesan
    log.setLevel(logging.INFO)                   # catat INFO ke atas
    fh = RotatingFileHandler(os.path.join(HERE, "wms.log"), maxBytes=300_000,
                             backupCount=2, encoding="utf-8")   # wms.log maks ~300KB x3 file
    sh = logging.StreamHandler()                 # cetak juga ke layar/journal systemd
    for h in (fh, sh):                           # kedua handler
        h.setFormatter(fmt)                      # pasang format
        log.addHandler(h)                        # daftarkan ke logger


def load_env(path=None):
    path = path or os.path.join(HERE, ".env")    # default: .env di folder yang sama
    if not os.path.exists(path):                 # tidak ada .env -> lewati (mungkin env sudah di-set systemd)
        return
    with open(path, encoding="utf-8") as f:      # buka .env
        for line in f:                           # baca per baris
            line = line.strip()                  # buang spasi/newline
            if line and not line.startswith("#") and "=" in line:   # abaikan kosong/komentar/tanpa '='
                k, v = line.split("=", 1)        # pisah di '=' pertama saja
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))   # env asli tidak ditimpa; buang kutip


def acquire_lock():
    """Cegah dua instance jalan bersamaan (hanya di Linux/macOS)."""
    try:
        import fcntl                             # modul kunci file; tidak ada di Windows
    except ImportError:
        return None                              # Windows: tanpa lock
    f = open(os.path.join(HERE, "wms.lock"), "w")       # file kunci (harus tetap terbuka)
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)   # kunci eksklusif, tidak menunggu
    except OSError:
        sys.exit("instance lain sudah berjalan")        # sudah ada instance lain -> keluar
    return f                                     # dikembalikan agar tetap dipegang selama proses hidup


# ---------------------------------------------------------------- jaringan / WMS
def check():
    """Return (state, response, detik). state: online | portal | down | unknown."""
    t0 = time.time()                             # ukur durasi (rentang pendek, jam dinding cukup)
    try:
        r = requests.get(CHECK_URL, allow_redirects=False, timeout=HTTP_TIMEOUT,
                         headers={"User-Agent": UA})   # jangan ikuti redirect agar portal terlihat
    except requests.RequestException:            # DNS gagal / timeout / koneksi putus
        return "down", None, time.time() - t0
    el = time.time() - t0                        # lama respons
    if r.status_code == 204:                     # balasan normal = internet bebas
        return "online", r, el
    if r.status_code == 200 and re.search(r'URL=([^"\']+)', r.text):   # portal WMS: HTML meta refresh
        return "portal", r, el
    return "unknown", r, el                      # balasan lain (mis. redirect 302): dicatat detailnya di log


def makeid(n=4):
    # alfabet sama dengan JS portal (komentar lama: tanpa O, I, l, i, o, 0;
    # tapi string di bawah memuat 'I' besar -> cek ke JS portal kalau login ditolak tanpa sebab jelas)
    return "".join(random.choices(
        "ABCDEFGHIJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz123456789", k=n))   # n karakter acak


def pick(text, key):
    """Ambil nilai string "key":"..." dari HTML (termasuk data Next.js yang di-escape)."""
    m = re.search(r'\\?"%s\\?":\\?"([^"\\]*)' % key, text)   # toleran terhadap tanda kutip ter-escape
    return m.group(1) if m else None             # None kalau key tidak ada


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)   # socket UDP (tidak mengirim apa-apa)
    try:
        s.connect((ROUTE_PROBE_HOST, 80))        # tidak mengirim paket, hanya memilih interface
        return s.getsockname()[0]                # IP lokal interface tersebut
    except OSError:                              # tidak ada rute
        return ""
    finally:
        s.close()                                # selalu tutup socket


def wms_attempt(pwd, portal):
    """Satu percobaan login. Return True kalau portal menjawab sukses,
    False kalau gagal, None kalau halaman login berubah (tidak bisa ditiru)."""
    s = requests.Session()                       # sesi (cookie ikut terbawa)
    s.headers["User-Agent"] = UA                 # meniru browser
    t0 = time.time()                             # untuk hitung load_time & penyesuaian jam server
    try:
        page = s.get(portal, timeout=HTTP_TIMEOUT)      # muat halaman login portal
    except requests.RequestException as e:
        log.info("  gagal memuat halaman login: %s", type(e).__name__)
        return False
    if urlparse(page.url).hostname == "lp.wifi.id" or "logout.wifi.id" in page.text:   # sudah login
        log.info("  portal mengalihkan ke landing page: sesi sudah aktif")
        return True

    q = parse_qs(urlparse(portal).query)         # parameter dari URL portal
    p = {k: q.get(k, [""])[0] for k in ("gw_id", "client_mac", "wlan", "sessionid")}   # ambil 4 parameter wajib
    m = re.search(r"-(WI\d+)-", p["wlan"])       # cadangan SID dari nama wlan
    sid = pick(page.text, "SID") or (m.group(1) if m else None)   # SID dari HTML, kalau tidak ada dari wlan
    if not (all(p.values()) and sid):            # ada parameter kosong / SID tidak ketemu
        log.error("halaman login WMS berubah: parameter portal atau SID tidak ketemu")
        try:                            # simpan bukti untuk diagnosa (sensor dulu sebelum dibagikan)
            with open(os.path.join(HERE, "portal_dump.html"), "w", encoding="utf-8") as f:
                f.write(f"<!-- {page.status_code} {page.url} -->\n{page.text}")   # berisi MAC & sessionid!
        except OSError:
            pass                                 # gagal menyimpan bukti tidak boleh mengganggu alur
        return None                              # sinyal "format portal berubah"

    realm = pick(page.text, "realmWP") or "@wms"         # realm akun; default @wms
    ipc, ipc_src = pick(page.text, "ipc"), "html"        # IP klien dari HTML kalau ada
    if not ipc:
        ipc, ipc_src = local_ip(), "lokal"       # kalau tidak, pakai IP interface lokal
    log.info("  realm=%s sid=%s ipc=%s (%s)", realm, sid, ipc, ipc_src)

    time.sleep(random.uniform(2, 4))             # jeda ala manusia sebelum menekan "login"
    try:                                # jam server portal: kebal jam STB yang salah sebelum NTP sinkron
        srv = parsedate_to_datetime(page.headers["Date"]) + timedelta(seconds=time.time() - t0)   # jam server + selisih lokal
    except (KeyError, TypeError, ValueError):    # header Date hilang/rusak
        srv = datetime.now(timezone.utc)         # pakai jam lokal
    now = srv.astimezone(timezone(timedelta(hours=7))).strftime("%Y-%m-%d %H:%M:%S")   # WIB (UTC+7)
    hdr = {
        "X-Authorization-Time": now,             # waktu yang ikut ditandatangani
        "X-Authorization-Token": hashlib.md5(
            (WMS_TOKEN_SECRET + now + WMS_TOKEN_UA).encode()).hexdigest(),   # token = md5(rahasia+waktu+UA)
        "Referer": "https://welcome2.wifi.id/",  # portal memeriksa referer
    }
    # --- Soal username: jalur otomatis vs input manual ---
    # Jalur OTOMATIS (yang ditiru program ini, berdasarkan JS portal): pengguna tidak mengetik
    # username. JS halaman captive portal merakit sendiri dari data halaman dengan pola
    #     <password>.<id acak 4 huruf><realm>.<SID>.000      (realm sudah memuat '@', mis. "@wms")
    # lalu mengirimnya ke WMS_API bersama password. Makanya program ini cukup butuh WMS_PASS:
    # realm & SID diambil dari HTML portal (pick), id acak dari makeid().
    # Jalur MANUAL (username & password diketik sendiri di form): username-nya milik akun itu,
    # BUKAN hasil rakitan di atas, dan formatnya tidak dicek/ditiru oleh program ini.
    # Kalau akun Anda memakai login manual, ganti nilai "username" di bawah dengan username akun
    # (mis. dibaca dari .env) dan sesuaikan "password"; field lain kemungkinan sama.
    # Pastikan dulu lewat DevTools browser (tab Network, request ke check-login) apa persisnya
    # yang dikirim form manual, karena isinya bisa berbeda dari jalur otomatis.
    data = {
        "username": f"{pwd}.{makeid()}{realm}.{sid}.000",   # format username portal (jalur otomatis)
        "password": pwd,                         # password wifi WMS
        "gw_id": p["gw_id"],                     # id gateway dari URL portal
        "ipc": ipc,                              # IP klien
        "url": ("https://welcome2.wifi.id/wmsjs/?gw_id=%s&client_mac=%s&wlan=%s&sessionid=%s"
                % (p["gw_id"], p["client_mac"], p["wlan"], p["sessionid"])),   # URL halaman login
        "useragent": UA,                         # UA yang dilaporkan
        "key": "",                               # tidak dipakai
        "otp": "",                               # tidak dipakai
        "ssid": p["wlan"].split(":")[-1],        # nama SSID = bagian terakhir wlan
        "mac": p["client_mac"],                  # MAC perangkat ini
        "apname": p["wlan"].split(":")[0],       # nama AP = bagian pertama wlan
        "wlan": p["wlan"],                       # string wlan utuh
        "sessionid": p["sessionid"],             # id sesi portal
        "session_key": p["sessionid"],           # sama dengan sessionid
        "load_time": int((time.time() - t0) * 1000),    # lama memuat halaman (ms), seperti browser
        "latitude": None,                        # lokasi tidak dikirim
        "longitude": None,
    }
    try:
        r = s.post(WMS_API, json=data, headers=hdr, timeout=WMS_POST_TIMEOUT)   # kirim login
    except requests.RequestException as e:
        log.info("  error saat POST login: %s", type(e).__name__)
        return False
    try:
        j = r.json()                             # balasan JSON
        log.info("  status=%s statusCode=%s message=%r", r.status_code, j.get("statusCode"), j.get("message"))
    except ValueError:                           # bukan JSON
        log.info("  status=%s balasan bukan JSON", r.status_code)
    return r.status_code == 200                  # 200 = diterima (keberhasilan sebenarnya dicek lewat check())


def wms_login(pwd):
    """Return 'ok' | 'fail' | 'changed'."""
    for n in range(1, WMS_TRIES + 1):            # beberapa percobaan per siklus
        state, r, _ = check()               # ulang dari awal tiap percobaan, seperti manusia
        if state == "online":                    # ternyata sudah tembus
            log.info("login WMS: internet sudah jalan")
            return "ok"
        if state == "portal":                    # masih dicegat portal
            portal = html.unescape(re.search(r'URL=([^"\']+)', r.text).group(1))   # URL portal dari meta refresh
            log.info("login WMS percobaan %d/%d", n, WMS_TRIES)
            res = wms_attempt(pwd, portal)       # satu percobaan login
            if res is None:                      # format halaman berubah
                # pola tidak ketemu: cek ulang dulu, jangan-jangan internet sebenarnya sudah jalan
                again = check()[0]
                log.info("  pola login tidak ketemu; cek ulang status: %s", again)
                return "ok" if again == "online" else "changed"
            time.sleep(CHECK_WAIT)               # beri waktu portal membuka akses
            after = check()[0]                   # cek hasilnya
            if after == "online":
                log.info("login WMS berhasil, internet jalan")
                return "ok"
            log.info("  sesudah login status masih: %s", after)
        else:                                    # down / unknown
            log.info("login WMS percobaan %d/%d: jaringan tidak merespons (%s)", n, WMS_TRIES, state)
        if n < WMS_TRIES:                        # belum percobaan terakhir
            time.sleep(WMS_DELAY + random.uniform(0, 2))   # jeda acak antar percobaan
    return "fail"                                # semua percobaan gagal


# ---------------------------------------------------------------- program utama
def run():
    if not os.environ.get("WMS_PASS"):           # password wajib ada
        sys.exit("WMS_PASS belum diisi di .env")

    next_login_at = 0.0                          # login tidak boleh sebelum waktu ini (monotonic)
    login_fails = 0                              # jumlah siklus login gagal beruntun
    prev_state = None                            # status sebelumnya (untuk deteksi perubahan)
    state_since = time.monotonic()               # kapan status sekarang dimulai (monotonic)
    last_still = 0.0                             # kapan terakhir log "status masih ..." (monotonic)
    log.info("mulai. login otomatis WMS; probe=%ds percobaan=%dx", PROBE_INTERVAL, WMS_TRIES)

    while True:                                  # loop pemantauan tanpa henti
        try:
            now = time.monotonic()               # waktu sekarang untuk semua timer dalam proses
            state, r, el = check()               # cek status koneksi

            if state != prev_state:              # status berubah
                extra = ""                       # keterangan tambahan untuk status unknown
                if state == "unknown" and r is not None:
                    loc = r.headers.get("Location", "-").split("?")[0][:80]    # tujuan redirect tanpa query (hindari token)
                    extra = f" (http={r.status_code} location={loc} len={len(r.content)})"   # petunjuk diagnosa
                log.info("status: %s -> %s%s; status sebelumnya bertahan %d detik",
                         prev_state or "-", state, extra, now - state_since)
                prev_state, state_since, last_still = state, now, now    # reset penanda status
            elif state != "online" and now - last_still >= STILL_EVERY:  # status bukan online & lama sama
                tail = (f"; login berikutnya {max(0, next_login_at - now):.0f} detik lagi"
                        if state == "portal" else "")
                log.info("status masih %s sejak %d detik lalu%s", state, now - state_since, tail)
                last_still = now

            if state == "online":                # semua normal
                login_fails = 0                  # reset hitungan gagal login

            elif state == "portal" and now >= next_login_at:   # dicegat portal dan sudah boleh login
                log.info("dicegat portal WMS, mencoba login")
                res = wms_login(os.environ["WMS_PASS"])
                if res == "ok":
                    login_fails = 0
                elif res == "changed":           # halaman login berubah: istirahat lama
                    log.error("halaman login WMS berubah; login berikutnya >= %d menit lagi",
                              WMS_CHANGED_REST // 60)
                    next_login_at = time.monotonic() + WMS_CHANGED_REST
                else:                            # gagal biasa: backoff eksponensial
                    login_fails += 1
                    wait = min(LOGIN_BACKOFF_BASE * 2 ** (login_fails - 1), LOGIN_BACKOFF_MAX)
                    next_login_at = time.monotonic() + wait
                    log.warning("login WMS gagal (beruntun: %d); login berikutnya >= %d detik lagi",
                                login_fails, wait)

            # state down/unknown: tidak ada tindakan di sini (sengaja; program ini hanya login ke portal)

            time.sleep(PROBE_INTERVAL)           # jeda sebelum siklus berikutnya

        except KeyboardInterrupt:                # Ctrl+C atau SIGTERM (lihat _term)
            log.info("dihentikan (SIGTERM/Ctrl+C)")
            raise                                # teruskan agar main() keluar rapi
        except Exception as e:                  # jangan cetak pesan error: bisa memuat token di URL
            tb = traceback.extract_tb(e.__traceback__)[-1]     # frame terakhir saja
            log.error("error tak terduga: %s di %s:%d", type(e).__name__, tb.name, tb.lineno)
            time.sleep(PROBE_INTERVAL)           # tahan agar tidak menghujani log


def _term(signum, frame):
    raise KeyboardInterrupt                     # systemd stop -> keluar rapi + tercatat di log


def main():
    setup_logging()                              # siapkan log dulu
    load_env()                                   # muat .env
    if "--check" in sys.argv:                    # mode cek sekali, tanpa login
        state, _, el = check()
        print(f"status: {state}  http={el * 1000:.0f}ms")
        return
    lock = acquire_lock()                       # noqa: F841 (dipegang selama proses hidup)
    signal.signal(signal.SIGTERM, _term)         # ubah SIGTERM jadi KeyboardInterrupt
    try:
        run()                                    # jalankan loop utama
    except KeyboardInterrupt:
        pass                                     # keluar bersih


if __name__ == "__main__":
    main()
