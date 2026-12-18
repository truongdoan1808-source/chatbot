#!/usr/bin/env python3
"""
Script tự động thu thập số liệu Thí nghiệm 3:
  Phần 1: Đường ra âm thanh (MP3 -> Gain phần mềm -> MAX98357A -> Loa) & Dòng theo mức âm lượng
  Phần 2: Nút bấm vật lý (TALK, VOL+, VOL-) & Bộ lọc chống dội 15 ms (1 kHz)
Đặt file này CÙNG THƯ MỤC với nhac_server (11).py rồi chạy:  python ghi_tn3.py
"""
import csv
import json
import math
import os
import sys
import time
import urllib.request

SERVER_URL = "http://localhost:8000/api/stats"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_AUD = os.path.join(BASE_DIR, "tn3_am_thanh_ra.csv")
CSV_BTN = os.path.join(BASE_DIR, "tn3_nut_bam.csv")

BTN_NAMES = {0: "TALK", 1: "VOL+", 2: "VOL-"}
HOLD_MS = 450
MAX98357_GAIN_DB = 9.0

AUD_HEADER = [
    "thoi_gian", "vol", "gain_ly_thuyet", "gain_ly_thuyet_db",
    "pp", "pr", "qp", "qr",
    "pre_peak_db", "pre_rms_db", "post_peak_db", "post_rms_db",
    "gain_do_rms_db", "sai_so_gain_db", "tong_gain_uoc_tinh_db",
    "headroom_db", "clipped",
    "v_pin", "i_ma", "rssi_dbm", "free_heap", "state",
]

BTN_HEADER = [
    "thoi_gian", "loai_su_kien", "nut_id", "ten_nut",
    "thoi_gian_giu_ms", "so_lan_nay", "phan_loai",
    "tong_talk", "tong_vol_up", "tong_vol_down",
    "tong_bounce", "tong_glitch",
]


def fetch_stats():
    with urllib.request.urlopen(SERVER_URL, timeout=3) as r:
        return json.loads(r.read().decode("utf-8"))


def to_db(v):
    if v is None or v <= 0:
        return None
    return 20.0 * math.log10(v / 32768.0)


def ensure_csv(path, header):
    if not os.path.exists(path):
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow(header)


