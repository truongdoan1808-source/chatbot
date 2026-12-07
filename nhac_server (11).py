#!/usr/bin/env python3
"""
Máy chủ nhạc nhỏ cho ESP32: tìm bài trên YouTube rồi phát lại thành luồng MP3 qua WiFi.

  /search?q=tên bài      -> JSON {"title","title_ascii","id","duration","play":"/play/<id>.mp3"}
  /play?q=tên bài        -> tìm bài rồi phát luôn (dùng để thử bằng trình duyệt)
  POST /voice            -> nhận âm thanh WAV từ mic ESP32, nhận dạng giọng nói (Groq), hiểu lệnh, tìm bài
  POST /transcribe       -> chỉ nhận dạng giọng nói thành chữ (để thử mic)
  /play/<id>.mp3         -> phát luồng MP3 của video có mã <id> (ESP32 dùng link này; thêm ?pos=N để phát tiếp từ byte N)

Cần cài sẵn trên máy tính: Python 3.8+, yt-dlp, ffmpeg (xem hướng dẫn trong chat).
Chỉ dùng cho mục đích cá nhân, trong mạng WiFi nhà bạn.
"""
import array
import collections
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8000
BITRATE = "128k"
CACHE_DIR = os.path.join(tempfile.gettempdir(), "nhac_cache")
MAX_BYTES = 40 * 1024 * 1024   # tối đa ~40 MB mỗi bài (khoảng 40 phút), để các live stream không phình mãi
READY_BYTES = 80 * 1024        # đợi có sẵn ~5 giây âm thanh rồi mới trả lời ESP32
KEEP_TRACKS = 8                # chỉ giữ lại 8 bài gần nhất trong bộ nhớ đệm
BURST_BYTES = 96 * 1024        # gửi nhanh ~6 giây đầu cho ESP32 đầy bộ đệm...
PACE_RATE = 22000              # ...rồi gửi chậm lại cỡ 1.4 lần tốc độ phát (128 kbps = 16000 byte/giây), giống đài radio

GROQ_BASE = os.environ.get("GROQ_BASE", "https://api.groq.com/openai/v1")
STT_MODEL = "whisper-large-v3-turbo"   # giọng nói -> chữ
CHAT_MODEL = "openai/gpt-oss-20b"      # hiểu lệnh. Tên model Groq có thể đổi; nếu lỗi thì chương trình tự dùng cách đơn giản


def load_groq_key():
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "groq_key.txt")
        try:
            with open(path, encoding="utf-8") as f:
                key = f.read().strip()
        except OSError:
            key = ""
    return key


GROQ_KEY = load_groq_key()

YTDLP = shutil.which("yt-dlp")
FFMPEG = shutil.which("ffmpeg")
if YTDLP:
    YTDLP_CMD = [YTDLP]
else:
    YTDLP_CMD = [sys.executable, "-m", "yt_dlp"]  # trường hợp chỉ cài bằng pip mà chưa có trong PATH


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def to_ascii(text):
    """Bỏ dấu tiếng Việt để màn hình ESP32 hiển thị được."""
    text = text.replace("đ", "d").replace("Đ", "D")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace("\u2018", "'").replace("\u2019", "'")
    text = "".join(c for c in text if 32 <= ord(c) < 127)  # bỏ emoji và ký tự lạ
    return " ".join(text.split())


def search(query):
    """Tìm 1 video đầu tiên khớp với từ khóa. Trả về dict hoặc None."""
    cmd = YTDLP_CMD + ["--flat-playlist", "--dump-json", "--no-warnings", "ytsearch1:" + query]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        info = json.loads(line)
        vid = info.get("id")
        if vid:
            title = info.get("title") or vid
            artist = info.get("channel") or info.get("uploader") or ""
            return {"title": title, "title_ascii": to_ascii(title), "id": vid,
                    "artist": artist, "artist_ascii": to_ascii(artist),
                    "duration": int(info.get("duration") or 0)}
    sys.stderr.write(out.stderr[-500:] + "\n")
    return None


def groq_request(path, body, content_type, timeout=60):
    req = urllib.request.Request(
        GROQ_BASE + path, data=body,
        headers={"Authorization": "Bearer " + GROQ_KEY, "Content-Type": content_type, "User-Agent": "nhac-server/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# Whisper hay "bịa" ra những câu này khi âm thanh quá nhỏ hoặc chỉ có tiếng ồn: bỏ đi, coi như không nghe thấy gì
HALLUCINATIONS = ("subscribe", "video tiep theo", "ghien mi go", "dang ky kenh", "cam on cac ban da", "hen gap lai cac ban",
                  "like va share", "chuong trinh nay", "phu de", "amara.org", "cam on da xem", "nho dang ky")
TARGET_PEAK = 9000   # tự khuếch đại để phần lớn tiếng nói đạt mức này (mic INMP441 thường thu khá nhỏ)
MAX_GAIN = 12.0


def boost_wav(wav):
    """Khuếch đại tự động đoạn thu (WAV 16 bit mono, 44 byte đầu là tiêu đề). Trả về (wav mới, dinh, muc p98, he so)."""
    n = (len(wav) - 44) // 2
    if n < 800:
        return wav, 0, 0, 1.0
    samples = array.array("h")
    samples.frombytes(wav[44:44 + n * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    mags = sorted(abs(x) for x in samples[::4])          # lấy mẫu thưa cho nhanh
    peak = max(abs(x) for x in samples)
    p98 = mags[int(len(mags) * 0.98)] if mags else 0
    clipped = sum(1 for x in samples[::4] if x >= 32767 or x <= -32768) * 100.0 / max(1, len(mags))
    if clipped > 1.0:
        print("CANH BAO: %.1f%% mau bi cat (mic to qua, tieng bi meo). Tang MIC_SHIFT len 16 hoac noi xa mic hon." % clipped)
    gain = 1.0
    if 0 < p98 < TARGET_PEAK:
        gain = min(MAX_GAIN, TARGET_PEAK / float(p98))
        if peak > 0:
            gain = min(gain, 32000.0 / peak)  # không để đỉnh vượt giới hạn 16 bit sau khi khuếch đại (tránh bị cắt ngọn)
    if gain > 1.05:
        samples = array.array("h", [max(-32768, min(32767, int(x * gain))) for x in samples])
        if sys.byteorder == "big":
            samples.byteswap()
        wav = wav[:44] + samples.tobytes() + wav[44 + n * 2:]
    return wav, peak, p98, gain


def _ulaw_table():
    t = []
    for u in range(256):
        u = ~u & 0xFF
        sign, exp, man = u & 0x80, (u >> 4) & 7, u & 0x0F
        v = (((man << 3) + 0x84) << exp) - 0x84
        t.append(-v if sign else v)
    return t


ULAW = _ulaw_table()


def ulaw_to_wav(data, rate=16000, hp=True):
    """Âm thanh nén 8 bit (u-law) từ ESP32 -> WAV 16 bit, kèm lọc bỏ tiếng ù tần số thấp (dưới ~80 Hz). hp=False: chỉ giải mã, không lọc."""
    out = array.array("h")
    a, px, py = 0.97, 0.0, 0.0
    for b in data:
        x = float(ULAW[b])
        if hp:
            py = a * (py + x - px)
            px = x
        else:
            py = x
        out.append(int(max(-32768, min(32767, py))))
    if sys.byteorder == "big":
        out.byteswap()
    pcm = out.tobytes()
    hdr = (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
           + b"data" + struct.pack("<I", len(pcm)))
    return hdr + pcm


# Lưu lại các lần thu để vẽ phổ tần số (phân tích tín hiệu): mỗi lần 3 file, giữ DEBUG_KEEP lần gần nhất
DEBUG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "thu_am")
DEBUG_KEEP = 12
LAST_STAMP = ""


def save_debug(tag, wav):
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        with open(os.path.join(DEBUG_DIR, "%s_%s.wav" % (LAST_STAMP, tag)), "wb") as f:
            f.write(wav)
        files = sorted(os.listdir(DEBUG_DIR))
        for old in files[:-DEBUG_KEEP * 3]:
            os.remove(os.path.join(DEBUG_DIR, old))
    except OSError:
        pass


def clean_text(text):
    t = (text or "").strip()
    f = fold(t)
    if len(f.replace(" ", "")) < 2:
        return ""
    if any(h in f for h in HALLUCINATIONS):
        print("Bo qua cau Whisper tu bia ra: %r" % t)
        return ""
    return t


MIC_STAGES = {}  # dạng sóng 3 giai đoạn của lần thu gần nhất: goc (sau giải mã u-law), loc (sau lọc ~76 Hz), kd (sau khuếch đại tự động)


def wave_stats(wav, points=64):
    """WAV 16 bit mono -> đỉnh, RMS (dBFS) và đường bao theo thời gian (dBFS, `points` điểm) để trang Thông số vẽ."""
    n = (len(wav) - 44) // 2
    if n < points:
        return None
    s16 = array.array("h")
    s16.frombytes(wav[44:44 + n * 2])
    if sys.byteorder == "big":
        s16.byteswap()
    seg = n // points
    env = []
    for k in range(points):
        pk = max(abs(x) for x in s16[k * seg:(k + 1) * seg])
        env.append(round(20.0 * math.log10(max(pk, 1) / 32768.0), 1))
    peak = max(abs(x) for x in s16[::2])
    rms = math.sqrt(sum(x * x for x in s16[::4]) / max(1, len(s16[::4])))
    db = lambda v: round(20.0 * math.log10(max(v, 1.0) / 32768.0), 1)
    return {"peak": int(peak), "peak_db": db(peak), "rms_db": db(rms), "env": env, "secs": round(n / 16000.0, 2)}


def note_stage(name, wav):
    st = wave_stats(wav)
    if st:
        with TELE_LOCK:
            MIC_STAGES[name] = st
            MIC_STAGES["at"] = time.time()


LAST_AGC = {}   # đỉnh, mức p98 và hệ số khuếch đại của lần nói gần nhất (cho trang Thông số)


def transcribe(wav):
    """Giọng nói (WAV) -> chữ, dùng Whisper trên Groq. Tự khuếch đại tiếng nhỏ và bỏ những câu Whisper bịa ra khi chỉ có tiếng ồn."""
    wav, peak, p98, gain = boost_wav(wav)
    LAST_AGC.update(peak=peak, p98=p98, gain=round(gain, 2))
    note_stage("kd", wav)
    MIC_STAGES["gain"] = round(gain, 2)
    save_debug("3_khuech_dai", wav)  # đúng đoạn âm thanh gửi cho Whisper
    print("Am thanh: dinh=%d, muc noi=%d, khuech dai x%.1f" % (peak, p98, gain))
    if p98 < 120:  # gần như im lặng: không cần hỏi Groq
        print("Am thanh qua nho, bo qua.")
        return ""
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in (("model", STT_MODEL), ("language", "vi"), ("response_format", "verbose_json"), ("temperature", "0")):
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, name, value)).encode())
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\n"
                  "Content-Type: audio/wav\r\n\r\n" % boundary).encode())
    parts.append(wav)
    parts.append(("\r\n--%s--\r\n" % boundary).encode())
    out = groq_request("/audio/transcriptions", b"".join(parts), "multipart/form-data; boundary=" + boundary)
    segs = out.get("segments")
    if isinstance(segs, list) and segs:
        keep = []
        for sg in segs:  # bỏ đoạn mà Whisper tự thấy là "không có tiếng nói" hoặc không chắc chắn
            if float(sg.get("no_speech_prob", 0)) > 0.6 or float(sg.get("avg_logprob", 0)) < -1.3:
                print("Bo doan khong chac: %r (no_speech=%.2f, logprob=%.2f)" % (sg.get("text"), sg.get("no_speech_prob", 0), sg.get("avg_logprob", 0)))
                continue
            keep.append(sg.get("text", ""))
        return clean_text(" ".join(keep))
    return clean_text(out.get("text"))


SYSTEM_PROMPT = (
    "Ban la bo nao cua mot chatbot kiem may nghe nhac. Nguoi dung noi hoac go tieng Viet, van ban co the sai chinh ta hoac viet KHONG DAU (vi du mo bai tam su = mo bai Tam Su). "
    "Chi tra loi DUNG MOT dong JSON, khong giai thich: "
    '{"action":"play","query":"..."} hoac {"action":"stop"} hoac {"action":"louder"} hoac {"action":"quieter"} hoac {"action":"chat"}. '
    "QUY TAC QUAN TRONG: chi chon play khi nguoi dung NOI RO muon nghe nhac, tuc cau co cac tu nhu: mo/mở, bat/bật, phat/phát, nghe, hat/hát, cho toi nghe, nhac/nhạc, bai hat, ca khuc (co dau hoac khong dau deu duoc). "
    "Moi cau khac (hoi dap, tam su, chao hoi, hoi mon an, thoi tiet, kien thuc, nho vu vo...) deu la chat, KHONG BAO GIO doi thanh play. "
    "Voi play: query la tu khoa tim tren YouTube (ten bai, ca si), bo cac tu thua nhu mo, bat, phat, bai, cho toi nghe. "
    "Neu chi noi the loai hoac tam trang kem tu nhac (vi du mo nhac buon, bat nhac lofi) thi query la the loai do kem tu nhac. "
    "stop: dung/tat/ngung nhac. louder: to len/tang am luong. quieter: nho di/giam am luong.")

CHAT_PROMPT = (
    "Ban la chatbot de thuong hien tren man hinh nho cua mot robot. Tra loi bang tieng Viet, ngan gon toi da 3 cau (duoi 260 ky tu), "
    "de hieu, than thien. Khong dung markdown, emoji hay danh sach. "
    "Neu cau hoi can thong tin moi nhat (tin tuc, gia ca, thoi tiet hom nay) thi noi that la ban khong co du lieu truc tuyen, nhung van goi y huu ich. "
    "Chi tra loi DUNG MOT dong JSON: "
    '{"answer":"...","emotion":"..."} '
    "emotion chon MOT trong: happy (vui, chao hoi, binh thuong), love (yeu thuong, khen, cam on), "
    "sparkle (hao hung, tin vui, dieu thu vi, goi y mon ngon), cry (buon, chia buon, xin loi), "
    "sweat (lo lang, kho, ngai, nguy hiem), question (khong chac, khong biet, hoi lai), "
    "sleepy (chuc ngu ngon, met moi), bubble (suy nghi, giai thich, tam su).")

SPEAK = True   # True: loa đọc câu trả lời hỏi đáp. Đổi thành False nếu chỉ muốn hiện chữ
EMOTIONS = ("happy", "love", "sparkle", "cry", "sweat", "question", "sleepy", "bubble")
# Chỉ khi câu có các từ này mới được phép mở nhạc
MUSIC_RE = re.compile(r"\b(mo|bat|phat|nghe|hat|nhac|ca khuc|bai hat|ban nhac|play|song)\b")  # dùng trên chữ đã bỏ dấu


def fold(text):
    """Chữ thường, bỏ dấu: để nhận ra "mở" và "mo" như nhau (người dùng hay gõ không dấu)."""
    text = text.lower().replace("đ", "d")
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c))


def has_music_word(text):
    return bool(MUSIC_RE.search(fold(text)))
HISTORY = []  # vài lượt hỏi đáp gần nhất để chatbot nhớ ngữ cảnh


def rule_based(text):
    """Cách đơn giản khi không gọi được AI: nhận vài lệnh ngắn; có từ mở nhạc thì phát; còn lại là hỏi đáp."""
    t = text.lower().strip(" .,!?")
    f = fold(t).strip(" .,!?")                       # bản không dấu, dùng để nhận dạng lệnh
    f = re.sub(r"^((hay|xin|lam on|giup (toi|minh|em)) )+", "", f)
    # Lệnh chỉ được nhận khi cả câu là lệnh (để tên bài như "Anh thôi nhân nhượng" không bị hiểu là "thôi")
    filler = r"( (nhac|bai|hat|lai|di|luon|nhe|nha|giup toi|giup minh))*"
    if re.fullmatch(r"(tat|dung|ngung|stop|thoi|im)" + filler, f):
        return {"action": "stop"}
    if re.fullmatch(r"(to|lon|tang)( (len|hon|chut|xiu|nua|am luong|am|tieng))*" + filler, f):
        return {"action": "louder"}
    if re.fullmatch(r"(nho|giam)( (lai|di|xuong|hon|chut|xiu|nua|am luong|am|tieng))*" + filler, f):
        return {"action": "quieter"}
    if not has_music_word(t):
        return {"action": "chat"}
    verbs = r"(nghe|mở|mo|bật|bat|phát|phat|hát|hat)"
    q = re.sub(r"^((cho (tôi|toi|mình|minh|em|anh) )?" + verbs + r"( thử| thu)? )+", "", t)      # động từ ra lệnh
    q = re.sub(r"^(bài hát|bai hat|bài|bai|ca khúc|ca khuc|bản nhạc|ban nhac) ", "", q)         # "bài ..." (giữ chữ "nhạc" để tìm thể loại)
    q = re.sub(r"( cho (tôi|toi|mình|minh|em|anh) nghe| nhé| nhe| nha)$", "", q).strip(" .,!?")  # đuôi lịch sự
    return {"action": "play", "query": q or text}


