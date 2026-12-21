#!/usr/bin/env python3
"""
main.py  -  Robot Pengenal Objek dengan YOLO (Robot Bela Negara BNU Gen 2, ESP32)
==============================================================================
Robot MAJU terus. Begitu objek TARGET ter-scan di depan kamera -> robot BERHENTI.

  control.py       -> AI kendali (serial ESP32 + keputusan maju/berhenti)
  surveillance.py  -> AI surveillance (catat objek yang ter-scan, snapshot, CSV)
  main.py          -> kamera + YOLO, memanggil keduanya

Contoh:
  python main.py --target tas,kursi
  python main.py --target botol,hp
  python main.py --target laptop,meja --latch
  python main.py --target tas --port COM9
  python main.py --source video.mp4 --no-show        # uji tanpa robot/kamera

Tombol: g=maju  p=standby  r=lanjut  s=snapshot  q/ESC=keluar
"""
import argparse
import sys
import time

import cv2
import numpy as np
from ultralytics import YOLO

from control import Controller, RobotLink, resolve_targets
from surveillance import Surveillance


def draw_box(img, box, label, color, thick=2):
    x1, y1, x2, y2 = map(int, box)
    cv2.rectangle(img, (x1, y1), (x2, y2), color, thick)
    (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
    cv2.rectangle(img, (x1, max(0, y1 - th - 6)), (x1 + tw + 4, y1), color, -1)
    cv2.putText(img, label, (x1 + 2, max(10, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX,
                0.5, (255, 255, 255), 1, cv2.LINE_AA)


def open_camera(src, width, height, backend):
    """Buka kamera. Di Windows coba DirectShow dulu (lebih stabil dari MSMF)."""
    if not isinstance(src, int):          # video / URL
        return cv2.VideoCapture(src)
    order = []
    if sys.platform == "win32" and backend in ("auto", "dshow"):
        order.append(("DSHOW", cv2.CAP_DSHOW))
    if backend in ("auto", "msmf") or sys.platform != "win32":
        order.append(("DEFAULT", cv2.CAP_ANY))
    for name, api in order:
        cap = cv2.VideoCapture(src, api)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        ok = False
        for _ in range(30):               # kamera butuh waktu pemanasan
            ok, _f = cap.read()
            if ok:
                break
            time.sleep(0.1)
        if ok:
            print(f"[KAMERA] terbuka dengan backend {name}")
            return cap
        cap.release()
        print(f"[KAMERA] backend {name} gagal membaca gambar, coba yang lain ...")
    return None


def main():
    ap = argparse.ArgumentParser(description="Robot YOLO: berhenti saat objek target ter-scan")
    ap.add_argument("--target", default="tas,kursi",
                    help="objek pemicu BERHENTI, pisah koma (tas,kursi,meja,botol,hp,laptop,gelas,...)")
    ap.add_argument("--model", default="yolo11n.pt", help="bobot YOLO (yolo11n.pt / yolov8n.pt / best.pt)")
    ap.add_argument("--source", default="0", help="indeks kamera atau path video")
    ap.add_argument("--backend", default="auto", choices=["auto", "dshow", "msmf"],
                    help="backend kamera Windows (auto = coba dshow lalu msmf)")
    ap.add_argument("--width", type=int, default=640)
    ap.add_argument("--height", type=int, default=480)
    ap.add_argument("--imgsz", type=int, default=640)
    ap.add_argument("--conf", type=float, default=0.35, help="ambang keyakinan")
    ap.add_argument("--min-area", type=float, default=0.02,
                    help="luas kotak minimum (rasio frame) agar dianggap 'di depan'")
    ap.add_argument("--center", type=float, default=0.8,
                    help="lebar zona depan (rasio lebar frame, di tengah)")
    ap.add_argument("--stop-frames", type=int, default=2, help="frame berturut-turut sebelum berhenti")
    ap.add_argument("--resume-delay", type=float, default=3.0, help="detik objek hilang sebelum maju lagi")
    ap.add_argument("--latch", action="store_true", help="tetap berhenti sampai tombol 'r'")
    ap.add_argument("--autostart", action="store_true", help="langsung maju tanpa menekan 'g'")
    ap.add_argument("--port", default=None, help="port serial manual, mis. COM9 atau /dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--absent-frames", type=int, default=15,
                    help="frame tanpa kelas X sebelum kelas X dianggap hilang (surveillance)")
    ap.add_argument("--out", default="log_uji", help="folder keluaran CSV + snapshot")
    ap.add_argument("--no-show", action="store_true", help="tanpa jendela video")
    ap.add_argument("--max-frames", type=int, default=0, help="0 = tanpa batas")
    args = ap.parse_args()

    print(f"[MODEL] memuat {args.model} ...")
    model = YOLO(args.model)
    targets = resolve_targets(model.names, args.target)
    if not targets:
        sys.exit("Tidak ada target valid. Periksa --target.")
    print(f"[TARGET] robot berhenti bila melihat: {targets}")

    ctrl = Controller(targets, args.min_area, args.center, args.stop_frames,
                      args.resume_delay, args.latch, args.autostart)
    surv = Surveillance(args.out, args.absent_frames)
    link = RobotLink()
    link.connect(args.port, args.baud)
    mode_txt = "DRY-RUN" if link.dry_run else link.port

    src = int(args.source) if args.source.isdigit() else args.source
    cap = open_camera(src, args.width, args.height, args.backend)
    if cap is None or not cap.isOpened():
        link.close()
        surv.close()
        sys.exit("\nKamera tidak bisa menghasilkan gambar. Coba: tutup aplikasi lain yang memakai kamera "
                 "(Camera, Zoom, Teams, browser), cek izin kamera di Settings > Privacy & security > Camera, "
                 "atau coba --source 1 / --source 2.")
    is_live = isinstance(src, int) or str(src).startswith("http")
    fail_count = 0

    infer_list, reaction_list = [], []
    frame_no, n_stops = 0, 0
    t_start = t_prev = time.time()
    print("\nTombol: g=maju  p=standby  r=lanjut  s=snapshot  q=keluar")
    print(f"Status awal: {ctrl.state}" + ("  (tekan 'g' untuk mulai maju)" if ctrl.state == "STANDBY" else ""))

    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                if is_live and fail_count < 30:   # kamera sesekali gagal, coba lagi
                    fail_count += 1
                    time.sleep(0.05)
                    continue
                print("[KAMERA] frame habis / gagal dibaca.")
                break
            fail_count = 0
            t_cap = time.time()
            t_rel = t_cap - t_start
            frame_no += 1
            H, W = frame.shape[:2]

            # --- YOLO (sekali per frame, dipakai kendali DAN surveillance) ---
            t0 = time.perf_counter()
            res = model.predict(frame, imgsz=args.imgsz, conf=args.conf, verbose=False)[0]
            infer_ms = (time.perf_counter() - t0) * 1000
            if frame_no > 1:  # frame pertama = pemanasan model
                infer_list.append(infer_ms)

            dets = []
            for b in res.boxes:
                x1, y1, x2, y2 = b.xyxy[0].tolist()
                dets.append(dict(name=model.names[int(b.cls[0])], conf=float(b.conf[0]),
                                 box=(x1, y1, x2, y2),
                                 area=((x2 - x1) * (y2 - y1)) / (W * H),
                                 cx=((x1 + x2) / 2) / W))

            # --- KENDALI ---
            cmd, event = ctrl.update(dets, t_cap)
            link.send(cmd)
            t_sent = time.time()

            # --- gambar kotak ---
            vis = frame.copy()
            for d in dets:
                draw_box(vis, d["box"], f"{d['name']} {d['conf']:.2f}",
                         (0, 0, 220) if d["name"] in ctrl.targets else (0, 170, 0),
                         3 if d is ctrl.cand else 2)

            # --- SURVEILLANCE + LOG ---
            surv.update(dets, vis, t_rel, frame_no)
            if event == "STOP":
                info = ctrl.stop_info
                reaksi = (t_sent - info["t_first"]) * 1000
                reaction_list.append(reaksi)
                n_stops += 1
                surv.log_stop(t_rel, info["d"], vis)
                print(f"[BERHENTI #{n_stops}] {info['d']['name']} conf={info['d']['conf']:.2f} "
                      f"reaksi={reaksi:.0f} ms")
            elif event == "RESUME":
                surv.log_resume(t_rel)

            # --- tampilan ---
            now = time.time()
            fps = 1.0 / max(now - t_prev, 1e-6)
            t_prev = now
            if not args.no_show:
                col = {"MAJU": (0, 200, 0), "BERHENTI": (0, 0, 230), "STANDBY": (0, 180, 230)}[ctrl.state]
                zx1, zx2 = int(ctrl.x_lo * W), int(ctrl.x_hi * W)
                cv2.line(vis, (zx1, 0), (zx1, H), (200, 200, 200), 1)
                cv2.line(vis, (zx2, 0), (zx2, H), (200, 200, 200), 1)
                cv2.rectangle(vis, (0, 0), (W, 70), (30, 30, 30), -1)
                cv2.putText(vis, f"{ctrl.state}  cmd={cmd}  [{mode_txt}]", (8, 20),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, col, 2, cv2.LINE_AA)
                cv2.putText(vis, f"FPS {fps:4.1f}  infer {infer_ms:4.1f} ms  stop#{n_stops}  "
                                 f"muncul#{surv.n_events}  target={','.join(targets)}", (8, 42),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1, cv2.LINE_AA)
                hint, hcol = "", (255, 255, 255)
                if ctrl.state == "STANDBY":
                    hint, hcol = "STANDBY - tekan 'g' agar robot maju", (0, 200, 255)
                elif ctrl.note:
                    hint, hcol = ctrl.note, (0, 200, 255)
                elif not dets:
                    hint = "tidak ada objek terdeteksi"
                if hint:
                    cv2.putText(vis, hint, (8, 62), cv2.FONT_HERSHEY_SIMPLEX, 0.5, hcol, 1, cv2.LINE_AA)
                cv2.imshow("Robot YOLO - tekan q untuk keluar", vis)
                k = cv2.waitKey(1) & 0xFF
                if k in (ord("q"), 27):
                    break
                elif k == ord("g"):
                    ctrl.key_go()
                elif k == ord("p"):
                    ctrl.key_standby()
                elif k == ord("r"):
                    ctrl.key_resume()
                elif k == ord("s"):
                    surv.manual_snapshot(vis, t_rel)
            if args.max_frames and frame_no >= args.max_frames:
                break
    except KeyboardInterrupt:
        pass
    finally:
        link.close()   # kirim '0' agar robot pasti berhenti
        cap.release()
        cv2.destroyAllWindows()
        surv.close()

    print("\n" + "=" * 50)
    print(f"Frame {frame_no} | durasi {time.time() - t_start:.1f} s | target: {', '.join(targets)} | {mode_txt}")
    if infer_list:
        print(f"Inferensi: rata2 {np.mean(infer_list):.1f} ms, median {np.median(infer_list):.1f} ms, "
              f"p95 {np.percentile(infer_list, 95):.1f} ms")
    if reaction_list:
        print(f"Berhenti {n_stops}x | reaksi rata2 {np.mean(reaction_list):.0f} ms")
    print(f"Kejadian MUNCUL: {surv.n_events} dari {len(surv.cls_frames)} kelas")
    print(f"Log CSV: {surv.csv_path}")


if __name__ == "__main__":
    main()
