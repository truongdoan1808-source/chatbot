#!/usr/bin/env python3
"""
Script tự động thu thập số liệu Thí nghiệm 2 (Mic INMP441, FFT 256 điểm, lọc 76 Hz, AGC)
và kiêm luôn độ trễ STT/hành động cho Thí nghiệm 3.
Đặt file này CÙNG THƯ MỤC với nhac_server (11).py rồi chạy:  python ghi_tn2.py
"""
import array
import csv
import json
import math
import os
import shutil
import sys
import time
import urllib.request
import wave

SERVER_URL = "http://localhost:8000/api/stats"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(BASE_DIR, "tn2_mic_fft.csv")
THU_AM_DIR = os.path.join(BASE_DIR, "thu_am")
BACKUP_DIR = os.path.join(BASE_DIR, "thu_am_tn2")

RES_LABEL = {
    0: "DAT",
    1: "QUA_NGAN",
    2: "QUA_NHO(<800)",
    3: "CAT_NGON(>=32000)",
    4: "NGOAI_DAI(ratio<0.55)",
}

SCENARIOS = {
    "A": ("Im lang (phong yen tinh, khong noi)", 5),
    "B": ("Tieng on ngoai dai (quat/go ban/tieng u/rit, khong noi)", 5),
    "C": ("Qua to / thoi gio sat mic (2-3 cm)", 5),
    "D": ("Noi nho / xa mic (60-80 cm, kich hoat AGC)", 5),
    "E": ("Noi chuan (20-30 cm, cau lenh that)", 10),
}

CSV_HEADER = [
    "thoi_gian", "kich_ban", "lan_thu", "ghi_chu",
    "peak_esp", "dur_ms", "res", "res_mo_ta",
    "ratio_fft", "peak_hz", "centroid_hz", "bands_16",
    "p98_truoc_agc", "gain_agc",
    "goc_peak", "goc_rms_db", "loc_peak", "loc_rms_db", "kd_peak", "kd_rms_db",
    "giam_duoi_80hz_db", "wav_stamp",
    "stt_text", "stt_ms", "total_ms", "action",
]


def fetch_stats():
    with urllib.request.urlopen(SERVER_URL, timeout=3) as r:
        return json.loads(r.read().decode("utf-8"))