def interpret(text):
    """Chữ -> lệnh. Dùng AI của Groq (nếu có khóa), lỗi hoặc không có khóa thì dùng cách đơn giản."""
    if not GROQ_KEY:
        return rule_based(text)
    try:
        body = json.dumps({
            "model": CHAT_MODEL,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": text}],
            "max_completion_tokens": 600,
            "reasoning_effort": "low",
        }).encode("utf-8")
        out = groq_request("/chat/completions", body, "application/json")
        content = out["choices"][0]["message"]["content"] or ""
        m = re.search(r"\{.*?\}", content, re.S)
        cmd = json.loads(m.group(0))
        act = cmd.get("action")
        if act == "none":
            act = cmd["action"] = "chat"
        if act in ("play", "stop", "louder", "quieter", "chat"):
            if act == "play":
                if not has_music_word(text):  # AI lỡ chọn phát nhạc nhưng câu không hề nhắc tới nhạc -> hỏi đáp
                    return {"action": "chat"}
                if not str(cmd.get("query", "")).strip():
                    cmd["query"] = text
            return cmd
    except Exception as e:  # noqa: BLE001 - mọi lỗi đều quay về cách đơn giản
        sys.stderr.write("AI hieu lenh loi (%s), dung cach don gian.\n" % e)
    return rule_based(text)


def chat_answer(text):
    """Hỏi đáp thường. Trả về (câu trả lời, cảm xúc)."""
    if not GROQ_KEY:
        return "Minh chi tra loi duoc khi may tinh co khoa Groq (file groq_key.txt).", "sweat"
    try:
        msgs = [{"role": "system", "content": CHAT_PROMPT}] + HISTORY[-8:] + [{"role": "user", "content": text}]
        body = json.dumps({"model": CHAT_MODEL, "messages": msgs,
                           "max_completion_tokens": 900, "reasoning_effort": "low"}).encode("utf-8")
        out = groq_request("/chat/completions", body, "application/json")
        content = (out["choices"][0]["message"]["content"] or "").strip()
        answer, emo = content, "happy"
        m = re.search(r"\{.*\}", content, re.S)
        if m:
            try:
                j = json.loads(m.group(0))
                answer = str(j.get("answer") or "").strip() or content
                emo = str(j.get("emotion") or "happy").strip().lower()
            except ValueError:
                pass
        if emo not in EMOTIONS:
            emo = "happy"
        if not answer:
            raise ValueError("tra loi rong")
        HISTORY.append({"role": "user", "content": text})
        HISTORY.append({"role": "assistant", "content": answer})
        del HISTORY[:-12]
        return answer, emo
    except urllib.error.HTTPError as e:
        sys.stderr.write("Groq loi %d khi tra loi: %s\n" % (e.code, e.read()[:200]))
        return ("Het luot dung Groq hom nay, de mai nhe." if e.code == 429 else "Minh chua tra loi duoc luc nay."), "cry"
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("Loi tra loi: %s\n" % e)
        return "Minh chua tra loi duoc luc nay.", "cry"


TTS_VOICE = "vi-VN-NamMinhNeural"   # giọng nam tiếng Việt của edge-tts (nữ: vi-VN-HoaiMyNeural)
VOICE_GAIN = 1.9                  # độ to của giọng đọc: 1.0 = như cũ, 1.9 = to hơn khoảng 5 dB (thử 1.5 .. 2.5)
VOICE_PITCH = 1.22                 # độ cao giọng: 1.0 = bình thường, lớn hơn = cao và "hoạt hình" hơn (thử 1.1 .. 1.4)
TTS_CACHE = {}                     # mã -> dữ liệu MP3 giọng nói (giữ 6 câu gần nhất)
TTS_LOCK = threading.Lock()


def split_for_tts(text, per=170):
    parts, cur = [], ""
    for sent in re.split(r"(?<=[.!?;:])\s+", text):
        for w in sent.split():
            if cur and len(cur) + 1 + len(w) > per:
                parts.append(cur)
                cur = w
            else:
                cur = (cur + " " + w) if cur else w
        if cur and len(cur) > per * 0.6:
            parts.append(cur)
            cur = ""
    if cur:
        parts.append(cur)
    return parts


def make_tts_raw(text):
    """Chữ -> MP3 giọng đọc tiếng Việt. Ưu tiên edge-tts (pip install edge-tts), không có thì dùng Google Dịch. Lỗi thì trả None."""
    text = re.sub(r"[*_#`]+", " ", text).strip()
    if not text:
        return None
    try:
        import asyncio
        import edge_tts

        async def go():
            data = b""
            async for ch in edge_tts.Communicate(text, TTS_VOICE).stream():
                if ch["type"] == "audio":
                    data += ch["data"]
            return data
        data = asyncio.run(go())
        if data:
            return data
    except ImportError:
        pass  # chưa cài edge-tts: thử Google Dịch
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("edge-tts loi (%s), thu Google Dich.\n" % e)
    try:
        out = b""
        for part in split_for_tts(text):
            url = "https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl=vi&q=" + urllib.parse.quote(part)
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                out += resp.read()
        return out or None
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("Khong tao duoc giong noi (%s). Thu: pip install edge-tts\n" % e)
        return None


TTS_LEAD = 0.35   # giây lặng chèn vào đầu giọng đọc: loa/ampli và bộ giải mã kịp "thức" nên không mất chữ đầu câu
TTS_TAIL = 0.45   # giây lặng chèn vào cuối: không bị cắt đuôi, và câu rất ngắn cũng đủ dài để ESP32 nạp đệm và phát


def shift_pitch(data, factor, gain=1.0):
    """Nâng cao giọng (giữ nguyên tốc độ nói), tăng độ to và thêm đoạn lặng đầu/cuối bằng ffmpeg. Lỗi thì trả lại giọng gốc."""
    if not FFMPEG:
        return data
    filters = []
    if abs(factor - 1.0) >= 0.01:
        filters.append("asetrate=24000*%.3f,aresample=24000,atempo=%.4f" % (factor, 1.0 / factor))
    if abs(gain - 1.0) >= 0.01:
        filters.append("volume=%.2f,alimiter=limit=0.95" % gain)  # alimiter: chống méo khi to lên
    ms = int(TTS_LEAD * 1000)
    filters.append("adelay=%d|%d,apad=pad_dur=%.2f" % (ms, ms, TTS_TAIL))
    try:
        r = subprocess.run([FFMPEG, "-loglevel", "error", "-i", "pipe:0", "-af", ",".join(filters), "-ac", "1", "-f", "mp3", "-b:a", "40k", "pipe:1"],
                           input=data, capture_output=True, timeout=30)
        if r.returncode == 0 and len(r.stdout) > 1000:
            return r.stdout
        sys.stderr.write("Doi giong that bai: %s\n" % r.stderr[-200:])
    except (OSError, subprocess.SubprocessError) as e:
        sys.stderr.write("Doi giong loi: %s\n" % e)
    return data


def make_tts(text):
    data = make_tts_raw(text)
    return shift_pitch(data, VOICE_PITCH, VOICE_GAIN) if data else None


def store_tts(data):
    tid = uuid.uuid4().hex[:12]
    with TTS_LOCK:
        TTS_CACHE[tid] = data
        while len(TTS_CACHE) > 6:
            TTS_CACHE.pop(next(iter(TTS_CACHE)))
    return tid


