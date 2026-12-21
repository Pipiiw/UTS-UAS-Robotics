#!/usr/bin/env python3
"""
control.py  -  AI untuk KENDALI robot
=====================================
Isi:
  - RobotLink   : koneksi serial ke ESP32 (firmware asli Robot_eas.ino)
                  '1' = maju, '0' = berhenti, 115200 baud
  - Controller  : logika keputusan maju/berhenti dari hasil deteksi YOLO
  - resolve_targets : ubah nama objek (tas, kursi, ...) menjadi kelas COCO
"""
import time

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # tetap bisa jalan sebagai DRY-RUN
    serial = None

# Nama objek (Indonesia) -> kelas COCO
ALIAS = {
    "tas": ["backpack", "handbag", "suitcase"],
    "ransel": ["backpack"],
    "koper": ["suitcase"],
    "kursi": ["chair"],
    "meja": ["dining table"],
    "botol": ["bottle"],
    "hp": ["cell phone"],
    "handphone": ["cell phone"],
    "ponsel": ["cell phone"],
    "laptop": ["laptop"],
    "gelas": ["cup"],
    "orang": ["person"],
    "manusia": ["person"],
    "sofa": ["couch"],
    "tv": ["tv"],
    "buku": ["book"],
}
# COCO TIDAK punya kelas ini -> perlu pelatihan model sendiri
NOT_IN_COCO = {"sepatu", "shoe", "shoes", "sandal"}

# VID chip USB-serial yang umum di ESP32 (CP210x, CH340, FTDI, Espressif)
KNOWN_VIDS = {0x10C4, 0x1A86, 0x0403, 0x303A}


def resolve_targets(names_map, raw):
    """'tas,kursi' -> ['backpack','handbag','suitcase','chair'] (hanya yang dikenal model)."""
    name2id = {v: k for k, v in names_map.items()}
    out = []
    for t in raw.split(","):
        t = t.strip().lower().replace("_", " ")
        if not t:
            continue
        if t in NOT_IN_COCO:
            print(f"[TARGET] '{t}' tidak ada di COCO -> perlu model hasil training sendiri (lihat --model).")
            continue
        for c in ALIAS.get(t, [t]):
            if c in name2id:
                out.append(c)
            else:
                print(f"[TARGET] kelas '{c}' tidak dikenal model, dilewati.")
    return sorted(set(out))


# ----------------------------------------------------------------------------
# Serial ke ESP32
# ----------------------------------------------------------------------------
class RobotLink:
    """Kirim perintah 1 byte. Dikirim saat berubah + heartbeat berkala."""

    def __init__(self, heartbeat=0.3):
        self.ser = None
        self.port = None
        self.heartbeat = heartbeat
        self.writes = 0
        self.last_cmd = None
        self.last_time = 0.0
        self.last_ack = ""

    @property
    def dry_run(self):
        return self.ser is None

    @staticmethod
    def find_port():
        if serial is None:
            return None
        best, best_score = None, 0
        for p in serial.tools.list_ports.comports():
            text = f"{p.description} {p.hwid}".lower()
            if "bluetooth" in text or "bth" in text:
                continue
            score = 0
            if p.vid in KNOWN_VIDS:
                score += 10
            if any(k in text for k in ("cp210", "ch340", "ch910", "ftdi", "usb serial", "usbserial")):
                score += 5
            if score > best_score:
                best, best_score = p.device, score
        return best

    def connect(self, port=None, baud=115200):
        if serial is None:
            print("[SERIAL] pyserial belum terpasang -> DRY-RUN")
            return
        port = port or self.find_port()
        if not port:
            print("[SERIAL] ESP32 tidak ditemukan -> DRY-RUN (perintah hanya ditampilkan)")
            for p in serial.tools.list_ports.comports():
                print(f"         tersedia: {p.device} - {p.description}")
            return
        try:
            self.ser = serial.Serial(port, baud, timeout=0.01)
            self.port = port
            time.sleep(2.0)  # ESP32 reset saat port dibuka
            self.ser.reset_input_buffer()
            print(f"[SERIAL] terhubung ke {port} @ {baud}")
        except Exception as e:  # noqa: BLE001
            self.ser = None
            print(f"[SERIAL] gagal membuka {port}: {e} -> DRY-RUN")

    def send(self, cmd):
        """Return True bila byte benar-benar ditulis (berubah / heartbeat)."""
        now = time.time()
        if cmd == self.last_cmd and (now - self.last_time) < self.heartbeat:
            return False
        if self.ser is not None:
            try:
                self.ser.write(cmd.encode())
            except Exception as e:  # noqa: BLE001
                print(f"[SERIAL] error tulis: {e}")
                self.ser = None
        self.writes += 1
        self.last_cmd, self.last_time = cmd, now
        self._read_ack()
        return True

    def _read_ack(self):
        if self.ser is None:
            return
        try:
            data = self.ser.read(self.ser.in_waiting or 0)
            if data:
                lines = data.decode(errors="ignore").strip().splitlines()
                if lines:
                    self.last_ack = lines[-1].strip()
        except Exception:  # noqa: BLE001
            pass

    def close(self):
        for _ in range(3):  # pastikan robot berhenti
            if self.ser is not None:
                try:
                    self.ser.write(b"0")
                    time.sleep(0.05)
                except Exception:  # noqa: BLE001
                    pass
        if self.ser is not None:
            self.ser.close()