def wav_metrics(wav_path):
    if not os.path.exists(wav_path):
        return None
    try:
        with wave.open(wav_path, "rb") as wf:
            rate = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        s = array.array("h")
        s.frombytes(raw)
        n = len(s)
        if n == 0:
            return None
        peak = max(abs(x) for x in s)
        rms = math.sqrt(sum(x * x for x in s) / n)
        rms_db = round(20.0 * math.log10(max(rms, 1.0) / 32768.0), 2)

        # Năng lượng thành phần tần số thấp (<= 80 Hz) trên tối đa 1 giây giữa đoạn thu
        mid = max(0, (n - rate) // 2)
        seg = s[mid:mid + min(n, rate)]
        m = len(seg)
        low_e = 0.0
        for hz in range(10, 81, 10):
            w = 2.0 * math.pi * hz / rate
            re = sum(seg[k] * math.cos(w * k) for k in range(0, m, 2))
            im = sum(seg[k] * math.sin(w * k) for k in range(0, m, 2))
            low_e += (re * re + im * im) / max(1, m * m)
        return {"peak": int(peak), "rms_db": rms_db, "low_e": low_e}
    except Exception:
        return None


def latest_wav_stamp():
    if not os.path.isdir(THU_AM_DIR):
        return ""
    stamps = sorted({f[:15] for f in os.listdir(THU_AM_DIR) if f.endswith("_3_khuech_dai.wav")})
    return stamps[-1] if stamps else ""


def backup_and_measure_wav(stamp, scenario, trial_idx):
    if not stamp:
        return {}, ""
    p1 = os.path.join(THU_AM_DIR, f"{stamp}_1_goc.wav")
    p2 = os.path.join(THU_AM_DIR, f"{stamp}_2_loc.wav")
    p3 = os.path.join(THU_AM_DIR, f"{stamp}_3_khuech_dai.wav")
    os.makedirs(BACKUP_DIR, exist_ok=True)
    for tag, src in (("1_goc", p1), ("2_loc", p2), ("3_khuech_dai", p3)):
        if os.path.exists(src):
            dst = os.path.join(BACKUP_DIR, f"{scenario}{trial_idx:02d}_{stamp}_{tag}.wav")
            try:
                shutil.copy2(src, dst)
            except OSError:
                pass
    m1, m2, m3 = wav_metrics(p1), wav_metrics(p2), wav_metrics(p3)
    out = {}
    if m1:
        out["goc_peak"], out["goc_rms_db"] = m1["peak"], m1["rms_db"]
    if m2:
        out["loc_peak"], out["loc_rms_db"] = m2["peak"], m2["rms_db"]
    if m3:
        out["kd_peak"], out["kd_rms_db"] = m3["peak"], m3["rms_db"]
    if m1 and m2 and m1["low_e"] > 0:
        out["giam_duoi_80hz_db"] = round(10.0 * math.log10(max(m2["low_e"], 1e-12) / m1["low_e"]), 2)
    return out, stamp


def ensure_csv():
    if not os.path.exists(CSV_PATH):
        with open(CSV_PATH, "w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow(CSV_HEADER)


def append_row(row_dict):
    ensure_csv()
    with open(CSV_PATH, "a", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerow([row_dict.get(k, "") for k in CSV_HEADER])


def main():
    print("=" * 70)
    print("  TU DONG GHI SO LIEU THI NGHIEM 2: MIC INMP441 - FFT 256 - AGC")
    print("=" * 70)
    try:
        st = fetch_stats()
    except Exception as e:
        print(f"[LOI] Khong ket noi duoc {SERVER_URL}: {e}")
        print("Hay chay nhac_server (11).py truoc roi chay lai script nay.")
        sys.exit(1)

    last_rec_at = (st.get("rec") or {}).get("at") or 0
    last_stt_at = (st.get("stt") or {}).get("at") or 0
    prev_stamp = latest_wav_stamp()
    print(f"[OK] Da ket noi may chu. File xuat: {CSV_PATH}")
    print(f"[OK] File WAV se tu dong sao luu vao: {BACKUP_DIR}\n")

    while True:
        print("-" * 70)
        print("Chon kich ban do (nhap A / B / C / D / E, hoac Q de thoat):")
        for k, (desc, n_def) in SCENARIOS.items():
            print(f"  {k}: {desc}  [mac dinh {n_def} lan]")
        sc = input(">> Nhap ma kich ban [A/B/C/D/E/Q]: ").strip().upper()
        if sc == "Q":
            print(f"Da xong! Mo file {CSV_PATH} va gui len de phan tich + lam bao cao Word.")
            break
        if sc not in SCENARIOS:
            print("Ma khong hop le, vui long nhap A, B, C, D, E hoac Q.")
            continue

        desc, default_n = SCENARIOS[sc]
        n_str = input(f">> So lan do cho kich ban {sc} (Enter = {default_n}): ").strip()
        n_target = int(n_str) if n_str.isdigit() and int(n_str) > 0 else default_n
        note = input(">> Ghi chu moi truong/khoang cach (Enter de bo qua): ").strip()

        print(f"\n>>> BAT DAU KICH BAN {sc}: {desc} ({n_target} lan)")
        print("    Hay giu nut TALK ~3 giay tren ESP32 cho moi lan thu (Ctrl+C de dung som).\n")

        done = 0
        try:
            while done < n_target:
                time.sleep(0.35)
                try:
                    st = fetch_stats()
                except Exception:
                    continue
                rec = st.get("rec") or {}
                rec_at = rec.get("at") or 0
                if rec_at <= last_rec_at:
                    continue

                last_rec_at = rec_at
                done += 1
                res = rec.get("res")
                peak = rec.get("peak")
                dur = rec.get("dur")
                ratio = rec.get("ratio")
                hz = rec.get("hz")
                cen = rec.get("cen")
                bands = ";".join(str(x) for x in (rec.get("b") or []))

                stt_text = stt_ms = total_ms = action = p98 = gain = ""
                wav_info = {}
                wav_stamp = ""

                if res == 0:
                    print(f"  [{sc}{done:02d}/{n_target:02d}] ESP32 DAT (peak={peak}, ratio={ratio}) -> dang cho PC loc + AGC + Whisper...", end="", flush=True)
                    t_wait = time.time()
                    got_stt = False
                    while time.time() - t_wait < 14.0:
                        time.sleep(0.4)
                        try:
                            st2 = fetch_stats()
                        except Exception:
                            continue
                        stt = st2.get("stt") or {}
                        mic = st2.get("mic") or {}
                        cur_stamp = latest_wav_stamp()
                        if (stt.get("at") or 0) > last_stt_at and stt.get("total_ms") is not None:
                            last_stt_at = stt.get("at")
                            stt_text = stt.get("text", "")
                            stt_ms = stt.get("ms", "")
                            total_ms = stt.get("total_ms", "")
                            action = stt.get("action", "")
                            p98 = stt.get("p98", "")
                            gain = stt.get("gain", mic.get("gain", ""))
                            if cur_stamp and cur_stamp != prev_stamp:
                                prev_stamp = cur_stamp
                                wav_info, wav_stamp = backup_and_measure_wav(cur_stamp, sc, done)
                            got_stt = True
                            break
                        elif cur_stamp and cur_stamp != prev_stamp and (time.time() - t_wait > 4.0):
                            # Trường hợp WAV đã lưu nhưng STT chậm/rỗng
                            prev_stamp = cur_stamp
                            wav_info, wav_stamp = backup_and_measure_wav(cur_stamp, sc, done)
                            p98 = stt.get("p98", "")
                            gain = mic.get("gain", "")
                    print(" XONG!")
                    if not got_stt:
                        print("    (Luu y: het thoi gian cho STT, da ghi phan ESP32/WAV)")
                else:
                    print(f"  [{sc}{done:02d}/{n_target:02d}] BI LOAI: res={res} ({RES_LABEL.get(res, res)}) | peak={peak} | ratio={ratio} | hz={hz} | cen={cen}")

                row = {
                    "thoi_gian": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "kich_ban": sc,
                    "lan_thu": done,
                    "ghi_chu": note,
                    "peak_esp": peak,
                    "dur_ms": dur,
                    "res": res,
                    "res_mo_ta": RES_LABEL.get(res, str(res)),
                    "ratio_fft": ratio,
                    "peak_hz": hz,
                    "centroid_hz": cen,
                    "bands_16": bands,
                    "p98_truoc_agc": p98,
                    "gain_agc": gain,
                    "goc_peak": wav_info.get("goc_peak", ""),
                    "goc_rms_db": wav_info.get("goc_rms_db", ""),
                    "loc_peak": wav_info.get("loc_peak", ""),
                    "loc_rms_db": wav_info.get("loc_rms_db", ""),
                    "kd_peak": wav_info.get("kd_peak", ""),
                    "kd_rms_db": wav_info.get("kd_rms_db", ""),
                    "giam_duoi_80hz_db": wav_info.get("giam_duoi_80hz_db", ""),
                    "wav_stamp": wav_stamp,
                    "stt_text": stt_text,
                    "stt_ms": stt_ms,
                    "total_ms": total_ms,
                    "action": action,
                }
                append_row(row)
                if res == 0:
                    print(f"           p98={p98}, AGC=x{gain}, giam<80Hz={wav_info.get('giam_duoi_80hz_db', '?')} dB, STT={stt_ms}ms, text={stt_text!r}")
        except KeyboardInterrupt:
            print("\n[Tam dung kich ban hien tai]")


if __name__ == "__main__":
    main()