def paginate(text, per=76, maxpages=5):
    """Chia câu trả lời (đã bỏ dấu) thành các trang ngắn để màn hình ESP32 hiện lần lượt. Các trang cách nhau bằng dấu |"""
    words = text.replace("|", " ").split()
    pages, cur = [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > per:
            pages.append(cur)
            cur = w
        else:
            cur = (cur + " " + w) if cur else w
    if cur:
        pages.append(cur)
    if len(pages) > maxpages:
        pages = pages[:maxpages]
        pages[-1] = pages[-1][:per - 3].rstrip() + "..."
    return "|".join(pages)


CMD_LOCK = threading.Lock()
CMD_SEQ = 0
CMD_LAST = None  # lệnh mới nhất cho ESP32 lấy qua /poll


def publish(cmd):
    """Đăng lệnh để ESP32 lấy về (nó hỏi /poll mỗi giây)."""
    global CMD_SEQ, CMD_LAST
    with CMD_LOCK:
        CMD_SEQ += 1
        cmd = dict(cmd)
        cmd["seq"] = CMD_SEQ
        CMD_LAST = cmd
        return CMD_SEQ


def run_command(text, typed=False):
    """Chữ -> lệnh -> (nếu là phát nhạc) tìm bài và tải sẵn; (nếu là hỏi đáp) trả lời. Trả về dict kết quả.
    Dùng chung cho giọng nói và gõ chữ. Chỉ phát nhạc khi câu có từ mở nhạc (mở, bật, phát, nghe, hát, nhạc...)."""
    text = (text or "").strip()
    if len(text) < 2:
        return {"action": "none", "heard": ""}
    cmd = interpret(text)
    print("Lenh: %s" % cmd)
    reply = {"action": cmd["action"], "heard": to_ascii(text)}
    if cmd["action"] in ("chat", "play"):
        COUNTS[cmd["action"]] += 1
    if cmd["action"] == "chat":
        answer, emo = chat_answer(text)
        ascii_ans = to_ascii(answer)
        print("Tra loi (%s): %s" % (emo, answer))
        reply.update({"answer": answer, "answer_ascii": ascii_ans, "pages": paginate(ascii_ans), "emotion": emo})
        if SPEAK:
            data = make_tts(answer)
            if data:
                reply["speak"] = "/tts/%s.mp3" % store_tts(data)
        return reply
    if cmd["action"] == "play":
        info = search(str(cmd["query"]))
        if not info:
            return {"action": "error", "heard": reply["heard"], "message": "Khong tim thay bai"}
        print("Tim thay: %s (%s). Dang tai nhac..." % (info["title"], info["id"]))
        if not get_track(info["id"]).wait_ready():
            return {"action": "error", "heard": reply["heard"], "message": "Khong lay duoc nhac. Thu cap nhat yt-dlp"}
        reply.update({"title": info["title"], "title_ascii": info["title_ascii"], "artist": info["artist"],
                      "artist_ascii": info["artist_ascii"], "duration": info["duration"],
                      "play": "/play/%s.mp3" % info["id"]})
    return reply


PAGE = r"""<!doctype html>
<html lang="vi" data-theme="light"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Nhạc của Trưởng</title>
<script>
(function(){var t='light';try{t=localStorage.getItem('theme')||(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light');}catch(e){}document.documentElement.setAttribute('data-theme',t);})();
</script>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Nunito:wght@400;600;700;800;900&display=swap" rel="stylesheet">
<style>
:root{--bg1:#e6e4ff;--bg2:#f6eaff;--ink:#1c1650;--mut:#6a6791;--card:rgba(255,255,255,.9);--line:rgba(120,100,230,.2);--p1:#5a3df0;--p2:#8a6bff;--soft:#efeaff;--shadow:0 14px 44px rgba(90,61,240,.15);--title2:#5a3df0;--ok:#1f9d6b;--err:#d6456b}
[data-theme=dark]{--bg1:#14112e;--bg2:#221b4d;--ink:#efeeff;--mut:#aeabdc;--card:rgba(34,30,76,.92);--line:rgba(160,140,255,.24);--soft:#2d2766;--shadow:0 14px 44px rgba(0,0,0,.45);--title2:#a995ff;--ok:#4cd9a0;--err:#ff7d9f}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;min-height:100vh;color:var(--ink);font:16px/1.5 Nunito,"Segoe UI",system-ui,sans-serif;
 background:radial-gradient(900px 500px at 85% -5%,rgba(138,107,255,.35),transparent 60%),radial-gradient(700px 500px at -5% 20%,rgba(90,160,255,.25),transparent 60%),linear-gradient(180deg,var(--bg1),var(--bg2)) fixed;
 background-color:var(--bg1);padding-bottom:150px;overflow-x:hidden}
.wrap{max-width:1080px;margin:0 auto;padding:0 16px;overflow-x:clip}
button{font:inherit;color:inherit;cursor:pointer}
svg{display:block}

/* thanh trên */
.top{margin-top:14px;background:var(--card);border:1px solid var(--line);border-radius:26px;box-shadow:var(--shadow);padding:10px 18px;display:flex;align-items:center;gap:18px;backdrop-filter:blur(10px)}
.brand{display:flex;align-items:center;gap:10px;font-weight:800;font-size:19px;white-space:nowrap}
.brand svg{width:44px;height:44px}
.brand .note{color:var(--p1)}
.sep{width:1px;height:34px;background:var(--line)}
nav{display:flex;gap:6px;flex:1}
nav a{display:flex;align-items:center;gap:8px;padding:8px 14px;border-radius:14px;color:var(--mut);font-weight:700;text-decoration:none;position:relative}
nav a.on{color:var(--p1)}
nav a.on::after{content:"";position:absolute;left:12px;right:12px;bottom:-4px;height:3px;border-radius:3px;background:var(--p1)}
nav a:hover{color:var(--p1)}
nav svg{width:20px;height:20px}
.theme{margin-left:auto;display:flex;align-items:center;gap:8px;background:var(--soft);border:1px solid var(--line);border-radius:999px;padding:5px 6px 5px 12px}
.theme .tr{width:50px;height:28px;border-radius:999px;background:linear-gradient(90deg,var(--p1),var(--p2));position:relative}
.theme .tr i{position:absolute;top:3px;left:3px;width:22px;height:22px;border-radius:50%;background:#fff;transition:transform .25s;box-shadow:0 2px 6px rgba(0,0,0,.25)}
[data-theme=dark] .theme .tr i{transform:translateX(22px)}
.theme .tic{font-size:18px;line-height:1}

/* phần đầu */
.hero{position:relative;display:grid;grid-template-columns:1.15fr .85fr;align-items:center;gap:8px;padding:30px 8px 0;min-height:330px}
.hero h1{margin:0;font-weight:900;line-height:.98;letter-spacing:-1.5px;font-size:clamp(46px,8.2vw,92px)}
.hero h1 .l1{display:block;color:var(--ink)}
.hero h1 .l2{display:block;background:linear-gradient(90deg,var(--p1),#7c8cff 70%,#46b8ff);-webkit-background-clip:text;background-clip:text;color:transparent;padding-bottom:6px}
.hero h1 .nt{display:inline-block;color:var(--p2);font-size:.42em;vertical-align:top;margin-left:10px;animation:bob 3s ease-in-out infinite}
.hero p{margin:12px 0 0;color:var(--mut);max-width:430px;font-weight:600}
.wave{display:flex;align-items:center;gap:4px;height:90px;margin-top:6px;max-width:100%;overflow:hidden}
.wave b{display:block;width:5px;border-radius:5px;background:linear-gradient(180deg,#9a7bff,#4fb4ff);height:20%;animation:eq 1.2s ease-in-out infinite}
.robot{justify-self:end;width:min(100%,400px);animation:float 5s ease-in-out infinite;filter:drop-shadow(0 18px 24px rgba(90,61,240,.28))}
.spark{position:absolute;color:var(--p2);opacity:.8;animation:tw 2.4s ease-in-out infinite}
@keyframes eq{0%,100%{height:14%}50%{height:var(--h,80%)}}
@keyframes float{0%,100%{transform:translateY(0)}50%{transform:translateY(-10px)}}
@keyframes bob{0%,100%{transform:translateY(0) rotate(-6deg)}50%{transform:translateY(-8px) rotate(6deg)}}
@keyframes tw{0%,100%{transform:scale(.7);opacity:.3}50%{transform:scale(1.1);opacity:.95}}
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(214,69,107,.5)}100%{box-shadow:0 0 0 14px rgba(214,69,107,0)}}

/* thẻ */
.card{background:var(--card);border:1px solid var(--line);border-radius:28px;box-shadow:var(--shadow);padding:22px;margin-top:20px;backdrop-filter:blur(10px)}
.card h2{margin:0 0 14px;font-size:21px;font-weight:800;display:flex;align-items:center;gap:10px}
.card h2 svg{width:30px;height:30px;color:var(--p1)}
.row{display:flex;gap:14px;align-items:flex-start}
.field{flex:1;min-width:0}
.inp{display:flex;align-items:center;gap:10px;background:var(--soft);border:1.5px solid var(--line);border-radius:20px;padding:0 16px;height:60px}
.inp:focus-within{border-color:var(--p1);box-shadow:0 0 0 4px rgba(90,61,240,.14)}
.inp svg{width:24px;height:24px;color:var(--p1);flex:none}
.inp input{flex:1;min-width:0;border:0;outline:0;background:transparent;color:var(--ink);font:inherit;font-size:17px}
.inp input::placeholder{color:var(--mut);opacity:.85}
.cnt{text-align:right;color:var(--mut);font-size:13px;margin:6px 6px 0}
.go{height:60px;padding:0 30px;border:0;border-radius:20px;color:#fff;font-weight:800;font-size:19px;display:flex;align-items:center;gap:10px;background:linear-gradient(135deg,var(--p1),var(--p2));box-shadow:0 12px 26px rgba(90,61,240,.4);transition:transform .15s,filter .15s}
.go:hover{transform:translateY(-2px);filter:brightness(1.06)}
.go:disabled{opacity:.7;cursor:wait;transform:none}
.go svg{width:22px;height:22px}
.go .sp{width:20px;height:20px;border:3px solid rgba(255,255,255,.4);border-top-color:#fff;border-radius:50%;animation:spin .8s linear infinite;display:none}
.go.busy .sp{display:block}.go.busy .pl{display:none}
.chips{display:flex;gap:12px;flex-wrap:wrap;margin-top:14px}
.chip{display:flex;align-items:center;gap:8px;padding:11px 20px;border-radius:999px;border:1.5px solid var(--line);background:var(--soft);font-weight:700;color:var(--ink);transition:transform .15s,border-color .15s}
.chip:hover{transform:translateY(-2px);border-color:var(--p2)}
.chip svg{width:20px;height:20px;color:var(--p1)}
.chip.rec{border-color:var(--err);color:var(--err);animation:pulse 1.2s infinite}
.chip.rec svg{color:var(--err)}

/* đang phát / trả lời */
#now{display:none;margin-top:18px;padding:16px 18px;border-radius:22px;background:linear-gradient(135deg,rgba(90,61,240,.12),rgba(70,184,255,.12));border:1px solid var(--line)}
#now.show{display:flex;gap:14px;align-items:flex-start;animation:pop .3s}
@keyframes pop{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
#now .big{font-size:34px;line-height:1;flex:none}
#now .t{font-weight:800;font-size:17px;word-break:break-word}
#now .s{color:var(--mut);font-size:14px;white-space:pre-wrap;word-break:break-word}
#now .a{font-size:16px;white-space:pre-wrap;word-break:break-word}

/* lịch sử */
.hh{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}
.hh h2{margin:0}
.more{border:1.5px solid var(--line);background:var(--soft);border-radius:999px;padding:8px 18px;font-weight:800;color:var(--p1)}
.item{display:grid;grid-template-columns:60px 1fr auto auto;gap:14px;align-items:center;padding:12px 14px;border:1px solid var(--line);border-radius:20px;background:var(--soft);margin-top:10px;position:relative}
.ic{width:60px;height:60px;border-radius:18px;display:grid;place-items:center;font-size:26px;background:linear-gradient(135deg,rgba(138,107,255,.3),rgba(138,107,255,.12))}
.ic.chat{background:linear-gradient(135deg,rgba(70,184,255,.35),rgba(70,184,255,.12))}
.ic.err{background:linear-gradient(135deg,rgba(255,110,150,.35),rgba(255,110,150,.12))}
.ic.ctrl{background:linear-gradient(135deg,rgba(76,217,160,.35),rgba(76,217,160,.12))}
.item .q{font-weight:800;word-break:break-word}
.item .r{color:var(--mut);font-size:14px;word-break:break-word;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.item .r.err{color:var(--err)}
.rb{width:44px;height:44px;border-radius:50%;border:0;color:#fff;background:linear-gradient(135deg,var(--p1),var(--p2));display:grid;place-items:center;box-shadow:0 6px 14px rgba(90,61,240,.35)}
.rb svg{width:18px;height:18px}
.mb{width:36px;height:36px;border-radius:50%;border:0;background:transparent;color:var(--mut);font-size:22px;line-height:1}
.mb:hover{background:var(--line)}
.menu{position:absolute;right:14px;top:62px;z-index:5;background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);padding:6px;display:none;min-width:140px}
.menu.open{display:block}
.menu button{display:block;width:100%;text-align:left;border:0;background:transparent;padding:9px 12px;border-radius:10px;font-weight:700}
.menu button:hover{background:var(--soft)}
.empty{color:var(--mut);padding:10px 4px}

/* chân trang trang trí */
.deco{position:fixed;left:0;right:0;bottom:0;height:150px;pointer-events:none;z-index:0}
.deco svg{position:absolute;bottom:0;left:0;width:100%;height:100%}
.bars{position:absolute;bottom:0;display:flex;align-items:flex-end;gap:5px;height:110px}
.bars i{display:block;width:8px;border-radius:3px 3px 0 0;background:linear-gradient(180deg,rgba(138,107,255,.0),rgba(138,107,255,.35));height:var(--h);animation:eq2 2.2s ease-in-out infinite}
@keyframes eq2{0%,100%{transform:scaleY(.55)}50%{transform:scaleY(1)}}
.wrap,.top{position:relative;z-index:1}

dialog{border:1px solid var(--line);border-radius:24px;background:var(--card);color:var(--ink);padding:24px;max-width:520px;box-shadow:var(--shadow)}
dialog::backdrop{background:rgba(20,15,60,.45)}
dialog h3{margin:0 0 8px}
dialog li{margin:6px 0}
dialog button{margin-top:12px}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:var(--ink);color:var(--bg1);padding:10px 18px;border-radius:999px;font-weight:700;z-index:20;display:none;max-width:90vw}

@media (max-width:820px){
 .top{flex-wrap:wrap;gap:10px;padding:10px 14px}.sep{display:none}
 nav{order:3;width:100%;flex:none;justify-content:space-between}nav a{padding:8px 8px;font-size:14px}nav a.on::after{bottom:-2px}
 .hero{grid-template-columns:minmax(0,1fr);padding-top:18px;min-height:0}.hero>div{min-width:0}
 .brand{order:1}.theme{order:2}
 .robot{justify-self:center;width:min(70%,280px);margin-top:-10px}
 .wave{height:60px}.hero p{max-width:none}
 .row{flex-direction:column;align-items:stretch}.go{width:100%;justify-content:center}
 .theme{padding:5px 6px}.theme .tic{display:none}.brand{font-size:17px}
 .item{grid-template-columns:48px 1fr auto;gap:10px}.ic{width:48px;height:48px;font-size:22px}
 .mb{display:none}.menu{top:56px}
 .item .rb{width:40px;height:40px}
}
@media (prefers-reduced-motion:reduce){*{animation:none!important}}
</style></head><body>
<div class="wrap">
<header class="top">
 <div class="brand">
  <svg viewBox="0 0 64 64" aria-hidden="true"><defs><linearGradient id="lg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#fff"/><stop offset="1" stop-color="#d9d3ff"/></linearGradient></defs>
   <path d="M10 34C10 8 54 8 54 34" fill="none" stroke="#3b2fa0" stroke-width="5" stroke-linecap="round"/>
   <rect x="13" y="16" width="38" height="32" rx="15" fill="url(#lg)"/><rect x="18" y="22" width="28" height="20" rx="10" fill="#1a1650"/>
   <path d="M23 33q4-8 8 0M33 33q4-8 8 0" fill="none" stroke="#6ee7ff" stroke-width="3" stroke-linecap="round"/>
   <rect x="6" y="28" width="8" height="16" rx="4" fill="#6d4cff"/><rect x="50" y="28" width="8" height="16" rx="4" fill="#6d4cff"/></svg>
  <span>Nhạc của Trưởng <span class="note">♫</span></span>
 </div>
 <div class="sep"></div>
 <nav>
  <a href="#top" class="on" id="n1"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 3 2 12h3v8h5v-5h4v5h5v-8h3z"/></svg>Trang chủ</a>
  <a href="#lichsu" id="n2"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>Lịch sử</a>
  <a href="#gioithieu" id="n3"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.01"/></svg>Giới thiệu</a>
  <a href="/thongso" id="n4"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20V10M10 20V4M16 20v-8M22 20H2"/></svg>Thông số</a>
 </nav>
 <button class="theme" id="theme" aria-label="Đổi giao diện sáng tối" style="border:1px solid var(--line)"><span class="tic" id="themeIc">☀️</span><span class="tr"><i></i></span></button>
</header>

<section class="hero" id="top">
 <span class="spark" style="left:2%;top:22px;font-size:26px">✦</span>
 <span class="spark" style="left:46%;top:10px;font-size:18px;animation-delay:.8s">✦</span>
 <span class="spark" style="right:4%;top:70px;font-size:22px;animation-delay:1.4s">✦</span>
 <div>
  <h1><span class="l1">Nhạc<span class="nt">♫</span></span><span class="l2">của Trưởng</span></h1>
  <div class="wave" id="wave" aria-hidden="true"></div>
  <p>Nói hoặc gõ "mở bài ..." để nghe nhạc. Hỏi gì khác thì mình trả lời, mặt ESP32 đổi biểu cảm theo.</p>
 </div>
 <svg class="robot" viewBox="0 0 340 320" aria-hidden="true">
  <defs>
   <linearGradient id="hd" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#ffffff"/><stop offset="1" stop-color="#d6d0ff"/></linearGradient>
   <linearGradient id="vz" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#2a2480"/><stop offset="1" stop-color="#120e45"/></linearGradient>
   <linearGradient id="gNote" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#b06bff"/><stop offset="1" stop-color="#5a2fe0"/></linearGradient>
   <filter id="gl" x="-30%" y="-30%" width="160%" height="160%"><feGaussianBlur stdDeviation="3" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>
  </defs>
  <path d="M62 150C56 -10 284 -10 278 150" fill="none" stroke="#2f2a86" stroke-width="13" stroke-linecap="round"/>
  <path d="M62 150C56 -10 284 -10 278 150" fill="none" stroke="#7a62ff" stroke-width="4" stroke-linecap="round" opacity=".6"/>
  <rect x="88" y="196" width="164" height="108" rx="50" fill="url(#hd)"/>
  <rect x="120" y="226" width="30" height="12" rx="6" fill="#b9b2ff" opacity=".7"/>
  <rect x="66" y="64" width="208" height="160" rx="66" fill="url(#hd)" stroke="#c9c2ff" stroke-width="2"/>
  <rect x="88" y="88" width="164" height="112" rx="48" fill="url(#vz)"/>
  <path d="M124 150q18-30 36 0M180 150q18-30 36 0" fill="none" stroke="#7ff0ff" stroke-width="10" stroke-linecap="round" filter="url(#gl)"/>
  <path d="M158 170q12 12 24 0" fill="none" stroke="#7ff0ff" stroke-width="5" stroke-linecap="round" filter="url(#gl)"/>
  <ellipse cx="108" cy="172" rx="11" ry="6" fill="#ff7aa8" opacity=".75"/><ellipse cx="232" cy="172" rx="11" ry="6" fill="#ff7aa8" opacity=".75"/>
  <rect x="40" y="108" width="40" height="84" rx="20" fill="#6d4cff"/><rect x="48" y="120" width="24" height="60" rx="12" fill="#9b84ff"/>
  <rect x="260" y="108" width="40" height="84" rx="20" fill="#6d4cff"/><rect x="268" y="120" width="24" height="60" rx="12" fill="#9b84ff"/>
  <g>
   <path d="M232 262l26-4 6 6-28 12z" fill="url(#hd)"/>
   <circle cx="252" cy="270" r="18" fill="url(#hd)" stroke="#c9c2ff" stroke-width="2"/>
   <path d="M262 258V190l46-14v66" fill="none" stroke="url(#gNote)" stroke-width="9" stroke-linecap="round" stroke-linejoin="round"/>
   <circle cx="248" cy="262" r="17" fill="url(#gNote)"/><circle cx="292" cy="248" r="17" fill="url(#gNote)"/>
   <path d="M262 192l46-14v20l-46 14z" fill="url(#gNote)"/>
  </g>
 </svg>
</section>

<section class="card" id="nhap">
 <h2><svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 1l2.6 7.4L22 11l-7.4 2.6L12 21l-2.6-7.4L2 11l7.4-2.6z"/></svg>Mô tả bài hát của bạn</h2>
 <form id="f" autocomplete="off">
  <div class="row">
   <div class="field">
    <label class="inp"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20l4-1L19 8a2.1 2.1 0 0 0-3-3L5 16z"/></svg>
     <input id="q" type="text" maxlength="200" placeholder="Ví dụ: mở bài Lạc Trôi  /  hôm nay ăn gì?" autofocus></label>
    <div class="cnt"><span id="cn">0</span> / 200</div>
   </div>
   <button class="go" id="go" type="submit"><svg class="pl" viewBox="0 0 24 24" fill="currentColor"><path d="M7 4v16l13-8z"/></svg><span class="sp"></span><span id="gol">Phát</span></button>
  </div>
 </form>
 <div class="chips">
  <button class="chip" data-q="tắt nhạc"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M9 18V6l10-2v12"/><circle cx="7" cy="18" r="3"/><circle cx="17" cy="16" r="3"/></svg>Tắt nhạc</button>
  <button class="chip" data-q="to lên"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>To lên</button>
  <button class="chip" data-q="nhỏ lại"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M3 10v4h4l5 4V6L7 10zM16 9a4 4 0 0 1 0 6" /></svg>Nhỏ lại</button>
  <button class="chip" id="mic" type="button"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><rect x="9" y="3" width="6" height="12" rx="3" fill="currentColor"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg><span id="micl">Nói</span></button>
 </div>
 <div id="now"><div class="big" id="nb">♪</div><div style="min-width:0"><div class="t" id="nt"></div><div class="s" id="ns"></div><div class="a" id="na"></div></div></div>
</section>

<section class="card" id="lichsu">
 <div class="hh"><h2><svg viewBox="0 0 24 24" fill="currentColor"><rect x="3" y="3" width="18" height="18" rx="5" opacity=".15"/><path d="M7 8h10M7 12h10M7 16h6" stroke="currentColor" stroke-width="2" stroke-linecap="round" fill="none"/></svg>Lịch sử</h2><button class="more" id="more" hidden>Xem thêm ›</button></div>
 <div id="log"></div>
</section>
</div>

<div class="deco" aria-hidden="true">
 <svg viewBox="0 0 1200 150" preserveAspectRatio="none"><defs><linearGradient id="w1" x1="0" x2="1"><stop offset="0" stop-color="#8a6bff" stop-opacity=".28"/><stop offset="1" stop-color="#46b8ff" stop-opacity=".28"/></linearGradient></defs>
  <path d="M0 80C200 30 400 130 600 80S1000 30 1200 80V150H0z" fill="url(#w1)"/><path d="M0 105C250 60 450 150 700 100S1050 70 1200 110V150H0z" fill="url(#w1)" opacity=".7"/></svg>
 <div class="bars" id="barsL" style="left:12px"></div><div class="bars" id="barsR" style="right:12px"></div>
</div>

<dialog id="about"><h3>Giới thiệu</h3>
 <p>Trang này điều khiển chatbot loa ESP32 của bạn.</p>
 <ul><li>Nói hoặc gõ <b>"mở / bật / phát bài ..."</b> để nghe nhạc từ YouTube.</li>
 <li>Hỏi gì khác (món ăn, kiến thức, tâm sự...) thì chatbot trả lời, loa đọc to và mặt đổi biểu cảm.</li>
 <li><b>Tắt nhạc, To lên, Nhỏ lại</b> điều khiển loa.</li></ul>
 <button class="chip" onclick="document.getElementById('about').close()">Đóng</button></dialog>
<div class="toast" id="toast"></div>

<script>
const $=s=>document.querySelector(s);
const store={get(k,d){try{const v=localStorage.getItem(k);return v?JSON.parse(v):d}catch(e){return d}},set(k,v){try{localStorage.setItem(k,JSON.stringify(v))}catch(e){}}};
const EMO={happy:'😊',love:'🥰',sparkle:'🤩',cry:'😢',sweat:'😅',question:'🤔',sleepy:'😴',bubble:'💭'};
let busy=false,hist=store.get('hist',[]),expanded=false;

// --- trang trí ---
(function(){
 const w=$('#wave');let h='';
 for(let i=0;i<46;i++){const v=18+Math.abs(Math.sin(i*.55))*70*Math.exp(-Math.pow((i-23)/18,2));h+='<b style="--h:'+Math.round(v)+'%;animation-delay:'+(i*0.05).toFixed(2)+'s"></b>'}
 w.innerHTML=h;
 function bars(id){let s='';for(let i=0;i<14;i++){s+='<i style="--h:'+(24+Math.round(Math.random()*70))+'px;animation-delay:'+(i*.13).toFixed(2)+'s"></i>'}$(id).innerHTML=s}
 bars('#barsL');bars('#barsR');
})();

// --- giao diện sáng/tối ---
function setTheme(t){document.documentElement.setAttribute('data-theme',t);$('#themeIc').textContent=t==='dark'?'🌙':'☀️';store.set('theme',t)}
$('#theme').addEventListener('click',()=>setTheme(document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark'));
setTheme(document.documentElement.getAttribute('data-theme'));

// --- điều hướng ---
document.querySelectorAll('nav a').forEach(a=>a.addEventListener('click',e=>{
 if(a.id==='n4')return; // Thông số: để trình duyệt chuyển sang /thongso
 e.preventDefault();document.querySelectorAll('nav a').forEach(x=>x.classList.remove('on'));a.classList.add('on');
 if(a.id==='n3'){const d=$('#about');if(d.showModal)d.showModal()}
 else if(a.id==='n2')$('#lichsu').scrollIntoView({behavior:'smooth'});
 else window.scrollTo({top:0,behavior:'smooth'});
}));

function toast(m){const t=$('#toast');t.textContent=m;t.style.display='block';clearTimeout(toast.t);toast.t=setTimeout(()=>t.style.display='none',2600)}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}

// --- lịch sử ---
function render(){
 const box=$('#log');
 if(!hist.length){box.innerHTML='<div class="empty">Chưa có lệnh nào. Thử gõ “mở bài Lạc Trôi” hoặc hỏi “hôm nay ăn gì?”.</div>';$('#more').hidden=true;return}
 const list=expanded?hist:hist.slice(0,4);
 box.innerHTML=list.map((h,i)=>{
  const ic=h.kind==='play'?'♫':h.kind==='chat'?(EMO[h.emo]||'💬'):h.kind==='err'?'⚠️':'🔊';
  return '<div class="item" data-i="'+i+'"><div class="ic '+(h.kind==='chat'?'chat':h.kind==='err'?'err':h.kind==='ctrl'?'ctrl':'')+'">'+ic+'</div>'+
   '<div style="min-width:0"><div class="q">'+esc(h.text)+'</div><div class="r '+(h.kind==='err'?'err':'')+'">'+esc(h.result)+'</div></div>'+
   '<button class="rb" title="Gửi lại" data-act="again"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M7 4v16l13-8z"/></svg></button>'+
   '<button class="mb" title="Thêm" data-act="menu">⋯</button>'+
   '<div class="menu"><button data-act="again">Gửi lại</button><button data-act="del">Xóa</button></div></div>';
 }).join('');
 $('#more').hidden=hist.length<=4;$('#more').textContent=expanded?'Thu gọn ‹':'Xem thêm ›';
}
function addHist(text,kind,result,emo){hist.unshift({text,kind,result,emo:emo||''});hist=hist.slice(0,40);store.set('hist',hist);render()}
$('#more').addEventListener('click',()=>{expanded=!expanded;render()});
$('#log').addEventListener('click',e=>{
 const b=e.target.closest('[data-act]');if(!b){return}
 const it=b.closest('.item'),i=+it.dataset.i,act=b.dataset.act;
 if(act==='menu'){const m=it.querySelector('.menu');const o=m.classList.contains('open');document.querySelectorAll('.menu').forEach(x=>x.classList.remove('open'));if(!o)m.classList.add('open');return}
 document.querySelectorAll('.menu').forEach(x=>x.classList.remove('open'));
 if(act==='again')send(hist[i].text);
 if(act==='del'){hist.splice(i,1);store.set('hist',hist);render()}
});
document.addEventListener('click',e=>{if(!e.target.closest('.item'))document.querySelectorAll('.menu').forEach(x=>x.classList.remove('open'))});

// --- khung "đang phát / trả lời" ---
function showNow(big,t,s,a){const n=$('#now');n.classList.add('show');$('#nb').textContent=big;$('#nt').textContent=t||'';$('#ns').textContent=s||'';$('#na').textContent=a||''}

// --- gửi lệnh ---
async function send(text){
 text=(text||'').trim();if(!text||busy)return;
 busy=true;$('#go').disabled=true;$('#go').classList.add('busy');$('#gol').textContent='Đang xử lý';
 showNow('⏳','Đang xử lý…','Tìm bài và tải nhạc có thể mất vài giây','');
 try{
  const r=await fetch('/say?q='+encodeURIComponent(text));const d=await r.json();
  if(d.action==='play'){const t=d.title||d.title_ascii;showNow('♫',t,(d.artist||'')+' · đã gửi cho ESP32','');addHist(text,'play','Đã gửi cho ESP32: '+t)}
  else if(d.action==='stop'){showNow('🔇','Đã tắt nhạc','','');addHist(text,'ctrl','Đã tắt nhạc')}
  else if(d.action==='louder'){showNow('🔊','Đã tăng âm lượng','','');addHist(text,'ctrl','Đã tăng âm lượng')}
  else if(d.action==='quieter'){showNow('🔉','Đã giảm âm lượng','','');addHist(text,'ctrl','Đã giảm âm lượng')}
  else if(d.action==='chat'){const e=EMO[d.emotion]||'😊';showNow(e,'Trả lời',d.speak?'Loa đang đọc câu trả lời':'(Loa chưa đọc được: xem cửa sổ server)',d.answer);addHist(text,'chat',d.answer,d.emotion)}
  else{const m='Lỗi: '+(d.message||'không có phản hồi')+(/nhac/i.test(d.message||'')?'. Thử lại hoặc chạy: pip install -U yt-dlp':'');showNow('⚠️','Chưa làm được',m,'');addHist(text,'err',m)}
 }catch(e){showNow('⚠️','Không nối được máy chủ',String(e),'');addHist(text,'err','Không nối được máy chủ')}
 busy=false;$('#go').disabled=false;$('#go').classList.remove('busy');$('#gol').textContent='Phát';
}
$('#f').addEventListener('submit',e=>{e.preventDefault();const t=$('#q').value;$('#q').value='';$('#cn').textContent='0';send(t)});
$('#q').addEventListener('input',()=>$('#cn').textContent=$('#q').value.length);
document.querySelectorAll('.chip[data-q]').forEach(b=>b.addEventListener('click',()=>send(b.dataset.q)));

// --- nút nói (nhận dạng giọng nói của trình duyệt Chrome/Edge, dùng được khi mở bằng localhost) ---
const SR=window.SpeechRecognition||window.webkitSpeechRecognition;
$('#mic').addEventListener('click',()=>{
 if(!SR){toast('Trình duyệt này không có nhận dạng giọng nói. Dùng Chrome hoặc Edge, mở bằng http://localhost:8000');return}
 const m=$('#mic'),rec=new SR();rec.lang='vi-VN';rec.interimResults=false;
 m.classList.add('rec');$('#micl').textContent='Đang nghe…';
 rec.onresult=ev=>send(ev.results[0][0].transcript);
 rec.onerror=ev=>toast(ev.error==='not-allowed'?'Chưa cho phép micro cho trang này':'Không nghe được, thử lại nhé');
 rec.onend=()=>{m.classList.remove('rec');$('#micl').textContent='Nói'};
 try{rec.start()}catch(e){}
});
render();
</script></body></html>
"""


# ---------- Số đo do ESP32 gửi lên, cho trang Thông số (/thongso) ----------
TELE_LOCK = threading.Lock()
TELE = {}                                   # số đo mới nhất: v (V), i (mA), p (% pin), c (đang sạc), r (RSSI), st (trạng thái nguồn), h (RAM trống), vol, up (giây), cpu
TELE_SEEN = 0.0                             # lúc nhận số đo gần nhất
HIST = collections.deque(maxlen=1500)       # (lúc, V, mA, RSSI): ~40 phút nếu ESP32 báo 1,5 giây một lần
REC = {}                                    # lần ghi âm gần nhất (ESP32 báo qua /rec, kể cả khi bị loại)
STT = {}                                    # lần nhận dạng gần nhất
ENERGY = {}                                 # trạng thái -> dòng điện trung bình tích lũy
ENERGY_AT = ""
COUNTS = {"voice": 0, "rejected": 0, "chat": 0, "play": 0}
BTN = {"mask": 0, "count": [0, 0, 0], "glitch": 0, "bounce": 0}   # nút bấm: trạng thái đang giữ, số lần nhấn, xung nhiễu bị lọc, số lần nảy
BTN_EV = collections.deque(maxlen=30)       # sự kiện nút: (lúc nhả, nút, thời gian giữ ms, số lần nảy)
AUD = {}                                    # âm thanh quanh MAX98357A: đỉnh/RMS trước và sau gain phần mềm, đường bao 24 ô
AUD_SEEN = 0.0
STARTED = time.time()
STATE_NAMES = ("IDLE", "REC", "TX", "WAIT", "SPEAK", "PLAY", "ECO", "SLEEP")


def _num(params, key, cast=float):
    try:
        return cast((params.get(key) or [""])[0])
    except ValueError:
        return None


def note_buttons(params, now):
    """Số đo nút bấm do tác vụ đọc nút 1 kHz trên ESP32 gửi lên: bt (mặt nạ đang giữ), bc (đếm 3 nút), bg, bb, be (sự kiện nút,ms,nảy,tuổi nối bằng _)."""
    if "bt" not in params:
        return
    with TELE_LOCK:
        mask = _num(params, "bt", int)
        if mask is not None:
            BTN["mask"] = mask
        try:
            cnt = [int(x) for x in (params.get("bc") or [""])[0].split(",")]
            if len(cnt) == 3:
                BTN["count"] = cnt
        except ValueError:
            pass
        for k in ("bg", "bb"):
            v = _num(params, k, int)
            if v is not None:
                BTN["glitch" if k == "bg" else "bounce"] = v
        for item in (params.get("be") or [""])[0].split("_"):
            try:
                i, dur, bn, age = [int(x) for x in item.split(",")]
            except ValueError:
                continue
            if 0 <= i <= 2:
                BTN_EV.append((now - age / 1000.0, i, dur, bn))


def note_audio(params, now):
    """Âm thanh loa trước/sau gain phần mềm (ngay trước MAX98357A): pp/pr đỉnh/RMS trước, qp/qr sau, ae/ao đường bao 24 ô (0-9a-z -> -60..0 dBFS)."""
    global AUD_SEEN
    if "pp" not in params:
        return
    def env(key):
        txt = (params.get(key) or [""])[0][:24]
        out = []
        for ch in txt:
            v = int(ch, 36) if ch.isalnum() else 0
            out.append(round(-60.0 + v * 60.0 / 35.0, 1))
        return out
    with TELE_LOCK:
        AUD.clear()
        AUD.update({"pp": _num(params, "pp", int), "pr": _num(params, "pr", int), "qp": _num(params, "qp", int), "qr": _num(params, "qr", int),
                    "ae": env("ae"), "ao": env("ao")})
        AUD_SEEN = now


def note_telemetry(params):
    """Ghi số đo ESP32 gắn kèm trong lần hỏi /poll."""
    global TELE_SEEN
    st = (params.get("st") or [""])[0][:8]
    t = {"v": _num(params, "v"), "i": _num(params, "i"), "p": _num(params, "p", int), "c": _num(params, "c", int),
         "r": _num(params, "r", int), "h": _num(params, "h", int), "vol": _num(params, "vol", int),
         "up": _num(params, "up", int), "cpu": _num(params, "cpu", int)}
    now = time.time()
    note_buttons(params, now)
    note_audio(params, now)
    if all(x is None for x in t.values()):
        return
    if st in STATE_NAMES:
        t["st"] = st
    with TELE_LOCK:
        TELE.update({k: v for k, v in t.items() if v is not None})
        TELE_SEEN = now
        HIST.append((now, TELE.get("v"), TELE.get("i"), TELE.get("r")))


def note_record(params):
    """ESP32 báo kết quả một lần ghi âm: đỉnh, thời lượng, phổ FFT, 16 dải, kết quả kiểm tra."""
    bands = []
    for x in (params.get("b") or [""])[0].split(","):
        try:
            bands.append(max(0, min(100, int(x))))
        except ValueError:
            pass
    rec = {"at": time.time(), "peak": _num(params, "peak", int), "dur": _num(params, "dur", int), "ratio": _num(params, "ratio"),
           "hz": _num(params, "hz", int), "cen": _num(params, "cen", int), "res": _num(params, "res", int), "b": bands[:16]}
    with TELE_LOCK:
        REC.clear()
        REC.update(rec)
        COUNTS["voice"] += 1
        if rec["res"]:
            COUNTS["rejected"] += 1


def note_energy(rows, stamp):
    global ENERGY_AT
    with TELE_LOCK:
        for name, n, secs, ma, ma_max, vv, mw in rows:
            ENERGY[name] = {"n": n, "sec": round(secs, 1), "ma": round(ma, 1), "max": round(ma_max, 1), "v": round(vv, 2), "mw": round(mw)}
        ENERGY_AT = stamp


def load_energy_csv():
    """Đọc lại khối số liệu gần nhất trong nang_luong.csv để bảng có số ngay khi mở trang."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nang_luong.csv")
    try:
        lines = open(path, encoding="utf-8").read().splitlines()[1:]
    except OSError:
        return
    last = {}
    stamp = ""
    for ln in lines:
        f = ln.split(",")
        if len(f) < 8:
            continue
        try:
            last[f[1]] = (int(f[2]), float(f[3]), float(f[4]), float(f[5]), float(f[6]), float(f[7]))
            stamp = f[0]
        except ValueError:
            continue
    rows = [(k, v[0], v[1], v[2], v[3], v[4], v[5]) for k, v in last.items()]
    if rows:
        note_energy(rows, stamp + " (đọc từ nang_luong.csv)")


def stats_snapshot():
    now = time.time()
    with TELE_LOCK:
        hist = [h for h in HIST if now - h[0] <= 600]
        step = max(1, len(hist) // 260)
        hist = hist[::step]
        return {
            "now": now, "seen_ago": (now - TELE_SEEN) if TELE_SEEN else None, "tele": dict(TELE),
            "hist": [[round(now - h[0], 1), h[1], h[2], h[3]] for h in hist],
            "rec": dict(REC), "stt": dict(STT), "energy": dict(ENERGY), "energy_at": ENERGY_AT,
            "counts": dict(COUNTS), "server_up": now - STARTED,
            "btn": {"mask": BTN["mask"], "count": list(BTN["count"]), "glitch": BTN["glitch"], "bounce": BTN["bounce"],
                    "ev": [[round(now - e[0], 1), e[1], e[2], e[3]] for e in list(BTN_EV)[-30:]]},
            "aud": dict(AUD, ago=(now - AUD_SEEN) if AUD_SEEN else None, vol_gain=TELE.get("vol")),
            "mic": dict(MIC_STAGES),
            "config": {"target_peak": TARGET_PEAK, "max_gain": MAX_GAIN, "min_peak": 800, "clip_peak": 32000, "min_ratio": 0.55},
        }


def build_stats_page():
    """Trang Thông số dùng chung giao diện (màu, thanh trên, nút sáng/tối) với trang chủ."""
    css = re.search(r"<style>(.*?)/\* phần đầu \*/", PAGE, re.S).group(1)
    head = re.search(r"<header class=\"top\">.*?</header>", PAGE, re.S).group(0)
    head = head.replace('href="#top" class="on" id="n1"', 'href="/#top" id="n1"').replace('href="#lichsu"', 'href="/#lichsu"')
    head = head.replace('href="#gioithieu"', 'href="/#gioithieu"').replace('<a href="/thongso" id="n4">', '<a href="/thongso" class="on" id="n4">')
    return STATS_TEMPLATE.replace("/*BASE_CSS*/", css).replace("<!--HEADER-->", head)


STATS_TEMPLATE = r"""<!doctype html>
<html lang="vi" data-theme="light"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Thông số hệ thống · Nhạc của Trưởng</title>
<script>
(function(){var t='light';try{t=localStorage.getItem('theme')||(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light');}catch(e){}document.documentElement.setAttribute('data-theme',t);})();
</script>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Nunito:wght@400;600;700;800;900&display=swap" rel="stylesheet">
<style>
/*BASE_CSS*/
.card{background:var(--card);border:1px solid var(--line);border-radius:28px;box-shadow:var(--shadow);padding:22px;margin-top:20px;backdrop-filter:blur(10px)}
.card h2{margin:0 0 4px;font-size:21px;font-weight:800;display:flex;align-items:center;gap:10px}
.card h2 svg{width:28px;height:28px;color:var(--p1);flex:none}
.sub{margin:0 0 14px;color:var(--mut);font-weight:600;font-size:14px}
.ptitle{margin:26px 0 0;display:flex;align-items:flex-end;justify-content:space-between;gap:12px;flex-wrap:wrap}
.ptitle h1{margin:0;font-size:clamp(30px,5vw,46px);font-weight:900;letter-spacing:-1px;line-height:1.05}
.ptitle h1 span{background:linear-gradient(90deg,var(--p1),#7c8cff 70%,#46b8ff);-webkit-background-clip:text;background-clip:text;color:transparent}
.link{display:inline-flex;align-items:center;gap:8px;padding:6px 14px 6px 10px;border-radius:999px;background:var(--soft);border:1px solid var(--line);font-weight:800;font-size:14px;white-space:nowrap}
.dot{width:10px;height:10px;border-radius:50%;background:var(--mut);flex:none}
.dot.ok{background:var(--ok);box-shadow:0 0 0 0 rgba(76,217,160,.6);animation:pl 1.6s infinite}
.dot.warn{background:#f5b53d}.dot.bad{background:var(--err)}
@keyframes pl{0%{box-shadow:0 0 0 0 rgba(76,217,160,.55)}100%{box-shadow:0 0 0 10px rgba(76,217,160,0)}}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px}
.tile{background:var(--soft);border:1px solid var(--line);border-radius:20px;padding:14px 16px;min-width:0}
.tile .k{font-size:13px;color:var(--mut);font-weight:700;display:flex;align-items:center;gap:6px}
.tile .v{font-size:30px;font-weight:900;letter-spacing:-.5px;line-height:1.15;margin-top:2px;white-space:nowrap}
.tile .v small{font-size:14px;font-weight:700;color:var(--mut);margin-left:4px;letter-spacing:0}
.tile .n{font-size:12.5px;color:var(--mut);font-weight:600;margin-top:2px;min-height:18px}
.tile.big{grid-column:span 2}
.pill{display:inline-block;padding:3px 12px;border-radius:999px;font-weight:800;font-size:14px;background:linear-gradient(90deg,var(--p1),var(--p2));color:#fff}
.pill.ok{background:var(--ok);color:#0b2a1f}.pill.bad{background:var(--err);color:#33060f}.pill.idle{background:var(--line);color:var(--ink)}
.bat{height:12px;border-radius:8px;background:var(--line);overflow:hidden;margin-top:8px}
.bat i{display:block;height:100%;width:0;border-radius:8px;background:linear-gradient(90deg,var(--p1),#46b8ff);transition:width .6s}
.rssi{display:inline-flex;align-items:flex-end;gap:3px;height:20px;margin-left:8px}
.rssi i{width:5px;border-radius:2px;background:var(--line)}.rssi i.on{background:var(--p1)}
.charts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.chart.wide{grid-column:1/-1}
.chart{background:var(--soft);border:1px solid var(--line);border-radius:20px;padding:12px 14px 6px;min-width:0}
.chart h3{margin:0;font-size:15px;font-weight:800;display:flex;justify-content:space-between;gap:8px;align-items:baseline}
.chart h3 b{font-size:20px;font-weight:900}
.chart h3 small{font-size:12px;font-weight:700;color:var(--mut)}
.chart svg{width:100%;height:auto}
.chart .st{font-size:12px;color:var(--mut);font-weight:700;display:flex;gap:14px;padding:0 2px 6px;flex-wrap:wrap}
.empty{padding:34px 0;text-align:center;color:var(--mut);font-weight:700}
table{width:100%;border-collapse:collapse;font-size:14.5px}
th,td{padding:9px 10px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
th:first-child,td:first-child{text-align:left}
th{color:var(--mut);font-size:12.5px;font-weight:800}
tr.cur td{background:rgba(90,61,240,.12);font-weight:800}
tr.cur td:first-child{border-radius:12px 0 0 12px}tr.cur td:last-child{border-radius:0 12px 12px 0}
.scr{overflow-x:auto;margin:0 -6px;padding:0 6px}
.mini{display:inline-block;height:8px;border-radius:5px;background:linear-gradient(90deg,var(--p1),#46b8ff);vertical-align:middle;min-width:2px}
.good{color:var(--ok);font-weight:800}
.ctl{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:0 0 12px;font-weight:700;font-size:14px;color:var(--mut)}
.ctl input{width:110px;padding:7px 12px;border-radius:12px;border:1.5px solid var(--line);background:var(--soft);color:var(--ink);font:inherit;font-weight:800}
.spec{display:flex;align-items:flex-end;gap:5px;height:130px;padding:6px 4px 0}
.spec div{flex:1;min-width:0;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;height:100%}
.spec i{display:block;width:100%;border-radius:6px 6px 2px 2px;background:var(--p1);min-height:3px;transition:height .5s}
.spec i.out{background:#f5b53d}
.spl{display:flex;gap:5px;padding:4px 4px 0;font-size:10.5px;color:var(--mut);font-weight:700}
.spl span{flex:1;text-align:center;min-width:0;overflow:hidden}
.two{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.say{background:var(--soft);border:1px solid var(--line);border-radius:18px;padding:12px 16px;font-weight:700;margin-top:10px;word-break:break-word}
.say small{display:block;color:var(--mut);font-size:12.5px;font-weight:700}
.cfg{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:8px 22px}
.cfg div{display:flex;justify-content:space-between;gap:10px;padding:7px 0;border-bottom:1px dashed var(--line);font-size:14.5px}
.cfg div span{color:var(--mut);font-weight:700}.cfg div b{text-align:right}
.foot{margin:26px 0 0;text-align:center;color:var(--mut);font-weight:600;font-size:13.5px}
.banner{display:none;margin-top:16px;padding:12px 18px;border-radius:18px;background:var(--err);color:#33060f;font-weight:800}
.flow{display:flex;flex-wrap:wrap;align-items:center;gap:6px 4px;margin:0 0 14px}
.flow b{padding:6px 12px;border-radius:999px;background:var(--soft);border:1px solid var(--line);font-size:13px;font-weight:800}
.flow i{font-style:normal;color:var(--mut);font-weight:900}
.btns{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
.bt{background:var(--soft);border:1px solid var(--line);border-radius:20px;padding:14px 16px;min-width:0;transition:background .12s,border-color .12s}
.bt.on{background:rgba(90,61,240,.16);border-color:var(--p1)}
.bt .k{font-size:13px;color:var(--mut);font-weight:700;display:flex;align-items:center;gap:8px}
.bt .lamp{width:14px;height:14px;border-radius:50%;background:var(--line);flex:none}
.bt.on .lamp{background:var(--p1);box-shadow:0 0 0 5px rgba(90,61,240,.25)}
.bt .v{font-size:28px;font-weight:900;line-height:1.15;margin-top:2px}.bt .v small{font-size:13px;color:var(--mut);font-weight:700;margin-left:4px}
.bt .n{font-size:12.5px;color:var(--mut);font-weight:600;margin-top:2px}
.hist{display:flex;align-items:flex-end;gap:8px;height:96px;padding:4px 2px 0}
.hist div{flex:1;min-width:0;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;height:100%;font-size:12px;font-weight:800}
.hist i{display:block;width:100%;border-radius:6px 6px 2px 2px;background:var(--p1);min-height:2px;transition:height .4s}
.hl{display:flex;gap:8px;padding:4px 2px 0;font-size:11.5px;color:var(--mut);font-weight:700}.hl span{flex:1;text-align:center;min-width:0}
.ab{display:flex;align-items:flex-end;gap:2px;height:120px;padding:2px 2px 0;position:relative;border-bottom:1px solid var(--line)}
.ab i{flex:1;min-width:0;border-radius:3px 3px 0 0;background:var(--p1);transition:height .15s;min-height:1px}
.ab.post i{background:#e0773c}
.ab .gl{position:absolute;left:0;right:0;border-top:1px dashed var(--line);pointer-events:none}
.ab .gl em{position:absolute;left:2px;top:1px;font-size:10.5px;font-style:normal;font-weight:700;color:var(--mut);background:var(--soft);padding:0 4px;border-radius:5px}
.ab.off i{opacity:.25}
.wf{background:var(--soft);border:1px solid var(--line);border-radius:18px;padding:10px 12px 6px;min-width:0}
.wf h3{margin:0;font-size:14.5px;font-weight:800;display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;align-items:baseline}
.wf h3 small{font-size:12px;color:var(--mut);font-weight:700}
.wf svg{width:100%;height:74px;display:block}
.note{margin:12px 0 0;padding:10px 14px;border-radius:14px;background:var(--soft);border:1px dashed var(--line);font-size:13.5px;font-weight:600;color:var(--mut)}
@media (max-width:820px){
 .top{flex-wrap:wrap;gap:10px;padding:10px 14px}.sep{display:none}
 nav{order:3;width:100%;flex:none;justify-content:space-between}nav a{padding:8px 6px;font-size:13.5px;gap:5px}nav a.on::after{bottom:-2px}nav svg{width:18px;height:18px}
 .brand{order:1;font-size:17px}.theme{order:2;padding:5px 6px}.theme .tic{display:none}
 .btns{grid-template-columns:minmax(0,1fr)}
 .two,.charts{grid-template-columns:minmax(0,1fr)}.tile.big{grid-column:span 1}.tile .v{font-size:26px}.card{padding:18px}
}
@media (prefers-reduced-motion:reduce){*{animation:none!important}}
</style></head><body>
<div class="wrap">
<!--HEADER-->

<div class="ptitle">
 <h1>Thông số <span>hệ thống</span></h1>
 <div class="link"><span class="dot" id="dot"></span><span id="conn">Đang kết nối…</span></div>
</div>
<p class="sub" style="margin-top:8px">Số đo trực tiếp từ ESP32 (cảm biến INA219, mic INMP441, Wi-Fi) và các thông số xử lý trong báo cáo. Trang tự cập nhật mỗi giây.</p>
<div class="banner" id="banner">Mất kết nối với máy chủ nhac_server.py. Đang thử lại…</div>

<section class="card" id="live">
 <h2><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg>Trạng thái hiện tại</h2>
 <p class="sub">Điện áp và dòng đo bằng INA219 (điện trở shunt 0,1 Ω, đo phía pin), công suất = điện áp × dòng.</p>
 <div class="tiles">
  <div class="tile big"><div class="k">Pin</div><div class="v"><span id="pct">–</span><small>%</small></div><div class="bat"><i id="batbar"></i></div><div class="n" id="pctn">Ước lượng từ điện áp pin</div></div>
  <div class="tile"><div class="k">Điện áp pin</div><div class="v"><span id="v">–</span><small>V</small></div><div class="n">đã bù sụt áp</div></div>
  <div class="tile"><div class="k">Dòng từ pin</div><div class="v"><span id="i">–</span><small>mA</small></div><div class="n" id="in">&nbsp;</div></div>
  <div class="tile"><div class="k">Công suất</div><div class="v"><span id="w">–</span><small>mW</small></div><div class="n">V × I</div></div>
  <div class="tile"><div class="k">Trạng thái nguồn</div><div class="v" style="font-size:20px;padding-top:6px"><span class="pill" id="st">–</span></div><div class="n" id="stn">&nbsp;</div></div>
  <div class="tile"><div class="k">Wi-Fi (RSSI)<span class="rssi" id="rssibars"><i style="height:6px"></i><i style="height:10px"></i><i style="height:15px"></i><i style="height:20px"></i></span></div><div class="v"><span id="r">–</span><small>dBm</small></div><div class="n" id="rn">&nbsp;</div></div>
  <div class="tile"><div class="k">CPU</div><div class="v"><span id="cpu">–</span><small>MHz</small></div><div class="n">80 MHz khi tiết kiệm</div></div>
  <div class="tile"><div class="k">RAM trống</div><div class="v"><span id="h">–</span><small>KB</small></div><div class="n">heap của ESP32</div></div>
  <div class="tile"><div class="k">Âm lượng</div><div class="v"><span id="vol">–</span><small>/ 10</small></div><div class="n" id="voln">&nbsp;</div></div>
  <div class="tile"><div class="k">ESP32 chạy được</div><div class="v" style="font-size:24px;padding-top:4px"><span id="up">–</span></div><div class="n">từ lúc bật nguồn</div></div>
 </div>
</section>

<section class="card" id="trend">
 <h2><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 17 9 11l4 4 8-9"/><path d="M15 6h6v6"/></svg>Biểu đồ trực tiếp (10 phút gần nhất)</h2>
 <p class="sub">Mỗi điểm là một lần ESP32 báo số đo (khoảng 1,5 giây một lần, 3 giây khi tiết kiệm điện).</p>
 <div class="charts">
  <div class="chart"><h3>Dòng điện từ pin <b id="c1v">–</b></h3><div class="st" id="c1s"></div><div id="c1"></div></div>
  <div class="chart"><h3>Điện áp pin <b id="c2v">–</b></h3><div class="st" id="c2s"></div><div id="c2"></div></div>
  <div class="chart wide"><h3>Cường độ Wi-Fi <b id="c3v">–</b></h3><div class="st" id="c3s"></div><div id="c3"></div></div>
 </div>
</section>

<section class="card" id="nl">
 <h2><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="8" width="17" height="9" rx="2"/><path d="M22 11v3"/><path d="M6 11v3M10 11v3"/></svg>Năng lượng theo trạng thái</h2>
 <p class="sub" id="nlsub">Trung bình tích lũy từ lúc bật nguồn ESP32 (lấy mẫu 100 lần mỗi giây), cập nhật mỗi 30 giây khi ESP32 rảnh.</p>
 <div class="ctl">Dung lượng pin <input id="cap" type="number" min="100" max="20000" step="100" value="2000"> mAh
  <span>Thời gian chạy = dung lượng × 3,7 V ÷ công suất (mục 5.4 của báo cáo)</span></div>
 <div class="scr"><table id="tbl"><thead><tr><th>Trạng thái</th><th>Dòng đo (mA)</th><th>Công suất (mW)</th><th>Dòng lớn nhất</th><th>Thời gian đo</th><th>Báo cáo (mA)</th><th>So với rảnh</th><th>Chạy được</th></tr></thead><tbody></tbody></table></div>
 <p class="sub" style="margin:12px 0 0" id="nlat"></p>
</section>

<section class="card" id="am">
 <h2><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v4"/></svg>Lần nói gần nhất</h2>
 <p class="sub">ESP32 tự kiểm tra (đỉnh biên độ và FFT 256 điểm) trước khi gửi lên máy tính; máy tính làm sạch, khuếch đại tự động rồi nhờ Whisper nhận dạng.</p>
 <div class="two">
  <div>
   <div class="tiles" style="grid-template-columns:repeat(auto-fill,minmax(130px,1fr))">
    <div class="tile"><div class="k">Kết quả kiểm tra</div><div class="v" style="font-size:18px;padding-top:6px"><span class="pill idle" id="rres">Chưa có</span></div><div class="n" id="rwhy">&nbsp;</div></div>
    <div class="tile"><div class="k">Đỉnh biên độ</div><div class="v"><span id="rpeak">–</span></div><div class="n">thang 32 768</div></div>
    <div class="tile"><div class="k">Thời lượng</div><div class="v"><span id="rdur">–</span><small>giây</small></div><div class="n">&nbsp;</div></div>
    <div class="tile"><div class="k">Tỉ lệ tiếng nói</div><div class="v"><span id="rratio">–</span></div><div class="n">cần từ 0,55</div></div>
    <div class="tile"><div class="k">Tần số đỉnh</div><div class="v"><span id="rhz">–</span><small>Hz</small></div><div class="n">độ phân giải 62,5 Hz</div></div>
    <div class="tile"><div class="k">Trọng tâm phổ</div><div class="v"><span id="rcen">–</span><small>Hz</small></div><div class="n">&nbsp;</div></div>
   </div>
  </div>
  <div>
   <div class="k" style="font-weight:800;color:var(--mut);font-size:13px">Phổ 16 dải (xanh: dải tiếng nói 125 đến 3 375 Hz, vàng: ngoài dải)</div>
   <div class="spec" id="spec"></div><div class="spl" id="spl"></div>
  </div>
 </div>
 <div class="tiles" style="margin-top:14px;grid-template-columns:repeat(auto-fill,minmax(140px,1fr))">
  <div class="tile"><div class="k">Mức p98 trước khuếch đại</div><div class="v"><span id="sp98">–</span></div><div class="n">biên độ mẫu thứ 98%</div></div>
  <div class="tile"><div class="k">Hệ số khuếch đại</div><div class="v"><span id="sgain">–</span><small>lần</small></div><div class="n" id="sgn">đưa về 9 000, tối đa 12</div></div>
  <div class="tile"><div class="k">Nhận dạng (Whisper)</div><div class="v"><span id="sms">–</span><small>ms</small></div><div class="n">gồm cả mạng</div></div>
  <div class="tile"><div class="k">Tổng xử lý</div><div class="v"><span id="stot">–</span><small>ms</small></div><div class="n" id="sact">&nbsp;</div></div>
 </div>
 <div class="say"><small>Whisper nghe được</small><span id="stext">Chưa có lần nói nào.</span></div>
 <p class="sub" style="margin:12px 0 0" id="cnt"></p>
</section>

<section class="card" id="nut">
 <h2><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3.5"/></svg>Xử lý tín hiệu nút bấm</h2>
 <p class="sub">Ba nút nối với chân kéo lên bằng điện trở trong của ESP32 (nhấn = mức thấp). Một tác vụ riêng đọc cả ba nút 1 000 lần mỗi giây, lọc dội phím rồi đo thời gian giữ.</p>
 <div class="flow"><b>Đọc thô 1 kHz</b><i>→</i><b>Chống dội 15 ms</b><i>→</i><b>Đo thời gian giữ</b><i>→</i><b>Phân loại: nhanh / giữ ≥ 450 ms</b><i>→</i><b>Khóa 250 ms chống bấm trùng</b></div>
 <div class="btns">
  <div class="bt" id="b0"><div class="k"><span class="lamp"></span>TALK · chân 13</div><div class="v"><span id="bc0">0</span><small>lần nhấn</small></div><div class="n">Đang nghe nhạc: nhanh = tạm dừng/phát tiếp, giữ ≥ 450 ms = nói. Ở mặt cười: giữ = nói.</div></div>
  <div class="bt" id="b1"><div class="k"><span class="lamp"></span>VOL+ · chân 16</div><div class="v"><span id="bc1">0</span><small>lần nhấn</small></div><div class="n">Tăng âm lượng một mức (tối đa 10)</div></div>
  <div class="bt" id="b2"><div class="k"><span class="lamp"></span>VOL− · chân 17</div><div class="v"><span id="bc2">0</span><small>lần nhấn</small></div><div class="n">Giảm âm lượng một mức (tối thiểu 0)</div></div>
 </div>
 <div class="tiles" style="margin-top:14px;grid-template-columns:repeat(auto-fill,minmax(150px,1fr))">
  <div class="tile"><div class="k">Cạnh thừa (dội phím)</div><div class="v"><span id="bbn">–</span></div><div class="n">đã bị bộ lọc 15 ms gộp lại</div></div>
  <div class="tile"><div class="k">Xung nhiễu bị bỏ</div><div class="v"><span id="bgl">–</span></div><div class="n">ngắn hơn 15 ms rồi trở lại mức cũ</div></div>
  <div class="tile"><div class="k">Giữ trung bình</div><div class="v"><span id="bav">–</span><small>ms</small></div><div class="n" id="bavn">&nbsp;</div></div>
  <div class="tile"><div class="k">Nảy trung bình</div><div class="v"><span id="bbv">–</span></div><div class="n">cạnh thừa mỗi lần nhấn</div></div>
 </div>
 <div class="wf" style="margin-top:16px"><h3>Dạng sóng 30 giây gần nhất <small>mức 1 = đang nhấn · mức 0 = đã thả (sau lọc chống dội)</small></h3><svg id="btl" viewBox="0 0 640 162" style="height:auto"></svg></div>
 <div class="two" style="margin-top:14px">
  <div class="wf"><h3>Phóng to lúc nhấn <small id="bz1">–</small></h3><svg id="bzoom" viewBox="0 0 320 150" style="height:auto"></svg></div>
  <div class="wf"><h3>Cả lần nhấn, sau lọc <small id="bz2">–</small></h3><svg id="bfull" viewBox="0 0 320 150" style="height:auto"></svg></div>
 </div>
 <p class="sub" style="margin:8px 0 0" id="bzn"></p>
 <div class="two" style="margin-top:16px">
  <div>
   <div class="k" style="font-weight:800;color:var(--mut);font-size:13px;margin-bottom:6px">Các lần nhấn gần nhất</div>
   <div class="scr"><table id="btbl"><thead><tr><th>Lúc</th><th>Nút</th><th>Giữ (ms)</th><th>Nảy</th><th>Phân loại</th></tr></thead><tbody></tbody></table></div>
  </div>
  <div>
   <div class="k" style="font-weight:800;color:var(--mut);font-size:13px">Phân bố thời gian giữ (số lần)</div>
   <div class="hist" id="bhist"></div><div class="hl" id="bhl"></div>
  </div>
 </div>
 <p class="sub" style="margin:12px 0 0" id="bnote"></p>
</section>

<section class="card" id="ampli">
 <h2><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 5 6 9H2v6h4l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M19 5a10 10 0 0 1 0 14"/></svg>Âm thanh trước và sau khuếch đại</h2>
 <p class="sub">Hai đường: (1) tiếng ra loa, mẫu PCM đo ngay trước mạch khuếch đại MAX98357A, trước và sau gain phần mềm; (2) tiếng nói đi vào qua mic, máy tính lọc rồi khuếch đại tự động.</p>
 <h3 style="margin:6px 0 8px;font-size:16px;font-weight:800">Đường ra: bộ giải mã MP3 → gain phần mềm → MAX98357A → loa</h3>
 <div class="two">
  <div class="chart"><h3>Trước gain phần mềm <small>mẫu do bộ giải mã tạo ra</small></h3><div class="st"><span>đỉnh <b id="apk">–</b></span><span>RMS <b id="arm">–</b></span></div><div class="ab" id="ab0"></div></div>
  <div class="chart"><h3>Sau gain, vào MAX98357A <small>mẫu đẩy vào I2S</small></h3><div class="st"><span>đỉnh <b id="qpk">–</b></span><span>RMS <b id="qrm">–</b></span></div><div class="ab post" id="ab1"></div></div>
 </div>
 <div class="spl" style="padding:2px 4px 0;justify-content:space-between"><span style="flex:none">−1 giây</span><span style="flex:none">thang −60 đến 0 dBFS · mỗi cột 40 ms</span><span style="flex:none">bây giờ</span></div>
 <div class="tiles" style="margin-top:14px;grid-template-columns:repeat(auto-fill,minmax(150px,1fr))">
  <div class="tile"><div class="k">Gain phần mềm</div><div class="v"><span id="sgdb">–</span><small>dB</small></div><div class="n" id="sgn2">0,8 × mức² ÷ 100</div></div>
  <div class="tile"><div class="k">Gain đo được (RMS)</div><div class="v"><span id="mgdb">–</span><small>dB</small></div><div class="n">sau ÷ trước, kiểm chứng gain phần mềm</div></div>
  <div class="tile"><div class="k">MAX98357A (GAIN hở)</div><div class="v"><span>+9</span><small>dB</small></div><div class="n">giá trị danh định, cần đối chiếu bảng dữ liệu</div></div>
  <div class="tile"><div class="k">Tổng gain ước tính</div><div class="v"><span id="tgdb">–</span><small>dB</small></div><div class="n">phần mềm + mạch khuếch đại</div></div>
  <div class="tile"><div class="k">Dự trữ trước khi bị cắt</div><div class="v"><span id="hdr">–</span><small>dB</small></div><div class="n" id="hdn">0 dBFS là mức tối đa 16 bit</div></div>
  <div class="tile"><div class="k">Trạng thái loa</div><div class="v" style="font-size:18px;padding-top:6px"><span class="pill idle" id="aps">Không phát</span></div><div class="n" id="apn">&nbsp;</div></div>
 </div>
 <p class="note">Phần sau mạch MAX98357A là tín hiệu tương tự cấp thẳng cho loa, ESP32 không có chân nào đo được. Vì vậy trang chỉ đo số mẫu trước và sau gain phần mềm, còn độ lợi của mạch khuếch đại là giá trị danh định trong bảng dữ liệu.</p>
 <h3 style="margin:22px 0 8px;font-size:16px;font-weight:800">Đường vào: mic INMP441 → u-law → lọc 76 Hz → khuếch đại tự động → Whisper</h3>
 <div class="two">
  <div class="wf"><h3>① Gốc, sau giải mã u-law <small id="w0s">–</small></h3><svg id="w0" viewBox="0 0 320 74" preserveAspectRatio="none"></svg></div>
  <div class="wf"><h3>② Sau lọc thông cao 76 Hz <small id="w1s">–</small></h3><svg id="w1" viewBox="0 0 320 74" preserveAspectRatio="none"></svg></div>
 </div>
 <div class="wf" style="margin-top:14px"><h3>③ Sau khuếch đại tự động, gửi cho Whisper <small id="w2s">–</small></h3><svg id="w2" viewBox="0 0 320 74" preserveAspectRatio="none"></svg></div>
 <p class="sub" style="margin:12px 0 0" id="wnote">Cả ba hình dùng chung thang −50 đến 0 dBFS (hai bên trục là đỉnh biên độ mỗi 1/64 đoạn thu) nên nhìn thấy trực tiếp tiếng được nâng lên bao nhiêu.</p>
</section>

<section class="card" id="cau">
 <h2><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>Thông số xử lý (theo báo cáo)</h2>
 <p class="sub">Các giá trị cố định trong firmware và máy chủ, dùng để đối chiếu với số đo ở trên.</p>
 <div class="cfg" id="cfg"></div>
</section>

<p class="foot">Nhạc của Trưởng · dữ liệu do ESP32 gửi qua Wi-Fi, lưu tạm trong bộ nhớ máy chủ (mất khi tắt nhac_server.py; bảng năng lượng còn lưu trong nang_luong.csv).</p>
</div>

<script>
(function(){
const $=s=>document.querySelector(s);
const fmt=(x,d)=>(x==null||isNaN(x))?'–':Number(x).toFixed(d==null?1:d).replace('.',',');
const int=x=>(x==null||isNaN(x))?'–':Math.round(x).toLocaleString('vi-VN');
const STATE_VN={IDLE:'Rảnh, đầy đủ',ECO:'Tiết kiệm',SLEEP:'Ngủ',REC:'Ghi âm',TX:'Gửi âm thanh',WAIT:'Chờ máy tính',SPEAK:'Đọc câu trả lời',PLAY:'Phát nhạc'};
const STATE_HOW={IDLE:'Wi-Fi nối, CPU 240 MHz',ECO:'Sau 15 giây: CPU 80 MHz, Wi-Fi modem-sleep',SLEEP:'Sau 2 phút: light-sleep, tắt Wi-Fi và mic',REC:'Giữ nút TALK',TX:'Thả nút, tải lên',WAIT:'Nhận dạng, hiểu lệnh',SPEAK:'Hỏi một câu không phải nhạc',PLAY:'Nói "mở bài ..."'};
const ORDER=['IDLE','ECO','SLEEP','REC','TX','WAIT','SPEAK','PLAY'];
const REPORT={IDLE:282.6,ECO:143.4,SLEEP:72.8,REC:264.7,TX:276.5,WAIT:265.1,SPEAK:294.1,PLAY:300.7};
const BAND_EDGE=[1,2,3,4,5,6,8,10,13,17,22,29,38,50,70,95,128];
const store={get(k,d){try{return localStorage.getItem(k)||d}catch(e){return d}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};

/* giao diện sáng/tối */
function setTheme(t){document.documentElement.setAttribute('data-theme',t);$('#themeIc').textContent=t==='dark'?'🌙':'☀️';store.set('theme',t)}
$('#theme').addEventListener('click',()=>setTheme(document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark'));
setTheme(document.documentElement.getAttribute('data-theme'));

/* biểu đồ đường vẽ bằng SVG */
function chart(el,pts,o){
  const ys=pts.map(p=>p[1]).filter(v=>v!=null&&!isNaN(v));
  if(ys.length<2){el.innerHTML='<div class="empty">Đang chờ số liệu từ ESP32…</div>';return null}
  const W=Math.max(300,Math.round(el.clientWidth||480)),H=170,L=46,R=12,T=12,B=26;
  let lo=Math.min(...ys),hi=Math.max(...ys);
  if(hi-lo<o.span){const m=(hi+lo)/2;lo=m-o.span/2;hi=m+o.span/2}
  const pad=(hi-lo)*.12;lo-=pad;hi+=pad;
  const win=Math.max(60,Math.min(600,Math.max(...pts.map(p=>p[0]))));
  const X=s=>L+(W-L-R)*(1-s/win),Y=v=>T+(H-T-B)*(1-(v-lo)/(hi-lo));
  let g='';
  for(let k=0;k<=3;k++){const v=lo+(hi-lo)*k/3,y=Y(v);g+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+y+'" y2="'+y+'" stroke="var(--line)"/><text x="'+(L-8)+'" y="'+(y+4)+'" text-anchor="end" font-size="11.5" font-weight="700" fill="var(--mut)">'+fmt(v,o.dec)+'</text>'}
  const mins=win/60,ticks=mins>=5?[0,2.5,5,7.5,10].filter(m=>m<=mins+.01):[0,.5,1].filter(m=>m<=mins+.01);
  ticks.forEach(m=>{const x=X(m*60);g+='<text x="'+x+'" y="'+(H-6)+'" text-anchor="'+(m===0?'end':'middle')+'" font-size="11.5" font-weight="700" fill="var(--mut)">'+(m===0?'bây giờ':'−'+String(m).replace('.',',')+' phút')+'</text>'});
  let d='',first=null,last=null,prev=null;
  pts.slice().sort((a,b)=>b[0]-a[0]).forEach(p=>{if(p[1]==null)return;const x=X(p[0]),y=Y(p[1]);d+=(prev!=null&&(prev-p[0])>45?'M':(d?'L':'M'))+x.toFixed(1)+' '+y.toFixed(1);prev=p[0];if(!first)first=[x,y];last=[x,y]});
  const area=d+'L'+last[0].toFixed(1)+' '+(H-B)+'L'+first[0].toFixed(1)+' '+(H-B)+'Z';
  el.innerHTML='<svg viewBox="0 0 '+W+' '+H+'" role="img" aria-label="'+o.label+'">'+g+'<path d="'+area+'" fill="'+o.color+'" opacity=".13"/><path d="'+d+'" fill="none" stroke="'+o.color+'" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/><circle cx="'+last[0]+'" cy="'+last[1]+'" r="4.5" fill="'+o.color+'"/></svg>';
  return {min:Math.min(...ys),max:Math.max(...ys),avg:ys.reduce((a,b)=>a+b,0)/ys.length};
}
function stats(el,s,dec,unit){el.innerHTML=s?'<span>nhỏ nhất '+fmt(s.min,dec)+' '+unit+'</span><span>trung bình '+fmt(s.avg,dec)+' '+unit+'</span><span>lớn nhất '+fmt(s.max,dec)+' '+unit+'</span>':''}

function hhmm(sec){sec=Math.max(0,Math.round(sec));const h=Math.floor(sec/3600),m=Math.floor(sec%3600/60),s=sec%60;return h?h+' giờ '+m+' phút':m?m+' phút '+s+' giây':s+' giây'}
function ago(sec){sec=Math.round(sec);return sec<5?'vừa xong':sec<90?sec+' giây trước':Math.round(sec/60)+' phút trước'}
function hours(h){if(!isFinite(h)||h<=0)return '–';return h>=48?fmt(h/24,1)+' ngày':fmt(h,1)+' giờ'}

/* dung lượng pin */
const capEl=$('#cap');capEl.value=store.get('capmah','2000');
capEl.addEventListener('input',()=>{store.set('capmah',capEl.value);if(last)render(last)});

/* bảng cấu hình */
function cfgRows(c){return [
 ['Tần số lấy mẫu mic','16 kHz, 24 bit → 16 bit'],['Lọc DC (IIR bậc 1)','a = 0,995, cắt khoảng 13 Hz'],
 ['Nén u-law','8 bit, 16 KB/giây, sai số ≤ 4%'],['Lọc thông cao (máy tính)','a = 0,97, khoảng 76 Hz'],
 ['Khuếch đại tự động (AGC)','p98 → '+int(c.target_peak)+', tối đa '+c.max_gain+' lần'],['FFT trên ESP32','256 điểm, cửa sổ Hann, 62,5 Hz mỗi bin'],
 ['Dải tiếng nói','bin 2 đến 54 (125 đến 3 375 Hz)'],['Ngưỡng im lặng','đỉnh < '+c.min_peak],
 ['Ngưỡng gió / quá to','đỉnh ≥ '+int(c.clip_peak)],['Ngưỡng tiếng ồn','tỉ lệ phổ < '+fmt(c.min_ratio,2)],
 ['Đo dòng INA219','100 mẫu/giây, shunt 0,1 Ω, bước 0,1 mA'],['Báo cáo năng lượng','mỗi 30 giây khi rảnh'],
 ['Chế độ tiết kiệm','sau 15 giây: CPU 80 MHz, modem-sleep'],['Chế độ ngủ','sau 2 phút: light-sleep, đánh thức bằng nút'],
 ['Hỏi lệnh (poll)','1,5 giây (3 giây khi tiết kiệm)'],['Giọng đọc','edge-tts, nâng giọng 1,22 lần, to 1,9 lần'],
 ['Nhận dạng giọng nói','Whisper large-v3-turbo (Groq)'],['Hiểu lệnh và trả lời','gpt-oss-20b (Groq)'],
 ['Loa MAX98357A','VIN 5 V, gain = 0,8 × mức² / 100'],['Chân INA219','SDA 19, SCL 14']
].map(r=>'<div><span>'+r[0]+'</span><b>'+r[1]+'</b></div>').join('')}

let last=null;
function render(d){
  last=d;
  const t=d.tele||{};
  /* kết nối */
  const seen=d.seen_ago;
  const dot=$('#dot');
  if(seen==null){dot.className='dot bad';$('#conn').textContent='Chưa thấy ESP32 báo số đo'}
  else if(seen<8){dot.className='dot ok';$('#conn').textContent='ESP32 đang kết nối · cập nhật '+ago(seen)}
  else if(seen<40){dot.className='dot warn';$('#conn').textContent='ESP32 chậm · báo lần cuối '+ago(seen)}
  else{dot.className='dot bad';$('#conn').textContent=(t.st==='SLEEP'?'ESP32 đang ngủ? ':'Mất ESP32? ')+'Báo lần cuối '+ago(seen)}
  /* tiles */
  const v=t.v,i=t.i,w=(v!=null&&i!=null)?v*i:null;
  $('#pct').textContent=(t.p!=null&&t.p>=0)?t.p:'–';
  $('#batbar').style.width=(t.p!=null&&t.p>=0?t.p:0)+'%';
  $('#pctn').textContent=t.c?'Đang sạc':'Ước lượng từ điện áp pin';
  $('#v').textContent=fmt(v,2);$('#i').textContent=fmt(i,1);$('#w').textContent=int(w);
  $('#in').textContent=i==null?'':(i<0?'đang nạp vào pin':'đang xả');
  const st=t.st;$('#st').textContent=st?(STATE_VN[st]||st):'–';$('#stn').textContent=st?(STATE_HOW[st]||''):'';
  $('#r').textContent=t.r!=null?t.r:'–';
  const nb=t.r==null?0:t.r>-60?4:t.r>-70?3:t.r>-80?2:1;
  document.querySelectorAll('#rssibars i').forEach((e,k)=>e.className=k<nb?'on':'');
  $('#rn').textContent=t.r==null?'':t.r>-60?'Sóng mạnh':t.r>-70?'Sóng khá':t.r>-80?'Sóng yếu':'Sóng rất yếu';
  $('#cpu').textContent=t.cpu!=null?t.cpu:'–';
  $('#h').textContent=t.h!=null?fmt(t.h/1024,0):'–';
  $('#vol').textContent=t.vol!=null?t.vol:'–';
  $('#voln').textContent=t.vol!=null?'gain '+fmt(0.8*t.vol*t.vol/100,2):'';
  $('#up').textContent=t.up!=null?hhmm(t.up):'–';
  /* biểu đồ */
  const H=d.hist||[];
  const s1=chart($('#c1'),H.map(h=>[h[0],h[2]]),{color:'var(--p1)',span:40,dec:0,label:'Dòng điện theo thời gian'});
  const s2=chart($('#c2'),H.map(h=>[h[0],h[1]]),{color:'#2bb6a3',span:.1,dec:2,label:'Điện áp pin theo thời gian'});
  const s3=chart($('#c3'),H.map(h=>[h[0],h[3]]),{color:'#e0773c',span:10,dec:0,label:'Cường độ Wi-Fi theo thời gian'});
  $('#c1v').innerHTML=i!=null?fmt(i,0)+' <small>mA</small>':'–';
  $('#c2v').innerHTML=v!=null?fmt(v,2)+' <small>V</small>':'–';
  $('#c3v').innerHTML=t.r!=null?t.r+' <small>dBm</small>':'–';
  stats($('#c1s'),s1,0,'mA');stats($('#c2s'),s2,2,'V');stats($('#c3s'),s3,0,'dBm');
  /* bảng năng lượng */
  const cap=Math.max(100,parseFloat(capEl.value)||2000);
  const E=d.energy||{};
  const idle=E.IDLE?E.IDLE.ma:REPORT.IDLE;
  const maxmw=Math.max(1,...ORDER.map(k=>E[k]?E[k].mw:0));
  $('#tbl tbody').innerHTML=ORDER.map(k=>{
    const e=E[k];
    const ma=e?e.ma:null,mw=e?e.mw:null;
    const save=(ma!=null&&idle>0)?(1-ma/idle)*100:null;
    const run=mw?cap*3.7/mw:null;
    return '<tr'+(st===k?' class="cur"':'')+'><td>'+STATE_VN[k]+'</td><td>'+(ma!=null?fmt(ma,1):'chưa đo')+'</td><td>'+(mw!=null?int(mw)+' <span class="mini" style="width:'+Math.round(60*mw/maxmw)+'px"></span>':'–')+'</td><td>'+(e?fmt(e.max,1):'–')+'</td><td>'+(e?fmt(e.sec,1)+' s':'–')+'</td><td>'+fmt(REPORT[k],1)+'</td><td>'+(save==null||k==='IDLE'?'–':(save>=0?'<span class="good">−'+fmt(save,0)+'%</span>':'<span>+'+fmt(-save,0)+'%</span>'))+'</td><td>'+(run?hours(run):'–')+'</td></tr>';
  }).join('');
  $('#nlat').textContent=d.energy_at?'Bảng được ESP32 báo lúc '+d.energy_at+'. Hàng sáng là trạng thái hiện tại của ESP32.':'ESP32 chưa gửi bảng năng lượng. Để ESP32 rảnh khoảng 30 giây, rút cáp USB để đo cho đúng.';
  /* lần nói gần nhất */
  const R=d.rec||{},S=d.stt||{};
  const RES=['Đạt, đã gửi lên máy tính','Giữ nút quá ngắn','Mic nghe quá nhỏ (đỉnh < '+d.config.min_peak+')','Quá to hoặc gió thổi (đỉnh ≥ '+int(d.config.clip_peak)+')','Chỉ có tiếng ồn (tỉ lệ phổ < '+fmt(d.config.min_ratio,2)+')'];
  const rp=$('#rres');
  if(R.res==null){rp.className='pill idle';rp.textContent='Chưa có';$('#rwhy').textContent=''}
  else{rp.className='pill '+(R.res===0?'ok':'bad');rp.textContent=R.res===0?'Đạt':'Bị loại';$('#rwhy').textContent=RES[R.res]+' · '+ago(d.now-R.at)}
  $('#rpeak').textContent=int(R.peak);$('#rdur').textContent=R.dur!=null?fmt(R.dur/1000,1):'–';
  $('#rratio').textContent=R.ratio!=null?fmt(R.ratio,2):'–';$('#rhz').textContent=int(R.hz);$('#rcen').textContent=int(R.cen);
  const spec=$('#spec'),spl=$('#spl');
  if(!spec.children.length){
    spec.innerHTML=BAND_EDGE.slice(0,16).map(()=>'<div><i style="height:3px"></i></div>').join('');
    spl.innerHTML=BAND_EDGE.slice(0,16).map((e,k)=>'<span>'+(k%3===0?(e*62.5>=1000?fmt(e*62.5/1000,1)+'k':Math.round(e*62.5)):'')+'</span>').join('');
  }
  const B=R.b||[];
  spec.querySelectorAll('i').forEach((e,k)=>{const val=B[k]!=null?B[k]:0;e.style.height=Math.max(3,val*1.2)+'px';e.className=(BAND_EDGE[k]>=2&&BAND_EDGE[k]<55)?'':'out'});
  $('#sp98').textContent=int(S.p98);$('#sgain').textContent=S.gain!=null?fmt(S.gain,1):'–';
  $('#sms').textContent=int(S.ms);$('#stot').textContent=int(S.total_ms);$('#sact').textContent=S.action?'lệnh: '+S.action:'';
  $('#stext').textContent=S.at?(S.text||'(không nghe thấy gì)'):'Chưa có lần nói nào.';
  const C=d.counts||{};
  $('#cnt').textContent='Từ lúc bật máy chủ ('+hhmm(d.server_up)+'): '+(C.voice||0)+' lần nói gửi lên, '+(C.rejected||0)+' lần bị ESP32 loại, '+(C.chat||0)+' câu hỏi đáp, '+(C.play||0)+' lệnh phát nhạc.';
  if(!$('#cfg').children.length)$('#cfg').innerHTML=cfgRows(d.config);
  renderBtn(d);renderAmp(d);
}

/* ---- nút bấm ---- */
const BNAME=['TALK','VOL+','VOL−'];
/* dạng sóng nút: mức 1 = nhấn, mức 0 = thả */
const heldSince=[null,null,null];
function timeline(b){
  const W=640,L=58,R=10,WIN=30,rowH=44,x=age=>L+(W-L-R)*(1-age/WIN);
  let g='';
  for(let k=0;k<=3;k++){const xx=x(k*10);g+='<line x1="'+xx+'" x2="'+xx+'" y1="4" y2="'+(3*rowH+4)+'" stroke="var(--line)"/><text x="'+xx+'" y="'+(3*rowH+18)+'" text-anchor="'+(k===0?'end':'middle')+'" font-size="11" font-weight="700" fill="var(--mut)">'+(k===0?'bây giờ':'−'+(k*10)+' s')+'</text>'}
  const now=Date.now()/1000;
  for(let k=0;k<3;k++){
    const top=6+k*rowH,y1=top+4,y0=top+rowH-12;
    const segs=(b.ev||[]).filter(e=>e[1]===k).map(e=>[e[0]+e[2]/1000,e[0]]);
    const held=(b.mask>>k)&1;
    if(held){if(heldSince[k]==null)heldSince[k]=now;segs.push([now-heldSince[k],0])}else heldSince[k]=null;
    segs.sort((a,c)=>c[0]-a[0]);
    let d='M'+L+' '+y0;
    segs.forEach(s=>{const xs=x(Math.min(WIN,s[0])),xe=x(Math.max(0,s[1]));d+='L'+xs.toFixed(1)+' '+y0+'L'+xs.toFixed(1)+' '+y1+'L'+xe.toFixed(1)+' '+y1+'L'+xe.toFixed(1)+' '+y0});
    d+='L'+(W-R)+' '+y0;
    g+='<text x="6" y="'+(y1+16)+'" font-size="12" font-weight="800" fill="var(--ink)">'+BNAME[k]+'</text><text x="'+(L-6)+'" y="'+(y0+4)+'" text-anchor="end" font-size="10" font-weight="700" fill="var(--mut)">0</text><text x="'+(L-6)+'" y="'+(y1+4)+'" text-anchor="end" font-size="10" font-weight="700" fill="var(--mut)">1</text><line x1="'+L+'" x2="'+(W-R)+'" y1="'+y0+'" y2="'+y0+'" stroke="var(--line)" stroke-dasharray="3 4"/><path d="'+d+'" fill="none" stroke="'+['var(--p1)','#2bb6a3','#e0773c'][k]+'" stroke-width="2.6" stroke-linejoin="round"/>';
  }
  $('#btl').innerHTML=g;
}
function pulseDemo(ev){
  // lần nhấn mới nhất (hoặc ví dụ nếu chưa có): trái = phóng to 60 ms quanh lúc nhấn, phải = cả lần giữ
  const real=!!ev,e=ev||[0,0,320,3];
  const dur=e[2],bn=Math.max(0,Math.min(6,e[3]));
  /* phóng to: 0..60 ms, hai đường tín hiệu thô và sau lọc */
  const W=320,L=52,R=8,T=60,X=t=>L+(W-L-R)*t/T,hi=22,lo=52,hi2=100,lo2=130;
  let raw=[[0,0]],t0=4,tl=t0;
  raw.push([t0,1]);
  for(let k=0;k<bn;k++){const a=t0+1.6+k*5.2;raw.push([a,0]);raw.push([a+1.4,1]);tl=a+1.4}
  const filt=tl+15;
  // vẽ thủ công để mức 1 ở trên
  let dr='M'+X(0)+' '+lo,lv=0;raw.slice(1).forEach(p=>{dr+='L'+X(p[0]).toFixed(1)+' '+(lv?hi:lo)+'L'+X(p[0]).toFixed(1)+' '+(p[1]?hi:lo);lv=p[1]});dr+='L'+X(T)+' '+hi;
  const df='M'+X(0)+' '+lo2+'L'+X(filt).toFixed(1)+' '+lo2+'L'+X(filt).toFixed(1)+' '+hi2+'L'+X(T)+' '+hi2;
  let g='';
  [0,15,30,45,60].forEach(t=>{g+='<line x1="'+X(t)+'" x2="'+X(t)+'" y1="10" y2="136" stroke="var(--line)"/><text x="'+X(t)+'" y="148" text-anchor="'+(t===60?'end':'middle')+'" font-size="10.5" font-weight="700" fill="var(--mut)">'+t+' ms</text>'});
  g+='<rect x="'+X(tl).toFixed(1)+'" y="'+(hi-8)+'" width="'+(X(filt)-X(tl)).toFixed(1)+'" height="'+(lo2-hi+16)+'" fill="var(--p1)" opacity=".10"/><text x="'+((X(tl)+X(filt))/2).toFixed(1)+'" y="68" text-anchor="middle" font-size="10.5" font-weight="800" fill="var(--p1)">đứng yên 15 ms</text>';
  g+='<text x="'+(L-6)+'" y="'+(hi+4)+'" text-anchor="end" font-size="10.5" font-weight="700" fill="var(--mut)">1</text><text x="'+(L-6)+'" y="'+(lo+4)+'" text-anchor="end" font-size="10.5" font-weight="700" fill="var(--mut)">0</text><text x="'+(L-6)+'" y="'+(hi2+4)+'" text-anchor="end" font-size="10.5" font-weight="700" fill="var(--mut)">1</text><text x="'+(L-6)+'" y="'+(lo2+4)+'" text-anchor="end" font-size="10.5" font-weight="700" fill="var(--mut)">0</text>';
  g+='<text x="'+L+'" y="10" font-size="11" font-weight="800" fill="var(--ink)">Tín hiệu thô ở chân GPIO (đã đảo)</text><text x="'+L+'" y="'+(hi2-16)+'" font-size="11" font-weight="800" fill="var(--ink)">Sau lọc chống dội</text>';
  g+='<path d="'+dr+'" fill="none" stroke="#e0773c" stroke-width="2.4" stroke-linejoin="round"/><path d="'+df+'" fill="none" stroke="var(--p1)" stroke-width="2.6" stroke-linejoin="round"/>';
  $('#bzoom').innerHTML=g;
  $('#bz1').textContent=(real?BNAME[e[1]]+' · ':'ví dụ · ')+bn+' lần nảy';
  /* cả lần nhấn: 0..max(dur*1.15, 600) ms */
  const TT=Math.max(dur*1.15,600),XX=t=>L+(W-L-R)*t/TT;
  let h='';
  [0,.25,.5,.75,1].forEach(f=>{const t=TT*f;h+='<line x1="'+XX(t)+'" x2="'+XX(t)+'" y1="14" y2="116" stroke="var(--line)"/><text x="'+XX(t)+'" y="136" text-anchor="'+(f===1?'end':'middle')+'" font-size="10.5" font-weight="700" fill="var(--mut)">'+Math.round(t)+' ms</text>'});
  h+='<line x1="'+XX(450)+'" x2="'+XX(450)+'" y1="14" y2="116" stroke="#e0773c" stroke-dasharray="4 3" stroke-width="1.6"/><text x="'+(XX(450)+4)+'" y="26" font-size="10.5" font-weight="800" fill="#e0773c">450 ms</text>';
  h+='<text x="'+(L-6)+'" y="'+(34+4)+'" text-anchor="end" font-size="10.5" font-weight="700" fill="var(--mut)">1</text><text x="'+(L-6)+'" y="'+(94+4)+'" text-anchor="end" font-size="10.5" font-weight="700" fill="var(--mut)">0</text>';
  h+='<path d="M'+XX(0)+' 94L'+XX(0)+' 34L'+XX(dur).toFixed(1)+' 34L'+XX(dur).toFixed(1)+' 94L'+XX(TT)+' 94" fill="none" stroke="var(--p1)" stroke-width="2.8" stroke-linejoin="round"/>';
  h+='<path d="M'+XX(0)+' 34L'+XX(dur).toFixed(1)+' 34L'+XX(dur).toFixed(1)+' 94L'+XX(0)+' 94Z" fill="var(--p1)" opacity=".12"/>';
  h+='<text x="'+((XX(0)+XX(dur))/2).toFixed(1)+'" y="68" text-anchor="middle" font-size="12" font-weight="900" fill="var(--ink)">giữ '+Math.round(dur)+' ms</text>';
  $('#bfull').innerHTML=h;
  $('#bz2').textContent=dur>=450?'Giữ lâu (≥ 450 ms)':'Nhấn nhanh (< 450 ms)';
  $('#bzn').textContent=real?'Hình trái và phải vẽ lại từ lần nhấn mới nhất ('+BNAME[e[1]]+', giữ '+Math.round(dur)+' ms, '+bn+' lần nảy). Thời điểm từng lần nảy chỉ minh họa; số lần nảy và thời gian giữ là số đo thật.':'Đang vẽ ví dụ (giữ 320 ms, 3 lần nảy) vì chưa có lần nhấn nào. Khi nhấn nút trên mạch, hình sẽ vẽ lại theo số đo thật.';
}

function renderBtn(d){
  const b=d.btn||{mask:0,count:[0,0,0],glitch:0,bounce:0,ev:[]};
  for(let k=0;k<3;k++){$('#b'+k).className='bt'+((b.mask>>k)&1?' on':'');$('#bc'+k).textContent=int(b.count[k])}
  const tot=b.count[0]+b.count[1]+b.count[2];
  $('#bbn').textContent=int(b.bounce);$('#bgl').textContent=int(b.glitch);
  const ev=b.ev||[];
  const av=ev.length?ev.reduce((a,e)=>a+e[2],0)/ev.length:null;
  $('#bav').textContent=av==null?'–':int(av);$('#bavn').textContent=ev.length?'trong '+ev.length+' lần gần nhất':'chưa có lần nhấn nào';
  $('#bbv').textContent=ev.length?fmt(ev.reduce((a,e)=>a+e[3],0)/ev.length,1):'–';
  const mx=Math.max(1000,...ev.map(e=>e[2]));
  $('#btbl tbody').innerHTML=ev.length?ev.slice().reverse().slice(0,8).map(e=>'<tr><td>'+ago(e[0])+'</td><td>'+BNAME[e[1]]+'</td><td>'+int(e[2])+' <span class="mini" style="width:'+Math.max(2,Math.round(70*Math.min(1,e[2]/mx)))+'px"></span></td><td>'+e[3]+'</td><td>'+(e[2]>=450?'<b>Giữ lâu</b>':'Nhấn nhanh')+'</td></tr>').join(''):'<tr><td colspan="5" style="text-align:center;color:var(--mut)">Chưa có lần nhấn nào, thử bấm một nút trên mạch.</td></tr>';
  const bins=[[0,100,'<100'],[100,250,'100-250'],[250,450,'250-450'],[450,1000,'450-1000'],[1000,1e9,'>1000']];
  const cnt=bins.map(r=>ev.filter(e=>e[2]>=r[0]&&e[2]<r[1]).length),cm=Math.max(1,...cnt);
  $('#bhist').innerHTML=cnt.map(c=>'<div>'+(c||'')+'<i style="height:'+Math.round(c/cm*70)+'px"></i></div>').join('');
  $('#bhl').innerHTML=bins.map(r=>'<span>'+r[2]+'</span>').join('');
  timeline(b);pulseDemo(ev.length?ev[ev.length-1]:null);
  $('#bnote').textContent=tot?'Tổng '+tot+' lần nhấn từ lúc bật nguồn. Tín hiệu giữ dưới 15 ms bị coi là nhiễu và không tính.':'';
}
/* ---- âm thanh quanh bộ khuếch đại ---- */
function bars(el,env){
  if(!el.children.length)el.innerHTML=[0,12,24,36,48].map(db=>'<div class="gl" style="bottom:'+(100-db/60*100)+'%"><em>'+(db?'−'+db:'0')+'</em></div>').join('')+Array.from({length:24},()=>'<i style="height:1px"></i>').join('');
  el.querySelectorAll('i').forEach((e,k)=>{const db=env&&env[k]!=null?env[k]:-60;e.style.height=Math.max(1,Math.round((db+60)/60*118))+'px'});
}
function wave(el,st){
  if(!st||!st.env){el.innerHTML='';return}
  const n=st.env.length,w=320/n;let d='';
  st.env.forEach((db,k)=>{const a=Math.max(0,Math.min(1,(db+50)/50))*34;d+='<rect x="'+(k*w+.6).toFixed(1)+'" y="'+(37-a).toFixed(1)+'" width="'+(w-1.2).toFixed(1)+'" height="'+Math.max(1,a*2).toFixed(1)+'" rx="1.2"/>'});
  el.innerHTML='<g fill="var(--p1)">'+d+'</g><line x1="0" x2="320" y1="37" y2="37" stroke="var(--line)"/>';
}
const dbs=v=>(v==null||!isFinite(v))?'–':fmt(v,1);
const toDb=v=>v>0?20*Math.log10(v/32768):null;
function renderAmp(d){
  const a=d.aud||{},m=d.mic||{},t=d.tele||{};
  const live=a.ago!=null&&a.ago<4&&a.pp!=null;
  bars($('#ab0'),live?a.ae:null);bars($('#ab1'),live?a.ao:null);
  $('#ab0').classList.toggle('off',!live);$('#ab1').classList.toggle('off',!live);
  const vol=t.vol,gs=vol!=null?0.8*vol*vol/100:null,gdb=gs>0?20*Math.log10(gs):null;
  $('#sgdb').textContent=vol==null?'–':(gs>0?dbs(gdb):'tắt');
  $('#sgn2').textContent=vol==null?'0,8 × mức² ÷ 100':'mức '+vol+' → ×'+fmt(gs,2);
  if(live){
    const pdb=toDb(a.pp),rdb=toDb(a.pr),qdb=toDb(a.qp),sdb=toDb(a.qr);
    $('#apk').textContent=dbs(pdb)+' dB';$('#arm').textContent=dbs(rdb)+' dB';$('#qpk').textContent=dbs(qdb)+' dB';$('#qrm').textContent=dbs(sdb)+' dB';
    $('#mgdb').textContent=(rdb!=null&&sdb!=null)?dbs(sdb-rdb):'–';$('#tgdb').textContent=gdb!=null?dbs(gdb+9):'–';
    $('#hdr').textContent=qdb!=null?dbs(-qdb):'–';$('#hdn').textContent=a.qp>=32767?'Đã chạm đỉnh: có thể bị méo':'0 dBFS là mức tối đa 16 bit';
    $('#aps').className='pill ok';$('#aps').textContent='Đang phát';$('#apn').textContent='đo '+ago(a.ago);
  }else{
    ['#apk','#arm','#qpk','#qrm'].forEach(k=>$(k).textContent='–');
    $('#mgdb').textContent='–';$('#hdr').textContent='–';
    $('#tgdb').textContent=gdb!=null?dbs(gdb+9):'–';
    $('#hdn').textContent='0 dBFS là mức tối đa 16 bit';
    $('#aps').className='pill idle';$('#aps').textContent='Không phát';$('#apn').textContent='hỏi một câu hoặc mở nhạc để đo';
  }
  ['goc','loc','kd'].forEach((k,idx)=>{
    const st=m[k];wave($('#w'+idx),st);
    $('#w'+idx+'s').textContent=st?'đỉnh '+int(st.peak)+' ('+fmt(st.peak_db,1)+' dB) · RMS '+fmt(st.rms_db,1)+' dB'+(k==='kd'&&m.gain!=null?' · AGC ×'+fmt(m.gain,1):''):'chưa có lần nói nào';
  });
  if(m.at)$('#wnote').textContent='Lần thu '+ago(d.now-m.at)+', dài '+fmt(m.kd?m.kd.secs:0,1)+' giây. Cả ba hình dùng chung thang −50 đến 0 dBFS nên nhìn thấy trực tiếp tiếng được nâng lên bao nhiêu.';
}

let fails=0;
async function tick(){
  try{
    const r=await fetch('/api/stats',{cache:'no-store'});
    if(!r.ok)throw new Error(r.status);
    render(await r.json());fails=0;$('#banner').style.display='none';
  }catch(e){if(++fails>=2)$('#banner').style.display='block'}
  setTimeout(tick,1000);
}
tick();
})();
</script>
</body></html>
"""


class Track:
    """Tải + đổi sang MP3 ở nền, ghi vào file tạm. ESP32 đọc dần từ file nên không bị đứt khi chờ."""

    def __init__(self, vid):
        self.vid = vid
        self.path = os.path.join(CACHE_DIR, vid + ".mp3")
        self.done = False
        threading.Thread(target=self.run, daemon=True).start()

    def size(self):
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def run(self):
        link = "https://www.youtube.com/watch?v=" + self.vid
        p1 = p2 = None
        try:
            p1 = subprocess.Popen(
                YTDLP_CMD + ["-f", "bestaudio[ext=webm]/bestaudio", "--no-playlist", "--no-warnings", "-q", "-o", "-", link],
                stdout=subprocess.PIPE)  # lỗi của yt-dlp hiện thẳng trong cửa sổ này
            p2 = subprocess.Popen(
                [FFMPEG, "-loglevel", "error", "-i", "pipe:0", "-vn", "-f", "mp3", "-b:a", BITRATE,
                 "-ar", "44100", "-ac", "2", "pipe:1"],
                stdin=p1.stdout, stdout=subprocess.PIPE)
            p1.stdout.close()
            with open(self.path, "wb") as f:
                while True:
                    chunk = p2.stdout.read(16384)
                    if not chunk:
                        break
                    f.write(chunk)
                    f.flush()
                    if f.tell() >= MAX_BYTES:
                        break
        except OSError as e:
            sys.stderr.write("Loi khi tai nhac: %s\n" % e)
        finally:
            for p in (p2, p1):
                if p:
                    try:
                        p.kill()
                    except OSError:
                        pass
            self.done = True
            print("Tai xong %s (%d KB)" % (self.vid, self.size() // 1024))

    def wait_ready(self, timeout=45):
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.size() >= READY_BYTES or self.done:
                break
            time.sleep(0.1)
        return self.size() > 0


tracks = {}
tracks_lock = threading.Lock()


def get_track(vid):
    with tracks_lock:
        t = tracks.get(vid)
        if t and (not t.done or t.size() > 0):
            return t
        os.makedirs(CACHE_DIR, exist_ok=True)
        t = Track(vid)
        tracks[vid] = t
        # dọn bớt bài cũ
        while len(tracks) > KEEP_TRACKS:
            old_id = next(iter(tracks))
            old = tracks.pop(old_id)
            try:
                os.remove(old.path)
            except OSError:
                pass
        return t


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # đóng kết nối khi hết luồng, ESP32 xử lý đơn giản hơn

    def setup(self):
        super().setup()
        # Tắt thuật toán Nagle: gửi ngay từng gói nhỏ, không chờ gom. Nếu không, ESP32 nhận chậm và bị hụt dữ liệu giữa chừng.
        try:
            self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.address_string(), fmt % args))

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(url.query)
        q = (params.get("q") or [""])[0].strip()

        if url.path in ("/", "/index.html"):
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if url.path == "/thongso":  # trang Thông số: số đo trực tiếp từ ESP32 + thông số trong báo cáo
            body = build_stats_page().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if url.path == "/api/stats":
            body = json.dumps(stats_snapshot(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if url.path == "/rec":  # ESP32 báo kết quả một lần ghi âm (kể cả lần bị loại, không gửi lên)
            note_record(params)
            return self.send_json(200, {"ok": True})

        if url.path == "/say":  # gõ chữ thay cho giọng nói
            print("Go chu: %r" % q)
            reply = run_command(q, typed=True)
            if reply["action"] in ("play", "stop", "louder", "quieter", "chat"):
                publish(reply)
            return self.send_json(200, reply)

        if url.path == "/poll":  # ESP32 hỏi: có lệnh mới không? (kèm số đo pin, Wi-Fi... cho trang Thông số)
            note_telemetry(params)
            try:
                since = int((params.get("since") or ["-1"])[0])
            except ValueError:
                since = -1
            with CMD_LOCK:
                out = {"seq": CMD_SEQ}
                if since >= 0 and CMD_LAST is not None and CMD_SEQ > since:
                    out["cmd"] = CMD_LAST
            return self.send_json(200, out)

        if url.path == "/search":
            if not q:
                return self.send_json(400, {"error": "thieu tu khoa q"})
            info = search(q)
            if not info:
                return self.send_json(404, {"error": "khong tim thay"})
            info["play"] = "/play/%s.mp3" % info["id"]
            print("Tim thay: %s (%s). Dang tai nhac..." % (info["title"], info["id"]))
            if not get_track(info["id"]).wait_ready():
                return self.send_json(502, {"error": "khong lay duoc am thanh. Thu: pip install -U yt-dlp"})
            return self.send_json(200, info)

        if url.path == "/play":
            if not q:
                return self.send_json(400, {"error": "thieu tu khoa q"})
            info = search(q)
            if not info:
                return self.send_json(404, {"error": "khong tim thay"})
            print("Phat: %s (%s)" % (info["title"], info["id"]))
            return self.stream(info["id"], info["title"])

        m = re.fullmatch(r"/tts/([0-9a-f]{12})\.mp3", url.path)
        if m:  # giọng đọc câu trả lời
            with TTS_LOCK:
                data = TTS_CACHE.get(m.group(1))
            if not data:
                return self.send_json(404, {"error": "khong co giong noi nay"})
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return

        m = re.fullmatch(r"/play/([A-Za-z0-9_-]{11})\.mp3", url.path)
        if m:
            try:
                pos = int((params.get("pos") or ["0"])[0])  # ESP32 xin phát tiếp từ byte này (khi bị đứt giữa chừng)
            except ValueError:
                pos = 0
            return self.stream(m.group(1), "", max(pos, 0))

        if url.path == "/energy":  # ESP32 gửi bảng dòng điện theo trạng thái (đo bằng INA219, 100 mẫu/giây)
            rows = []
            for rec in (params.get("d") or [""])[0].split("_"):
                f = rec.split(",")
                if len(f) != 5:
                    continue
                try:
                    n, ma, ma_max, vv = int(f[1]), float(f[2]), float(f[3]), float(f[4])
                except ValueError:
                    continue
                rows.append((f[0], n, n / 100.0, ma, ma_max, vv, ma * vv))
            if rows:
                path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nang_luong.csv")
                new_file = not os.path.exists(path)
                stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                note_energy([(r[0], r[1], r[2], r[3], r[4], r[5], r[6]) for r in rows], stamp)
                with open(path, "a", encoding="utf-8") as fh:
                    if new_file:
                        fh.write("thoi_gian,trang_thai,so_mau,giay,dong_tb_mA,dong_max_mA,dien_ap_pin_V,cong_suat_tb_mW\n")
                    for r in rows:
                        fh.write("%s,%s,%d,%.1f,%.1f,%.1f,%.2f,%.0f\n" % ((stamp,) + r))
                print("--- Nang luong (cong don tu luc bat nguon ESP32) ---")
                print("  %-6s %8s %8s %10s %10s %8s %9s" % ("Tr.thai", "so mau", "giay", "I tb (mA)", "I max(mA)", "V pin", "P tb (mW)"))
                for r in rows:
                    print("  %-6s %8d %8.1f %10.1f %10.1f %8.2f %9.0f" % r)
            return self.send_json(200, {"ok": True})

        self.send_json(404, {"error": "khong co duong dan nay"})

    def do_POST(self):
        post_path = urllib.parse.urlparse(self.path).path
        if post_path not in ("/voice", "/transcribe"):
            return self.send_json(404, {"error": "khong co duong dan nay"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 44 or length > 4 * 1024 * 1024:
            return self.send_json(400, {"action": "error", "message": "Am thanh khong hop le"})
        wav = self.rfile.read(length)
        if self.headers.get("X-Audio") == "ulaw16k":  # ESP32 gửi âm thanh nén 8 bit cho nhẹ (một nửa dung lượng)
            global LAST_STAMP
            LAST_STAMP = time.strftime("%Y%m%d_%H%M%S")
            spec = (self.headers.get("X-Spec") or "").split(",")  # kết quả FFT 256 điểm do ESP32 tự tính: tỉ lệ tiếng nói, tần số đỉnh, trọng tâm
            if len(spec) == 3:
                print("ESP32 tinh pho (FFT 256 diem): ti le tieng noi=%s, dinh=%s Hz, trong tam=%s Hz" % tuple(spec))
            raw_wav = ulaw_to_wav(wav, hp=False)
            save_debug("1_goc", raw_wav)  # sau giải mã u-law, chưa lọc
            note_stage("goc", raw_wav)
            wav = ulaw_to_wav(wav)
            save_debug("2_loc", wav)  # sau lọc thông cao ~76 Hz
            note_stage("loc", wav)
            print("Nhan %d KB am thanh (u-law), %.1f giay" % (length // 1024, length / 16000.0))
        if not GROQ_KEY:
            return self.send_json(200, {"action": "error", "message": "May tinh chua co khoa Groq (groq_key.txt)"})
        t_stt = time.time()
        try:
            text = transcribe(wav)
        except urllib.error.HTTPError as e:
            msg = "Groq loi %d" % e.code
            if e.code in (401, 403):
                msg = "Khoa Groq sai hoac bi chan (%d)" % e.code
            elif e.code == 429:
                msg = "Het luot dung Groq hom nay (429)"
            sys.stderr.write("%s: %s\n" % (msg, e.read()[:300]))
            return self.send_json(200, {"action": "error", "message": msg})
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("Loi nhan dang giong noi: %s\n" % e)
            return self.send_json(200, {"action": "error", "message": "Khong noi duoc voi Groq"})
        print("Nghe duoc: %r" % text)
        t_done = time.time()
        with TELE_LOCK:
            STT.clear()
            STT.update({"at": t_done, "text": text, "ms": int((t_done - t_stt) * 1000), "peak": LAST_AGC.get("peak"),
                        "p98": LAST_AGC.get("p98"), "gain": LAST_AGC.get("gain")})
        if post_path == "/transcribe":  # chỉ nhận dạng giọng nói thành chữ, không làm gì thêm (dùng để thử mic)
            return self.send_json(200, {"text": text, "ascii": to_ascii(text)})
        reply = run_command(text)
        with TELE_LOCK:
            STT["action"] = reply.get("action")
            STT["total_ms"] = int((time.time() - t_stt) * 1000)
        self.send_json(200, reply)

    def stream(self, vid, title, pos=0):
        track = get_track(vid)
        if not track.wait_ready():
            return self.send_json(502, {"error": "khong lay duoc am thanh. Thu: pip install -U yt-dlp"})
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            sent = 0
            t0 = time.time()
            with open(track.path, "rb") as f:
                f.seek(pos)
                while True:
                    chunk = f.read(4096)
                    if chunk:
                        self.wfile.write(chunk)
                        sent += len(chunk)
                        if sent > BURST_BYTES:  # không đổ dồn cả bài một lúc làm ESP32 nghẹn
                            ahead = (sent - BURST_BYTES) - (time.time() - t0) * PACE_RATE
                            if ahead > 0:
                                time.sleep(min(ahead / PACE_RATE, 1.0))
                    elif track.done:
                        break
                    else:
                        time.sleep(0.05)  # đợi phần mới được tải thêm
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            print("Thiet bi da ngat ket noi.")


def discovery_server(port):
    """ESP32 hỏi "NHAC?" bằng UDP quảng bá, máy tính trả lời cổng web. Nhờ vậy ESP32 tự tìm ra máy tính dù địa chỉ IP bị đổi."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", DISCOVERY_PORT))
    except OSError as e:
        sys.stderr.write("Khong mo duoc cong tim may (%s). ESP32 se dung dia chi PC_HOST co dinh.\n" % e)
        return
    while True:
        try:
            data, addr = sock.recvfrom(64)
            if data.startswith(b"NHAC?"):
                sock.sendto(b"NHAC:%d" % port, addr)
        except OSError:
            time.sleep(0.5)


DISCOVERY_PORT = 8001


def main():
    if not FFMPEG:
        sys.exit("Khong tim thay ffmpeg. Cai ffmpeg roi mo lai cua so dong lenh.")
    try:
        subprocess.run(YTDLP_CMD + ["--version"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        sys.exit("Khong chay duoc yt-dlp. Cai bang:  pip install yt-dlp")
    ip = lan_ip()
    print("May chu nhac dang chay. (ban 1/12: mic u-law, tu tim may tinh, hoi dap, giong doc)")
    print("  Thu tren may tinh:  http://localhost:%d/play?q=ten bai hat" % PORT)
    print("  Dia chi cho ESP32:  http://%s:%d" % (ip, PORT))
    print("  Trang go lenh:      http://localhost:%d/   (hoac http://%s:%d/ tren dien thoai)" % (PORT, ip, PORT))
    print("  Khoa Groq:          %s" % ("da doc duoc (groq_key.txt)" if GROQ_KEY else "CHUA CO - tao file groq_key.txt canh nhac_server.py"))
    print("Nhan Ctrl+C de tat.")
    load_energy_csv()
    print("  Trang thong so:     http://localhost:%d/thongso" % PORT)
    threading.Thread(target=discovery_server, args=(PORT,), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