# ----------------------------------------------------------------------------
# Logika keputusan
# ----------------------------------------------------------------------------
class Controller:
    """
    Status: STANDBY -> MAJU <-> BERHENTI
    Berhenti bila objek target ada di zona depan, cukup besar, dan terlihat
    selama `stop_frames` frame berturut-turut. Maju lagi setelah objek hilang
    `resume_delay` detik (kecuali mode latch).
    """

    def __init__(self, targets, min_area=0.03, center=0.8, stop_frames=2,
                 resume_delay=3.0, latch=False, autostart=False):
        self.targets = set(targets)
        self.min_area = min_area
        self.x_lo, self.x_hi = 0.5 - center / 2, 0.5 + center / 2
        self.stop_frames = stop_frames
        self.resume_delay = resume_delay
        self.latch = latch
        self.state = "MAJU" if autostart else "STANDBY"
        self.stop_streak = 0
        self.t_first = None
        self.clear_since = None
        self.cand = None          # target terpilih pada frame ini
        self.note = ""            # alasan target belum memicu berhenti
        self.stop_info = None     # info kejadian berhenti terakhir

    def _find_candidate(self, dets):
        good, self.note = [], ""
        for d in dets:
            if d["name"] not in self.targets:
                continue
            if d["area"] < self.min_area:
                self.note = f"{d['name']} terlihat tapi terlalu kecil ({d['area']*100:.1f}% < {self.min_area*100:.0f}%)"
            elif not (self.x_lo <= d["cx"] <= self.x_hi):
                self.note = f"{d['name']} terlihat tapi di luar zona depan"
            else:
                good.append(d)
        return max(good, key=lambda d: d["area"]) if good else None

    def update(self, dets, t_cap):
        """Return (perintah, kejadian). kejadian: None | 'STOP' | 'RESUME'."""
        self.cand = cand = self._find_candidate(dets)
        event = None
        if self.state == "MAJU":
            if cand:
                if self.stop_streak == 0:
                    self.t_first = t_cap
                self.stop_streak += 1
                if self.stop_streak >= self.stop_frames:
                    self.state = "BERHENTI"
                    self.clear_since = None
                    self.stop_info = dict(d=cand, t_first=self.t_first)
                    event = "STOP"
            else:
                self.stop_streak, self.t_first = 0, None
        elif self.state == "BERHENTI":
            if cand:
                self.clear_since = None
            else:
                self.clear_since = self.clear_since or t_cap
                if not self.latch and (t_cap - self.clear_since) >= self.resume_delay:
                    self._go()
                    event = "RESUME"
        return ("1" if self.state == "MAJU" else "0"), event

    def _go(self):
        self.state, self.stop_streak, self.t_first = "MAJU", 0, None

    # tombol manual
    def key_go(self):
        if self.state == "STANDBY":
            self._go()

    def key_standby(self):
        self.state = "STANDBY"

    def key_resume(self):
        if self.state == "BERHENTI":
            self._go()
