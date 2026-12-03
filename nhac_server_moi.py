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
import json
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


def ulaw_to_wav(data, rate=16000):
    """Âm thanh nén 8 bit (u-law) từ ESP32 -> WAV 16 bit, kèm lọc bỏ tiếng ù tần số thấp (dưới ~80 Hz)."""
    out = array.array("h")
    a, px, py = 0.97, 0.0, 0.0
    for b in data:
        x = float(ULAW[b])
        py = a * (py + x - px)
        px = x
        out.append(int(max(-32768, min(32767, py))))
    if sys.byteorder == "big":
        out.byteswap()
    pcm = out.tobytes()
    hdr = (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
           + b"data" + struct.pack("<I", len(pcm)))
    return hdr + pcm


def clean_text(text):
    t = (text or "").strip()
    f = fold(t)
    if len(f.replace(" ", "")) < 2:
        return ""
    if any(h in f for h in HALLUCINATIONS):
        print("Bo qua cau Whisper tu bia ra: %r" % t)
        return ""
    return t


def transcribe(wav):
    """Giọng nói (WAV) -> chữ, dùng Whisper trên Groq. Tự khuếch đại tiếng nhỏ và bỏ những câu Whisper bịa ra khi chỉ có tiếng ồn."""
    wav, peak, p98, gain = boost_wav(wav)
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


def shift_pitch(data, factor, gain=1.0):
    """Nâng cao giọng (giữ nguyên tốc độ nói) và tăng độ to bằng ffmpeg. Lỗi thì trả lại giọng gốc."""
    if not FFMPEG or (abs(factor - 1.0) < 0.01 and abs(gain - 1.0) < 0.01):
        return data
    filters = []
    if abs(factor - 1.0) >= 0.01:
        filters.append("asetrate=24000*%.3f,aresample=24000,atempo=%.4f" % (factor, 1.0 / factor))
    if abs(gain - 1.0) >= 0.01:
        filters.append("volume=%.2f,alimiter=limit=0.95" % gain)  # alimiter: chống méo khi to lên
    try:
        r = subprocess.run([FFMPEG, "-loglevel", "error", "-i", "pipe:0", "-af", ",".join(filters), "-f", "mp3", "-b:a", "64k", "pipe:1"],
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

        if url.path == "/say":  # gõ chữ thay cho giọng nói
            print("Go chu: %r" % q)
            reply = run_command(q, typed=True)
            if reply["action"] in ("play", "stop", "louder", "quieter", "chat"):
                publish(reply)
            return self.send_json(200, reply)

        if url.path == "/poll":  # ESP32 hỏi: có lệnh mới không?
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
            wav = ulaw_to_wav(wav)
            print("Nhan %d KB am thanh (u-law), %.1f giay" % (length // 1024, length / 16000.0))
        if not GROQ_KEY:
            return self.send_json(200, {"action": "error", "message": "May tinh chua co khoa Groq (groq_key.txt)"})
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
        if post_path == "/transcribe":  # chỉ nhận dạng giọng nói thành chữ, không làm gì thêm (dùng để thử mic)
            return self.send_json(200, {"text": text, "ascii": to_ascii(text)})
        self.send_json(200, run_command(text))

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
    threading.Thread(target=discovery_server, args=(PORT,), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