def append_csv(path, header, row_dict):
    ensure_csv(path, header)
    with open(path, "a", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerow([row_dict.get(k, "") for k in header])


def run_audio_sweep():
    print("\n" + "=" * 72)
    print("  PHAN 1: DO DUONG RA AM THANH (MP3 -> GAIN PHAN MEM -> MAX98357A)")
    print("=" * 72)
    print("Huong dan:")
    print("  1. Mo 1 bai nhac on dinh tren ESP32 (khong de nhac dung/im lang).")
    print("  2. Quet am luong lan luot qua cac muc vol = 1 -> 10 (bang nut VOL+/VOL- hoac web).")
    print("  3. O moi muc vol, giu yen ~6-8 giay de script gom >= 3 mau /poll.")
    print("  4. Nhan Ctrl+C khi da du so mau cac muc (1..10) de quay lai menu.\n")

    counts_per_vol = {v: 0 for v in range(0, 11)}
    last_sig = None
    total_saved = 0

    try:
        while True:
            time.sleep(0.5)
            try:
                d = fetch_stats()
            except Exception:
                continue

            aud = d.get("aud") or {}
            tele = d.get("tele") or {}
            ago = aud.get("ago")
            pp, pr, qp, qr = aud.get("pp"), aud.get("pr"), aud.get("qp"), aud.get("qr")
            vol = tele.get("vol")

            if ago is None or ago > 3.5 or pp is None or pr is None or vol is None:
                continue

            ae_head = tuple((aud.get("ae") or [])[:4])
            sig = (vol, pp, pr, qp, qr, ae_head)
            if sig == last_sig:
                continue
            last_sig = sig

            # Bỏ qua cửa sổ gần như im lặng (pr < 50) để không nhiễu phép đo gain RMS
            if pr < 50:
                print(f"  [Bo qua cua so im lang] vol={vol}, pr={pr}")
                continue

            g_th = 0.8 * vol * vol / 100.0
            g_th_db = round(20.0 * math.log10(g_th), 2) if g_th > 0 else ""
            pre_pk_db = round(to_db(pp), 2) if to_db(pp) is not None else ""
            pre_rms_db = round(to_db(pr), 2) if to_db(pr) is not None else ""
            post_pk_db = round(to_db(qp), 2) if to_db(qp) is not None else ""
            post_rms_db = round(to_db(qr), 2) if to_db(qr) is not None else ""

            if pr > 0 and qr is not None and qr > 0:
                g_meas_db = round(20.0 * math.log10(qr / float(pr)), 2)
            else:
                g_meas_db = ""

            err_db = round(g_meas_db - g_th_db, 2) if (g_meas_db != "" and g_th_db != "") else ""
            tot_gain_db = round(g_th_db + MAX98357_GAIN_DB, 2) if g_th_db != "" else ""
            headroom_db = round(-post_pk_db, 2) if post_pk_db != "" else ""
            clipped = 1 if (qp is not None and qp >= 32767) else 0

            row = {
                "thoi_gian": time.strftime("%Y-%m-%d %H:%M:%S"),
                "vol": vol,
                "gain_ly_thuyet": round(g_th, 4),
                "gain_ly_thuyet_db": g_th_db,
                "pp": pp, "pr": pr, "qp": qp, "qr": qr,
                "pre_peak_db": pre_pk_db, "pre_rms_db": pre_rms_db,
                "post_peak_db": post_pk_db, "post_rms_db": post_rms_db,
                "gain_do_rms_db": g_meas_db,
                "sai_so_gain_db": err_db,
                "tong_gain_uoc_tinh_db": tot_gain_db,
                "headroom_db": headroom_db,
                "clipped": clipped,
                "v_pin": tele.get("v", ""),
                "i_ma": tele.get("i", ""),
                "rssi_dbm": tele.get("r", ""),
                "free_heap": tele.get("h", ""),
                "state": tele.get("st", ""),
            }
            append_csv(CSV_AUD, AUD_HEADER, row)
            if 0 <= vol <= 10:
                counts_per_vol[vol] += 1
            total_saved += 1

            prog = " ".join(f"v{v}:{counts_per_vol[v]}" for v in range(1, 11) if counts_per_vol[v] > 0)
            print(
                f"  [#{total_saved:02d}] vol={vol:2d} | G_th={str(g_th_db):>6} dB | G_do={str(g_meas_db):>6} dB "
                f"| err={str(err_db):>5} dB | hdr={str(headroom_db):>5} dB | I={tele.get('i', '?')} mA"
            )
            print(f"        Tien do mau theo vol: {prog}")
    except KeyboardInterrupt:
        print(f"\n[Da luu {total_saved} mau am thanh vao {CSV_AUD}]")


def run_button_test():
    print("\n" + "=" * 72)
    print("  PHAN 2: DO NUT BAM VAT LY & LOC CHONG DOI 15 ms (1 kHz)")
    print("=" * 72)
    print("Goi y thao tac de so lieu dep va day du (tong ~30-35 lan bam):")
    print("  - Bam nhanh VOL+ 10 lan (< 450 ms)")
    print("  - Bam nhanh VOL- 10 lan (< 450 ms)")
    print("  - Bam nhanh TALK  5 lan (< 450 ms, tam dung/phat tiep)")
    print("  - Giu lau  TALK  5 lan (>= 450 ms, khoang 0.8-2.0 giay)")
    print("  - (Tuy chon) Cham luot rat nhe len nut de thu bat xung nhieu < 15 ms (glitch)")
    print("Nhan Ctrl+C khi do xong de quay lai menu.\n")

    st0 = fetch_stats()
    b0 = st0.get("btn") or {}
    now0 = st0.get("now") or time.time()
    # Đánh dấu các sự kiện đã tồn tại trước khi bắt đầu phiên đo
    seen_ev = []
    for e in (b0.get("ev") or []):
        age_s, bid, dur, bn = e
        seen_ev.append((now0 - age_s, bid, dur, bn))

    last_glitch = b0.get("glitch") or 0
    saved_ev = 0

    try:
        while True:
            time.sleep(0.35)
            try:
                d = fetch_stats()
            except Exception:
                continue
            now = d.get("now") or time.time()
            b = d.get("btn") or {}
            cnt = b.get("count") or [0, 0, 0]
            tot_bn = b.get("bounce") or 0
            tot_gl = b.get("glitch") or 0

            # Kiểm tra xung nhiễu glitch mới bị loại
            if tot_gl > last_glitch:
                delta_g = tot_gl - last_glitch
                last_glitch = tot_gl
                for _ in range(delta_g):
                    saved_ev += 1
                    row = {
                        "thoi_gian": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "loai_su_kien": "XUNG_NHIEU_GLITCH",
                        "nut_id": "", "ten_nut": "GLITCH(<15ms)",
                        "thoi_gian_giu_ms": "", "so_lan_nay": "",
                        "phan_loai": "BI_LOAI(<15ms)",
                        "tong_talk": cnt[0], "tong_vol_up": cnt[1], "tong_vol_down": cnt[2],
                        "tong_bounce": tot_bn, "tong_glitch": tot_gl,
                    }
                    append_csv(CSV_BTN, BTN_HEADER, row)
                    print(f"  [#{saved_ev:02d}] XUNG NHIEU BI LOAI (<15 ms)! tong_glitch={tot_gl}")

            # Kiểm tra sự kiện nhấn/nhả hợp lệ mới
            for e in (b.get("ev") or []):
                age_s, bid, dur, bn = e
                t_rel = now - age_s
                # Trùng lặp nếu cùng nút, cùng dur, cùng bounce và thời điểm chênh < 0.7s
                is_dup = any(
                    abs(t_rel - s_t) < 0.7 and bid == s_id and dur == s_dur and bn == s_bn
                    for (s_t, s_id, s_dur, s_bn) in seen_ev
                )
                if is_dup:
                    continue

                seen_ev.append((t_rel, bid, dur, bn))
                if len(seen_ev) > 200:
                    seen_ev = seen_ev[-100:]

                saved_ev += 1
                bname = BTN_NAMES.get(bid, str(bid))
                kind = "GIU_LAU(>=450ms)" if dur >= HOLD_MS else "NHAN_NHANH(<450ms)"
                row = {
                    "thoi_gian": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "loai_su_kien": "NHAN_HOP_LE",
                    "nut_id": bid, "ten_nut": bname,
                    "thoi_gian_giu_ms": dur, "so_lan_nay": bn,
                    "phan_loai": kind,
                    "tong_talk": cnt[0], "tong_vol_up": cnt[1], "tong_vol_down": cnt[2],
                    "tong_bounce": tot_bn, "tong_glitch": tot_gl,
                }
                append_csv(CSV_BTN, BTN_HEADER, row)
                print(
                    f"  [#{saved_ev:02d}] {bname:4s} | giu={dur:4d} ms | nay={bn:2d} | {kind:<18s} "
                    f"| tong=[T:{cnt[0]}, +:{cnt[1]}, -:{cnt[2]}] bn={tot_bn} gl={tot_gl}"
                )
    except KeyboardInterrupt:
        print(f"\n[Da luu {saved_ev} su kien nut bam vao {CSV_BTN}]")


def main():
    print("=" * 72)
    print("  TU DONG GHI SO LIEU THI NGHIEM 3: LOA MAX98357A & NUT BAM CHONG DOI")
    print("=" * 72)
    try:
        fetch_stats()
    except Exception as e:
        print(f"[LOI] Khong ket noi duoc {SERVER_URL}: {e}")
        print("Hay chay nhac_server (11).py truoc roi chay lai script nay.")
        sys.exit(1)

    print(f"[OK] Da ket noi may chu.")
    print(f"     File 1 (Am thanh ra): {CSV_AUD}")
    print(f"     File 2 (Nut bam):     {CSV_BTN}")

    while True:
        print("\n" + "-" * 72)
        print("Chon phan do:")
        print("  1: Do duong ra am thanh & MAX98357A (quet vol 1 -> 10)")
        print("  2: Do nut bam vat ly & loc chong doi 15 ms (TALK, VOL+, VOL-)")
        print("  Q: Thoat")
        ch = input(">> Nhap lua chon [1 / 2 / Q]: ").strip().upper()
        if ch == "1":
            run_audio_sweep()
        elif ch == "2":
            run_button_test()
        elif ch == "Q":
            print("Da xong! Gui 2 file tn3_am_thanh_ra.csv va tn3_nut_bam.csv len de phan tich va xuat Word.")
            break
        else:
            print("Lua chon khong hop le.")


if __name__ == "__main__":
    main()
