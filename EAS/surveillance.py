#!/usr/bin/env python3
"""
surveillance.py  -  AI untuk SURVEILLANCE
=========================================
Memakai hasil deteksi YOLO yang sama dengan kendali (tanpa inferensi kedua):
  - mencatat kejadian MUNCUL untuk SEMUA kelas yang ter-scan
  - menyimpan snapshot beranotasi
  - menulis SATU file CSV:  events_<tanggal>_<jam>.csv
    kolom: t_s, event, class, conf, snapshot
"""
import csv
from datetime import datetime
from pathlib import Path

import cv2


class Surveillance:
    def __init__(self, out_dir="log_uji", absent_frames=15):
        self.stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.out = Path(out_dir)
        (self.out / "snapshots").mkdir(parents=True, exist_ok=True)
        self.csv_path = self.out / f"events_{self.stamp}.csv"
        self._f = open(self.csv_path, "w", newline="", encoding="utf-8")
        self._w = csv.writer(self._f)
        self._w.writerow(["t_s", "event", "class", "conf", "snapshot"])
        self.absent_frames = absent_frames
        self.active = {}        # kelas -> frame terakhir terlihat
        self.cls_frames = {}    # kelas -> jumlah frame terlihat
        self.cls_events = {}    # kelas -> jumlah kejadian MUNCUL
        self.n_events = 0

    def _snap(self, img, t_rel, name, tag=""):
        rel = f"snapshots/{self.stamp}_{t_rel:07.2f}_{tag}{name.replace(' ', '_')}.jpg"
        cv2.imwrite(str(self.out / rel), img)
        return rel

    def update(self, dets, vis, t_rel, frame_no):
        """Catat kelas yang baru muncul. `vis` = frame yang sudah digambari kotak."""
        counts = {}
        for d in dets:
            counts[d["name"]] = counts.get(d["name"], 0) + 1
        for name in counts:
            self.cls_frames[name] = self.cls_frames.get(name, 0) + 1
            if name not in self.active:
                best = max(d["conf"] for d in dets if d["name"] == name)
                snap = self._snap(vis, t_rel, name)
                self._w.writerow([f"{t_rel:.2f}", "MUNCUL", name, f"{best:.2f}", snap])
                self.cls_events[name] = self.cls_events.get(name, 0) + 1
                self.n_events += 1
            self.active[name] = frame_no
        for name in [k for k, v in self.active.items() if frame_no - v >= self.absent_frames]:
            del self.active[name]
        self._f.flush()
        return counts

    def log_stop(self, t_rel, det, vis):
        snap = self._snap(vis, t_rel, det["name"], tag="BERHENTI_")
        self._w.writerow([f"{t_rel:.2f}", "BERHENTI", det["name"], f"{det['conf']:.2f}", snap])
        self._f.flush()

    def log_resume(self, t_rel):
        self._w.writerow([f"{t_rel:.2f}", "MAJU", "", "", ""])
        self._f.flush()

    def manual_snapshot(self, vis, t_rel):
        return self._snap(vis, t_rel, "manual", tag="")

    def close(self):
        self._f.close()
