// Nhạc AI (bản gõ chữ trên máy tính) với giao diện:
//   - Lúc rảnh: màn hình hiện khuôn mặt hoạt hình có nhiều biểu cảm (chớp mắt, vui, buồn, buồn ngủ...)
//   - Khi phát nhạc: màn hình kiểu máy nghe nhạc (ảnh bìa, tên bài, kênh, thanh thời gian, nút điều khiển)
// Mở trang http://IP_MAY_TINH:8000/ , gõ tên bài hát, máy tính tìm bài trên YouTube, ESP32 phát ra loa.
// Nút TALK = tạm dừng / phát tiếp, VOL+ / VOL- = âm lượng.
// Cần: ESP8266Audio 1.9.7, TFT_eSPI (đã cấu hình), ArduinoJson, và máy tính đang chạy nhac_server.py (bản mới).
#include <Arduino.h>
#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <TFT_eSPI.h>
#include <Wire.h>
#include <WiFi.h>
#include <WiFiUdp.h>
#include "driver/i2s.h"
#include "driver/gpio.h"
#include "esp_sleep.h"
#include "esp_system.h"
#include "AudioFileSourceBuffer.h"
#include "AudioFileSourceICYStream.h"
#include "AudioGeneratorMP3.h"
#include "AudioOutputI2S.h"

// ====== SỬA CÁC DÒNG NÀY ======
const char* WIFI_SSID = "...";   // WiFi 2.4 GHz
const char* WIFI_PASS = "truong123";
const char* PC_HOST = "192.168.43.229";           // địa chỉ IP máy tính in ra khi chạy nhac_server.py
const int PC_PORT = 8000;
// ==============================

// Chân loa MAX98357A và nút (giống các bước trước)
const int PIN_BCLK = 26, PIN_LRC = 27, PIN_DIN = 4;
const int PIN_MIC_SCK = 32, PIN_MIC_WS = 25, PIN_MIC_SD = 33;  // mic INMP441 (L/R nối 3,3 V = kênh phải)
const int PIN_TALK = 13, PIN_VOL_UP = 16, PIN_VOL_DOWN = 17;

// Đo pin bằng INA219 (I2C: SDA = GPIO19, SCL = GPIO14; chân VCC nối 3V3).
// Không dùng GPIO21/22 vì màn hình đã dùng làm DC và RST.
const int PIN_SDA = 19, PIN_SCL = 14;
const uint8_t INA_ADDR = 0x40;
const float SHUNT_OHM = 0.1f;   // điện trở R100 trên mạch INA219
const float BAT_RINT = 0.12f;   // điện trở trong ước tính của pin + mạch bảo vệ + dây: dùng để bù phần điện áp bị tụt khi loa kêu
const int PIN_CHG = -1;         // tùy chọn: chân (34..39) nối qua cầu chia áp với 5 V USB của TP4056 để hiện biểu tượng đang sạc; -1 = không dùng

// Tiết kiệm điện: sau ECO_AFTER_MS không ai dùng thì hạ CPU xuống 80 MHz và bật ngủ Wi-Fi (modem-sleep);
// sau SLEEP_AFTER_MS thì tắt Wi-Fi và mic rồi light-sleep (đánh thức bằng bất kỳ nút nào, mất vài giây để nối lại Wi-Fi).
const uint32_t ECO_AFTER_MS = 15000;
const uint32_t SLEEP_AFTER_MS = 120000;

// Ghi âm giọng nói (giữ nút TALK để nói)
const int MIC_RATE = 16000;
const int MIC_SHIFT = 16;            // 16 = mức chuẩn, không bị cắt méo. Mic nhỏ tiếng thì giảm (15). Server tự khuếch đại thêm
const int MIC_SETTLE_MS = 250;       // bỏ đoạn đầu khi mới ghi
const int MIN_RECORD_MS = 600;
const int MIC_MIN_PEAK = 800;         // dưới mức này coi là im lặng (đo thật: im lặng đỉnh 286 và 473; giọng nói đỉnh 2130 đến 4919)
const int BLOCK_BYTES = 8192;        // mỗi khối 8 KB, mỗi mẫu 1 byte (nén u-law)
const int MAX_BLOCKS = 24;           // tối đa ~12 giây
const uint32_t HOLD_MS = 450;        // đang nghe nhạc: giữ nút TALK quá thời gian này mới là "nói", bấm nhanh là tạm dừng/phát tiếp

// Địa chỉ máy tính: bắt đầu bằng PC_HOST, nếu không nối được thì ESP32 tự tìm trong mạng (xem findServer)
String pcHost = PC_HOST;
int pcPort = PC_PORT;

// Bộ nhớ ghi âm: nhiều khối nhỏ (RAM ESP32 khó cấp một khối to). Phải khai báo trước mọi hàm.
struct Rec {
  uint8_t* blk[MAX_BLOCKS];
  int n = 0;
  size_t bytes = 0;
  bool add(uint8_t v) {
    size_t bi = bytes / BLOCK_BYTES;
    if (bi >= (size_t)MAX_BLOCKS) return false;
    if (bi >= (size_t)n) {
      if (ESP.getFreeHeap() < 40000) return false;  // chừa RAM cho WiFi
      blk[n] = (uint8_t*)malloc(BLOCK_BYTES);
      if (!blk[n]) return false;
      n++;
    }
    blk[bi][bytes % BLOCK_BYTES] = v;
    bytes++;
    return true;
  }
  void release() {
    for (int i = 0; i < n; i++) free(blk[i]);
    n = 0;
    bytes = 0;
  }
};

// ==== TYPES BEGIN ====
// Kiểu dữ liệu phải khai báo trước mọi hàm (Arduino tự thêm khai báo hàm lên đầu file)
enum Face { F_HAPPY, F_LOVE, F_CRY, F_SWEAT, F_QUESTION, F_SPARKLE, F_SLEEPY, F_BUBBLE, F_LISTEN };
enum Mode { MODE_FACE, MODE_PLAYER };

#define RGB565(r, g, b) ((uint16_t)((((r) & 0xF8) << 8) | (((g) & 0xFC) << 3) | ((b) >> 3)))
const uint16_t COL_BLACK = 0x0000;
const uint16_t COL_WHITE = 0xFFFF;
// --- màn hình biểu cảm (nền xanh) ---
const uint16_t COL_BLUE = RGB565(62, 152, 236);
const uint16_t COL_DARK = RGB565(22, 26, 48);        // mắt, viền
const uint16_t COL_RED = RGB565(236, 70, 92);
const uint16_t COL_PINK_L = RGB565(255, 170, 190);
const uint16_t COL_CHEEK = RGB565(255, 150, 175);
const uint16_t COL_TEAR = RGB565(215, 240, 255);
const uint16_t COL_YELLOW = RGB565(255, 214, 80);
// --- màn hình nghe nhạc ---
const uint16_t COL_BG = RGB565(16, 20, 28);
const uint16_t COL_GREY = RGB565(160, 168, 180);
const uint16_t COL_DIM = RGB565(100, 108, 120);
const uint16_t COL_BAR_BG = RGB565(64, 70, 82);
const uint16_t COL_CYAN = RGB565(70, 200, 255);
const uint16_t COL_VINYL = RGB565(14, 14, 18);
const uint16_t COL_GREEN = RGB565(80, 220, 130);
// ==== TYPES END ====

// Công tắc để tìm nguyên nhân reset: đặt 0 để tắt phần mới thêm (1 = bật). Bình thường để cả hai là 1.
#define BAT_DO_AMPLI 1   // đo âm thanh trước/sau gain (MeterI2S)
#define BAT_TASK_NUT 1   // tác vụ đọc nút 1 kHz (buttonTask)

TFT_eSPI tft;
AudioFileSourceICYStream* file = nullptr;
AudioFileSourceBuffer* buff = nullptr;
AudioGeneratorMP3* mp3 = nullptr;
AudioOutputI2S* out = nullptr;

// ---- trạng thái dùng chung ----
String songTitle = "";     // tên bài đang/đã phát
String songArtist = "";    // tên kênh YouTube
String prevSong = "";      // bài phát trước đó
int volLevel = 5;          // 0..10
int durationSec = 0;
uint32_t startedAt = 0, lastTick = 0, lastErrLog = 0, lastPoll = 0, lastSpin = 0, lastWifiCheck = 0;
String curPath = "";       // đường dẫn bài đang phát trên máy tính
uint32_t basePos = 0;      // đã phát được bao nhiêu byte trước lần nối lại gần nhất
int resumeTries = 0;       // số lần nối lại bài hiện tại
bool playing = false;
bool songOk = false;       // songTitle là bài thật (để đưa vào "bài trước")
bool paused = false;
uint32_t pausedPos = 0, pausedElapsed = 0;
long lastSeq = -1;         // số thứ tự lệnh cuối đã nhận từ máy tính
bool appReady = false;

float volGain() { return 0.8f * volLevel * volLevel / 100.0f; }

// ---------- Bộ đo âm thanh đặt ngay trước MAX98357A ----------
// Đo mẫu PCM do bộ giải mã MP3 tạo ra (trước gain phần mềm) và mẫu sau khi nhân gain (đúng thứ được đẩy vào MAX98357A qua I2S).
// Kết quả gửi lên trang Thông số của máy tính cùng lần hỏi /poll.
const int AMP_BUCKETS = 24, AMP_BUCKET_MS = 40;  // đường bao 24 ô x 40 ms = khoảng 1 giây gần nhất
struct AmpMeter {
  uint32_t n = 0, lastMs = 0;
  uint64_t sqPre = 0, sqPost = 0;
  int pkPre = 0, pkPost = 0;
  uint32_t stamp[AMP_BUCKETS] = {0};
  int bPre[AMP_BUCKETS] = {0}, bPost[AMP_BUCKETS] = {0};
};
AmpMeter amp;

class MeterI2S : public AudioOutputI2S {
 public:
  MeterI2S(int port) : AudioOutputI2S(port) {}
  bool ConsumeSample(int16_t sample[2]) override {
    int pre = abs((int)sample[0]);
    int post = (int)(pre * volGain());  // gain phần mềm: cùng công thức với out->SetGain
    if (post > 32767) post = 32767;
    uint32_t nowMs = millis(), b = nowMs / AMP_BUCKET_MS;
    int k = b % AMP_BUCKETS;
    if (amp.stamp[k] != b) { amp.stamp[k] = b; amp.bPre[k] = 0; amp.bPost[k] = 0; }
    if (pre > amp.bPre[k]) amp.bPre[k] = pre;
    if (post > amp.bPost[k]) amp.bPost[k] = post;
    if (pre > amp.pkPre) amp.pkPre = pre;
    if (post > amp.pkPost) amp.pkPost = post;
    amp.sqPre += (uint64_t)pre * pre;
    amp.sqPost += (uint64_t)post * post;
    amp.n++;
    amp.lastMs = nowMs;
    return AudioOutputI2S::ConsumeSample(sample);
  }
};

// ---------- Xử lý tín hiệu nút bấm (tác vụ riêng, đọc 1 000 lần/giây) ----------
// Nút kéo lên bằng điện trở trong, nhấn = mức thấp. Mỗi nút đi qua: đọc thô -> lọc chống dội (phải ổn định 15 ms mới chấp nhận)
// -> đo thời gian giữ -> ghi sự kiện. Đếm cả số lần "nảy" (cạnh thừa trong lúc chưa ổn định) và xung nhiễu ngắn bị bỏ.
// Việc phân loại bấm nhanh / giữ lâu (HOLD_MS) và khóa 250 ms chống bấm trùng làm ở handleButtons().
struct BtnEvt { uint8_t id; uint16_t dur; uint8_t bounce; uint32_t endMs; };
const int BTN_Q = 16;
BtnEvt btnQ[BTN_Q];
volatile uint8_t btnQw = 0, btnQr = 0;
volatile uint8_t btnMask = 0;                           // bit 0 = TALK, 1 = VOL+, 2 = VOL-: đang giữ (sau lọc chống dội)
volatile uint32_t btnCount[3] = {0, 0, 0}, btnGlitch = 0, btnBounce = 0;
const uint8_t BTN_DEBOUNCE_MS = 15;

// ---- Đo năng lượng theo trạng thái (xem phần "Đo năng lượng" gần batteryInit) ----
enum PwrState { PW_IDLE, PW_REC, PW_TX, PW_WAIT, PW_SPEAK, PW_PLAY, PW_ECO, PW_SLEEP, PW_COUNT };
struct PwrAcc {
  uint32_t n;      // số mẫu
  int64_t sumRs;   // tổng giá trị thanh ghi shunt (1 bit = 10 uV = 0,1 mA với shunt 0,1 ohm)
  int64_t sumBus;  // tổng giá trị thanh ghi bus đã dịch 3 bit (1 bit = 4 mV)
  int16_t maxRs;
};
PwrAcc pwrAcc[PW_COUNT];
volatile uint8_t pwrForce = 255;  // 255 = tự suy ra từ cờ phát nhạc; còn lại = trạng thái do code đặt (ghi âm, gửi, chờ)
portMUX_TYPE pwrMux = portMUX_INITIALIZER_UNLOCKED;
bool ecoOn = false;               // đang ở chế độ tiết kiệm (CPU 80 MHz, Wi-Fi modem-sleep)
volatile bool pwrSleeping = false; // đang light-sleep: task đo năng lượng tạm nghỉ, vòng ngủ tự lấy mẫu
uint32_t lastActive = 0;          // lần cuối có người dùng / đang bận (để tính giờ vào chế độ tiết kiệm)
SemaphoreHandle_t i2cMx = NULL;   // khoá bus I2C: vừa đo pin (loop) vừa lấy mẫu năng lượng (task riêng)

// ==== UI BEGIN ====
// Bộ đệm vẽ nhỏ (sprite) cho các phần chuyển động của khuôn mặt: vẽ xong mới đẩy lên màn hình nên không bị nháy
TFT_eSprite spEyeL = TFT_eSprite(&tft);
TFT_eSprite spEyeR = TFT_eSprite(&tft);
TFT_eSprite spMouth = TFT_eSprite(&tft);
TFT_eSprite spExtra = TFT_eSprite(&tft);
bool okEyeL = false, okEyeR = false, okMouth = false, okExtra = false;

// Trả lời hỏi đáp: hiện từng trang chữ dưới khuôn mặt, miệng nhép khi đang "nói"
bool answering = false;
bool liteSprites = false;   // true: chỉ tạo sprite mắt (tiết kiệm RAM khi đang ghi âm / gửi âm thanh)
int micBars = -1;           // số vạch sóng âm đang hiện hai bên mặt khi nghe (0..3)
Face faceBeforeVoice = F_HAPPY;
String capBeforeVoice = "";
bool speaking = false;     // đang phát giọng đọc câu trả lời (không phải bài hát)
String ansPages[6];
int ansN = 0, ansIdx = 0;
uint32_t ansNext = 0;

Mode mode = MODE_FACE;
Face face = F_HAPPY;
String caption = "";       // dòng chữ nhỏ dưới khuôn mặt
String tempCaption = "";   // thông báo tạm (ví dụ âm lượng)
uint32_t tempUntil = 0;
uint32_t nextBlinkAt = 0, nextFaceAt = 0, lastAnim = 0;
int wifiBarsNow = 0;       // 0..4, cập nhật từ vòng lặp chính
bool inaOk = false;        // tìm thấy INA219
int batPct = -1;           // phần trăm pin hiện trên màn hình (-1 = chưa có số liệu)
bool batCharging = false;  // đang sạc (chỉ biết nếu dùng PIN_CHG)
float telV = 0, telmA = 0;  // điện áp pin (đã bù) và dòng mới nhất, gửi lên trang Thông số của máy tính
String wifiLabel = "";     // tên WiFi đang nối
float discAngle = 0, discPrevAngle = 0;
bool discDrawn = false;
uint16_t discBase = 0, discLight = 0;

// Mọi hàm vẽ khuôn mặt đi qua G (màn hình hoặc một sprite) và bù toạ độ (OX, OY) của sprite
TFT_eSPI* G = &tft;
int OX = 0, OY = 0;
void fRect(int x, int y, int w, int h, uint16_t c) { G->fillRect(x - OX, y - OY, w, h, c); }
void fCircle(int x, int y, int r, uint16_t c) { G->fillCircle(x - OX, y - OY, r, c); }
void fEllipse(int x, int y, int rx, int ry, uint16_t c) { G->fillEllipse(x - OX, y - OY, rx, ry, c); }
void fTri(int x0, int y0, int x1, int y1, int x2, int y2, uint16_t c) {
  G->fillTriangle(x0 - OX, y0 - OY, x1 - OX, y1 - OY, x2 - OX, y2 - OY, c);
}
void fText(const char* t, int x, int y, int font, uint16_t fg, int size) {
  G->setTextSize(size);
  G->setTextColor(fg, COL_BLUE);
  G->drawString(t, x - OX, y - OY, font);
  G->setTextSize(1);
}

String fitLine(String s, int font, int maxW) {
  if (tft.textWidth(s, font) <= maxW) return s;
  while (s.length() > 1 && tft.textWidth(s + "..", font) > maxW) s.remove(s.length() - 1);
  return s + "..";
}

String ellipsize(String s, int font, int maxW) {
  while (s.length() > 1 && tft.textWidth(s + "..", font) > maxW) s.remove(s.length() - 1);
  return s + "..";
}

String mmss(int sec) {
  char b[24];
  snprintf(b, sizeof(b), "%d:%02d", sec / 60, sec % 60);
  return String(b);
}

// Ngắt chữ thành các dòng vừa chiều rộng maxW. Trả về số dòng; truncated = true nếu còn dư chữ không vừa.
int wrapLines(const String& text, int font, int maxW, String* lines, int maxLines, bool& truncated) {
  int n = 0;
  truncated = false;
  String line, word;
  for (int i = 0; i <= (int)text.length(); i++) {
    char c = (i < (int)text.length()) ? text[i] : ' ';
    if (c != ' ') {
      word += c;
      continue;
    }
    if (!word.length()) continue;
    while (tft.textWidth(word, font) > maxW && word.length() > 1) {  // từ quá dài: cắt nhỏ
      if (line.length()) {
        if (n >= maxLines) { truncated = true; return n; }
        lines[n++] = line;
        line = "";
      }
      int k = word.length();
      while (k > 1 && tft.textWidth(word.substring(0, k), font) > maxW) k--;
      if (n >= maxLines) { truncated = true; return n; }
      lines[n++] = word.substring(0, k);
      word = word.substring(k);
    }
    String cand = line.length() ? line + " " + word : word;
    if (tft.textWidth(cand, font) <= maxW) {
      line = cand;
    } else {
      if (n >= maxLines) { truncated = true; return n; }
      lines[n++] = line;
      line = word;
    }
    word = "";
  }
  if (line.length()) {
    if (n < maxLines) lines[n++] = line;
    else truncated = true;
  }
  return n;
}

// ---------- Vẽ hình cơ bản ----------
void thickLine(int x0, int y0, int x1, int y1, int th, uint16_t col) {
  int dx = x1 - x0, dy = y1 - y0;
  int n = max(abs(dx), abs(dy));
  if (n == 0) n = 1;
  for (int i = 0; i <= n; i++) fCircle(x0 + dx * i / n, y0 + dy * i / n, th / 2, col);
}

// Cung tròn dày. Góc tính theo độ, trục y hướng xuống: 270 độ là phía trên. Cung 205..335 có dạng chữ n.
void thickArc(int cx, int cy, int r, int a0, int a1, int th, uint16_t col) {
  for (int a = a0; a <= a1; a += 4) {
    float rad = a * 0.0174533f;
    fCircle(cx + (int)lroundf(cosf(rad) * r), cy + (int)lroundf(sinf(rad) * r), th / 2, col);
  }
}

void drawHeart(int cx, int cy, int s, uint16_t col) {
  int r = s / 4;
  fCircle(cx - r, cy - r / 2, r + 1, col);
  fCircle(cx + r, cy - r / 2, r + 1, col);
  fTri(cx - s / 2 + 1, cy - r / 4, cx + s / 2 - 1, cy - r / 4, cx, cy + s / 2, col);
}

void drawSparkle(int cx, int cy, int r, uint16_t col) {  // sao 4 cánh
  if (r < 2) return;
  int w = max(2, r / 4);
  fTri(cx, cy - r, cx - w, cy, cx + w, cy, col);
  fTri(cx, cy + r, cx - w, cy, cx + w, cy, col);
  fTri(cx - r, cy, cx, cy - w, cx, cy + w, col);
  fTri(cx + r, cy, cx, cy - w, cx, cy + w, col);
}

void drawDrop(int cx, int cy, int r, uint16_t col) {  // giọt mồ hôi / nước mắt
  fCircle(cx, cy, r, col);
  fTri(cx - r + 1, cy - r / 3, cx + r - 1, cy - r / 3, cx, cy - r * 2 - 2, col);
}

// ---------- Khuôn mặt biểu cảm (nền xanh) ----------
const int EYE_L_X = 72, EYE_R_X = 168, EYE_Y = 118;
const int EYE_BOX_Y = 84, EYE_BOX_W = 64;     // sprite mắt: rộng 64, bắt đầu từ y=84
const int MOUTH_BOX_X = 80, MOUTH_BOX_Y = 158, MOUTH_BOX_W = 80, MOUTH_BOX_H = 60;
const int EXTRA_BOX_Y = 14, EXTRA_BOX_H = 78;  // sprite hình trang trí phía trên: toàn chiều rộng

bool hasExtras(Face f) { return f != F_HAPPY && f != F_CRY && f != F_LISTEN; }

void drawCheeks() {
  fEllipse(38, 164, 17, 10, COL_CHEEK);
  fEllipse(202, 164, 17, 10, COL_CHEEK);
}

// Một con mắt tại thời điểm t (giây). Mắt đảo nhẹ qua lại, mắt cười nhún nhẹ, nước mắt rơi.
void drawEyePart(int cx, bool isLeft, Face f, float t, bool blink) {
  float ph = isLeft ? 0.0f : 0.35f;
  bool arcy = (f == F_HAPPY || f == F_LOVE || f == F_CRY);
  int dx = (int)lroundf((arcy ? 3.0f : 8.0f) * sinf(0.9f * t + ph));
  int dy = arcy ? (int)lroundf(3.0f * sinf(2.3f * t)) : (int)lroundf(3.0f * sinf(0.7f * t + 1.0f));
  if (f == F_SLEEPY) {
    dx = 0;
    dy = (int)lroundf(2.0f * sinf(0.9f * t));
  }
  if (f == F_LISTEN) {  // đang nghe: mắt tròn to, nhìn thẳng, hơi ngước lên
    dx = 0;
    dy = -4 + (int)lroundf(1.5f * sinf(2.0f * t));
  }
  int ex = cx + dx, ey = EYE_Y + dy;
  if (blink || f == F_SLEEPY) {  // mắt nhắm
    thickLine(ex - 16, ey + 4, ex + 16, ey + 4, 7, COL_DARK);
    return;
  }
  if (arcy) {  // mắt cười ^ ^
    thickArc(ex, ey + 12, 20, 205, 335, 8, COL_DARK);
    if (f == F_CRY) {  // nước mắt rơi liên tục
      for (int k = 0; k < 3; k++) {
        float p = fmodf(t * 0.9f + k * 0.34f + ph, 1.0f);
        int ty = ey + 26 + (int)(p * 62);
        int rx = 7 - (int)(p * 3), ry = 12 - (int)(p * 5);
        fEllipse(ex + (isLeft ? -5 : 5), ty, rx, ry, COL_TEAR);
      }
    }
    return;
  }
  int rx = 15, ry = 20;
  if (f == F_SPARKLE) { rx = 22; ry = 27; }
  if (f == F_SWEAT) { rx = 12; ry = 16; }
  if (f == F_QUESTION) { rx = isLeft ? 13 : 17; ry = isLeft ? 17 : 22; }
  if (f == F_LISTEN) { rx = 19; ry = 26; }
  fEllipse(ex, ey, rx, ry, COL_DARK);
  int gx = ex - rx / 3 + dx / 4, gy = ey - ry / 3;  // điểm sáng lệch theo hướng nhìn
  if (f == F_SPARKLE) {
    fCircle(ex - 7 + dx / 4, ey - 10, 9, COL_WHITE);
    fCircle(ex + 8 + dx / 4, ey + 9, 4, COL_WHITE);
  } else {
    fCircle(gx, gy, max(4, rx / 3), COL_WHITE);
  }
}

// Miệng "nhép" nhẹ theo thời gian
void drawMouthPart(Face f, float t) {
  const int mx = 120, my = 186;
  if (f == F_HAPPY || f == F_LOVE || f == F_SPARKLE) {  // miệng cười há: mở ra khép lại nhẹ
    float sp = answering ? 10.0f : 3.2f, amp = answering ? 7.0f : 3.0f;  // đang trả lời thì miệng nhép nhanh hơn
    int ry = 15 + (int)lroundf(amp * sinf(sp * t));
    int rx = 23 + (int)lroundf(1.5f * sinf(1.6f * t));
    fEllipse(mx, my, rx + 4, ry + 4, COL_DARK);
    fEllipse(mx, my, rx, ry, COL_RED);
    fEllipse(mx, my + ry / 2, rx / 2, max(3, ry / 3), COL_PINK_L);
  } else if (f == F_CRY) {  // miệng khóc run run
    int mxx = mx + (int)lroundf(2.0f * sinf(14.0f * t));
    int ry = 18 + (int)lroundf(2.0f * sinf(5.0f * t));
    fEllipse(mxx, my + 2, 30, ry + 4, COL_DARK);
    fEllipse(mxx, my + 2, 26, ry, COL_RED);
    fEllipse(mxx, my + 12, 14, 6, COL_PINK_L);
  } else if (f == F_SWEAT) {  // miệng gợn sóng chạy liên tục
    int xs[5] = {94, 107, 120, 133, 146};
    int ys[5];
    for (int i = 0; i < 5; i++) ys[i] = my + (int)lroundf(6.0f * sinf(5.0f * t + i * 1.7f));
    for (int i = 0; i < 4; i++) thickLine(xs[i], ys[i], xs[i + 1], ys[i + 1], 5, COL_DARK);
  } else if (f == F_QUESTION) {  // miệng "o" co giãn
    int ry = 12 + (int)lroundf(2.5f * sinf(2.5f * t));
    fEllipse(mx, my, 11, ry + 3, COL_DARK);
    fEllipse(mx, my, 7, ry - 1, COL_RED);
  } else if (f == F_LISTEN) {  // đang nghe: miệng nhỏ "o"
    fEllipse(mx, my, 10, 11, COL_DARK);
    fEllipse(mx, my, 6, 7, COL_RED);
  } else if (f == F_SLEEPY) {  // thở: miệng nhỏ phồng xẹp chậm
    int r = 8 + (int)lroundf(2.0f * sinf(0.9f * t));
    fEllipse(mx, my, r, r + 1, COL_DARK);
    fEllipse(mx, my, r - 4, r - 3, COL_RED);
  } else {  // F_BUBBLE: miệng thẳng, hơi lắc
    int d = (int)lroundf(3.0f * sinf(1.7f * t));
    thickLine(mx - 10, my + 2 + d, mx + 10, my + 2 - d, 5, COL_DARK);
  }
}

// Hình trang trí phía trên cũng chuyển động
void drawExtrasPart(Face f, float t) {
  if (f == F_LOVE) {
    int s1 = 36 + (int)lroundf(6.0f * sinf(3.0f * t));
    drawHeart(120, 48 + (int)lroundf(3.0f * sinf(1.5f * t)), s1, COL_RED);
    drawHeart(34, 76 + (int)lroundf(3.0f * sinf(2.0f * t + 1)), 20 + (int)lroundf(4.0f * sinf(3.0f * t + 1)), COL_RED);
    drawHeart(206, 76 + (int)lroundf(3.0f * sinf(2.0f * t + 2)), 20 + (int)lroundf(4.0f * sinf(3.0f * t + 2)), COL_RED);
  } else if (f == F_SWEAT) {  // giọt mồ hôi rơi
    const float sp[3] = {26, 34, 30};
    const int xs[3] = {196, 216, 28};
    const int rr[3] = {8, 6, 6};
    for (int k = 0; k < 3; k++) {
      float p = fmodf(t * sp[k] / 52.0f + k * 0.37f, 1.0f);
      drawDrop(xs[k], 34 + (int)(p * 52), rr[k], COL_TEAR);
    }
  } else if (f == F_QUESTION) {  // dấu ? lắc lư
    fText("?", 176 + (int)lroundf(5.0f * sinf(2.0f * t)), 26 + (int)lroundf(3.0f * sinf(2.6f * t)), 4, COL_RED, 2);
    fText("?", 34 + (int)lroundf(4.0f * sinf(2.0f * t + 2)), 54 + (int)lroundf(3.0f * sinf(2.6f * t + 1)), 4, COL_RED, 1);
  } else if (f == F_SPARKLE) {  // sao lấp lánh
    drawSparkle(44, 58, (int)(15 * (0.55f + 0.45f * sinf(4.0f * t))), COL_YELLOW);
    drawSparkle(196, 44, (int)(19 * (0.55f + 0.45f * sinf(4.0f * t + 1.6f))), COL_YELLOW);
    drawSparkle(222, 76, (int)(9 * (0.55f + 0.45f * sinf(4.0f * t + 3.1f))), COL_YELLOW);
    drawSparkle(18, 76, (int)(8 * (0.55f + 0.45f * sinf(4.0f * t + 4.6f))), COL_YELLOW);
  } else if (f == F_SLEEPY) {  // zZ bay lên
    for (int k = 0; k < 2; k++) {
      float p = fmodf(t * 0.45f + k * 0.5f, 1.0f);
      fText(k ? "Z" : "z", 176 + (int)(p * 34), 62 - (int)(p * 44), 4, COL_WHITE, 1);
    }
  } else if (f == F_BUBBLE) {  // bong bóng "..." nhấp nhô, chấm hiện dần
    int b = (int)lroundf(2.0f * sinf(1.5f * t));
    fEllipse(64, 56 + b, 32, 22, COL_WHITE);
    fTri(80, 70 + b, 98, 86, 92, 64 + b, COL_WHITE);
    int on = ((int)(t * 2.0f)) % 4;  // 0..3 chấm sáng
    for (int i = 0; i < 3; i++) fCircle(50 + i * 14, 56 + b, i < on ? 4 : 2, COL_DARK);
  }
}

// ---- sprite ----
bool makeSprite(TFT_eSprite& sp, int w, int h) {
  sp.setColorDepth(16);
  return sp.createSprite(w, h) != nullptr;
}

void releaseFaceSprites() {
  spEyeL.deleteSprite();
  spEyeR.deleteSprite();
  spMouth.deleteSprite();
  spExtra.deleteSprite();
  okEyeL = okEyeR = okMouth = okExtra = false;
}

void ensureFaceSprites(Face f) {
  releaseFaceSprites();
  if (liteSprites) {  // chỉ mắt (khoảng 17 KB) để chừa RAM cho ghi âm và WiFi
    if (ESP.getFreeHeap() < 70000) return;
    okEyeL = makeSprite(spEyeL, EYE_BOX_W, 66);
    okEyeR = makeSprite(spEyeR, EYE_BOX_W, 66);
    return;
  }
  int eh = (f == F_CRY) ? 134 : 66;  // khóc: sprite cao hơn để chứa nước mắt rơi
  okEyeL = makeSprite(spEyeL, EYE_BOX_W, eh);
  okEyeR = makeSprite(spEyeR, EYE_BOX_W, eh);
  okMouth = makeSprite(spMouth, MOUTH_BOX_W, MOUTH_BOX_H);
  okExtra = hasExtras(f) ? makeSprite(spExtra, 240, EXTRA_BOX_H) : false;
}

// Vẽ một phần vào sprite rồi đẩy lên màn hình
void pushEye(TFT_eSprite& sp, int cx, bool isLeft, Face f, float t, bool blink) {
  OX = cx - EYE_BOX_W / 2;
  OY = EYE_BOX_Y;
  G = &sp;
  sp.fillSprite(COL_BLUE);
  drawEyePart(cx, isLeft, f, t, blink);
  if (f == F_CRY) drawCheeks();  // má hồng nằm lẫn trong vùng nước mắt
  sp.pushSprite(OX, OY);
  G = &tft;
  OX = OY = 0;
}

void animateFace(float t) {
  uint32_t now = millis();
  bool blink = false;
  if (now >= nextBlinkAt) {
    blink = now < nextBlinkAt + 150;
    if (!blink) nextBlinkAt = now + random(2200, 5200);
  }
  if (okEyeL) pushEye(spEyeL, EYE_L_X, true, face, t, blink);
  if (okEyeR) pushEye(spEyeR, EYE_R_X, false, face, t, blink);
  if (okMouth) {
    OX = MOUTH_BOX_X;
    OY = MOUTH_BOX_Y;
    G = &spMouth;
    spMouth.fillSprite(COL_BLUE);
    drawMouthPart(face, t);
    spMouth.pushSprite(OX, OY);
    G = &tft;
    OX = OY = 0;
  }
  if (okExtra) {
    OX = 0;
    OY = EXTRA_BOX_Y;
    G = &spExtra;
    spExtra.fillSprite(COL_BLUE);
    drawExtrasPart(face, t);
    spExtra.pushSprite(OX, OY);
    G = &tft;
    OX = OY = 0;
  }
}

// Vẽ cả khuôn mặt (nền, má hồng; và mắt/miệng/hình trang trí tĩnh nếu không tạo được sprite)
void drawFaceFull(Face f) {
  G = &tft;
  OX = OY = 0;
  tft.fillRect(0, 0, 240, 260, COL_BLUE);
  drawCheeks();
  if (!okEyeL) drawEyePart(EYE_L_X, true, f, 0, false);
  if (!okEyeR) drawEyePart(EYE_R_X, false, f, 0, false);
  if (!okMouth) drawMouthPart(f, 0);
  if (!okExtra && hasExtras(f)) drawExtrasPart(f, 0);
  drawBatteryFace();
}

void drawCaption() {
  tft.fillRect(0, 260, 240, 60, COL_BLUE);
  String t = (tempUntil && millis() < tempUntil) ? tempCaption : caption;
  if (!t.length()) return;
  String lines[3];
  bool tr = false;
  int n = wrapLines(t, 2, 224, lines, 3, tr);
  if (tr && n > 0) lines[n - 1] = ellipsize(lines[n - 1], 2, 224);
  tft.setTextColor(COL_WHITE, COL_BLUE);
  int y = 266 + (3 - n) * 9;
  for (int i = 0; i < n; i++) tft.drawCentreString(lines[i], 120, y + i * 18, 2);
}

// Hiện khuôn mặt với biểu cảm f và dòng chữ cap bên dưới
void uiFace(Face f, const String& cap) {
  mode = MODE_FACE;
  answering = false;
  face = f;
  caption = cap;
  tempUntil = 0;
  ensureFaceSprites(f);
  drawFaceFull(f);
  drawCaption();
  uint32_t now = millis();
  nextFaceAt = now + random(12000, 20000);
  nextBlinkAt = now + random(2200, 5000);
  lastAnim = 0;
  animateFace(now / 1000.0f);
}

// Khuôn mặt chuyển động liên tục, thỉnh thoảng đổi biểu cảm
void faceTick() {
  if (mode != MODE_FACE) return;
  uint32_t now = millis();
  if (tempUntil && now > tempUntil) {
    tempUntil = 0;
    drawCaption();
  }
  if (answering && now >= ansNext) {
    ansIdx++;
    if (ansIdx >= ansN) {  // nói xong: về lại câu hướng dẫn
      answering = false;
      caption = "Go ten bai hat tai http://" + pcHost + ":" + String(pcPort);
      nextFaceAt = now + 6000;
    } else {
      caption = ansPages[ansIdx];
      ansNext = now + 2600 + ansPages[ansIdx].length() * 35UL;
    }
    drawCaption();
  }
  if (!answering && now >= nextFaceAt) {
    static const Face choices[] = {F_HAPPY, F_SPARKLE, F_LOVE, F_BUBBLE, F_HAPPY, F_QUESTION, F_SWEAT, F_SLEEPY, F_CRY, F_SPARKLE};
    Face nf = face;
    for (int tries = 0; tries < 8 && nf == face; tries++) nf = choices[random(0, 10)];
    face = nf;
    ensureFaceSprites(face);
    drawFaceFull(face);
    drawCaption();
    nextFaceAt = now + random(9000, 18000);
    lastAnim = 0;
  }
  if (now - lastAnim >= 66) {  // khoảng 15 hình mỗi giây
    lastAnim = now;
    animateFace(now / 1000.0f);
  }
}

// ---------- Màn hình nghe nhạc ----------
uint16_t hsv565(float h, float s, float v) {  // h 0..360
  h = fmodf(h, 360.0f);
  float c = v * s, x = c * (1 - fabsf(fmodf(h / 60.0f, 2) - 1)), m = v - c;
  float r = 0, g = 0, b = 0;
  if (h < 60) { r = c; g = x; }
  else if (h < 120) { r = x; g = c; }
  else if (h < 180) { g = c; b = x; }
  else if (h < 240) { g = x; b = c; }
  else if (h < 300) { r = x; b = c; }
  else { r = c; b = x; }
  return RGB565((int)((r + m) * 255), (int)((g + m) * 255), (int)((b + m) * 255));
}

int elapsedSec() {
  uint32_t ms = paused ? pausedElapsed : (millis() - startedAt);
  int s = ms / 1000;
  if (durationSec > 0 && s > durationSec) s = durationSec;
  return s;
}

// Thanh trên cùng: trái = kết nối WiFi, phải = âm lượng
// Biểu tượng pin 20x10 tại (x, y), phần trăm pct
void drawBatteryIcon(int x, int y, int pct, bool chg, uint16_t col, uint16_t bg) {
  tft.fillRect(x, y, 23, 11, bg);
  tft.drawRect(x, y, 20, 10, col);
  tft.fillRect(x + 20, y + 3, 2, 4, col);
  int w = constrain(pct, 0, 100) * 16 / 100;
  if (w < 1 && pct > 0) w = 1;
  tft.fillRect(x + 2, y + 2, w, 6, col);
  if (chg) {  // tia chớp
    tft.fillTriangle(x + 11, y + 1, x + 6, y + 6, x + 10, y + 6, COL_YELLOW);
    tft.fillTriangle(x + 9, y + 9, x + 14, y + 4, x + 10, y + 4, COL_YELLOW);
  }
}

// Pin ở giữa thanh trên cùng của máy nghe nhạc
void drawBatteryTop() {
  if (batPct < 0) return;
  uint16_t col = batPct <= 15 && !batCharging ? COL_RED : COL_WHITE;
  drawBatteryIcon(92, 6, batPct, batCharging, col, COL_BG);
  tft.setTextColor(col, COL_BG);
  tft.drawString(String(batPct) + "%", 119, 3, 2);
}

// Pin nhỏ ở giữa mép trên của màn hình khuôn mặt (nền xanh)
void drawBatteryFace() {
  if (batPct < 0) return;
  tft.fillRect(84, 0, 72, 14, COL_BLUE);
  uint16_t col = batPct <= 15 && !batCharging ? COL_YELLOW : COL_WHITE;  // pin yếu: vàng (đỏ khó thấy trên nền xanh)
  drawBatteryIcon(92, 2, batPct, batCharging, col, COL_BLUE);
  tft.setTextColor(col, COL_BLUE);
  tft.drawString(String(batPct) + "%", 119, 3, 1);
}

void drawTopBar() {
  tft.fillRect(0, 0, 240, 22, COL_BG);
  for (int i = 0; i < 4; i++) {  // vạch sóng WiFi
    int h = 4 + i * 3;
    tft.fillRect(8 + i * 5, 17 - h, 3, h, i < wifiBarsNow ? COL_WHITE : COL_BAR_BG);
  }
  if (wifiBarsNow == 0) {  // mất kết nối: dấu x đỏ
    thickLine(30, 7, 38, 15, 3, COL_RED);
    thickLine(38, 7, 30, 15, 3, COL_RED);
  }
  tft.setTextColor(COL_GREY, COL_BG);
  tft.drawString(fitLine(wifiBarsNow ? wifiLabel : String("Mat WiFi"), 1, 54), 32 + (wifiBarsNow ? 0 : 10), 7, 1);
  drawBatteryTop();
  // loa nhỏ + số âm lượng
  tft.setTextColor(COL_GREY, COL_BG);
  tft.fillRect(176, 8, 5, 6, COL_GREY);
  tft.fillTriangle(181, 8, 181, 13, 187, 5, COL_GREY);
  tft.fillTriangle(181, 8, 181, 13, 187, 17, COL_GREY);
  tft.drawRightString(String(volLevel), 232, 3, 2);
  tft.fillRect(190, 9, 3, 3, COL_GREY);
}

// ---- Đĩa than xoay ----
const int DISC_X = 120, DISC_Y = 92, DISC_R = 64, LABEL_R = 30;

void drawWedges(float ang, uint16_t col) {
  for (int k = 0; k < 3; k++) {
    float a1 = (ang + k * 120 - 38) * 0.0174533f, a2 = (ang + k * 120 + 38) * 0.0174533f;
    int r = LABEL_R - 3;
    tft.fillTriangle(DISC_X, DISC_Y, DISC_X + (int)(cosf(a1) * r), DISC_Y + (int)(sinf(a1) * r), DISC_X + (int)(cosf(a2) * r),
                     DISC_Y + (int)(sinf(a2) * r), col);
  }
}

void drawDots(float ang, uint16_t col) {  // hai chấm sáng chạy theo vành đĩa
  for (int k = 0; k < 2; k++) {
    float a = (ang + k * 180) * 0.0174533f;
    tft.fillCircle(DISC_X + (int)lroundf(cosf(a) * 54), DISC_Y + (int)lroundf(sinf(a) * 54), 3, col);
  }
}

void drawDisc(const String& seed) {
  uint32_t h = 7;
  for (size_t i = 0; i < seed.length(); i++) h = h * 131 + (uint8_t)seed[i];
  float hue = (float)(h % 360);
  discBase = hsv565(hue, 0.60f, 0.62f);
  discLight = hsv565(hue + 20, 0.45f, 0.92f);
  tft.fillCircle(DISC_X, DISC_Y, DISC_R + 2, RGB565(52, 56, 70));  // viền
  tft.fillCircle(DISC_X, DISC_Y, DISC_R, COL_VINYL);
  tft.drawCircle(DISC_X, DISC_Y, 61, RGB565(46, 48, 58));  // rãnh đĩa
  tft.drawCircle(DISC_X, DISC_Y, 47, RGB565(40, 42, 52));
  tft.drawCircle(DISC_X, DISC_Y, 43, RGB565(36, 38, 48));
  tft.drawCircle(DISC_X, DISC_Y, 39, RGB565(40, 42, 52));
  tft.fillCircle(DISC_X, DISC_Y, LABEL_R, discBase);  // nhãn giữa đĩa
  drawWedges(discAngle, discLight);
  drawDots(discAngle, RGB565(130, 138, 156));
  tft.fillCircle(DISC_X, DISC_Y, 4, COL_BG);  // lỗ giữa
  discPrevAngle = discAngle;
  discDrawn = true;
}

// Xoay đĩa thêm một chút (chỉ vẽ lại phần thay đổi, đỡ nháy màn hình)
void spinStep() {
  if (mode != MODE_PLAYER || !discDrawn || paused) return;
  discAngle += 14;
  if (discAngle >= 360) discAngle -= 360;
  drawDots(discPrevAngle, COL_VINYL);
  drawWedges(discPrevAngle, discBase);
  drawWedges(discAngle, discLight);
  drawDots(discAngle, RGB565(130, 138, 156));
  tft.fillCircle(DISC_X, DISC_Y, 4, COL_BG);
  discPrevAngle = discAngle;
}

void drawProgress() {
  if (mode != MODE_PLAYER) return;
  int el = elapsedSec();
  tft.fillRect(8, 258, 224, 30, COL_BG);
  tft.fillRoundRect(20, 262, 200, 4, 2, COL_BAR_BG);
  int w = durationSec > 0 ? (int)constrain((long)el * 200 / durationSec, 0, 200) : 0;
  if (w > 0) tft.fillRoundRect(20, 262, w, 4, 2, COL_CYAN);
  tft.fillCircle(20 + w, 264, 5, COL_WHITE);
  tft.setTextColor(COL_GREY, COL_BG);
  if (!playing && !paused) tft.drawString("Dang tai...", 20, 270, 2);
  else tft.drawString(mmss(el), 20, 270, 2);
  if (durationSec > 0) tft.drawRightString(mmss(durationSec), 220, 270, 2);
}

void drawControls() {
  tft.fillRect(0, 288, 240, 32, COL_BG);
  tft.drawCircle(50, 303, 13, COL_GREY);   // VOL-
  tft.fillRect(44, 302, 13, 3, COL_GREY);
  tft.drawCircle(190, 303, 13, COL_GREY);  // VOL+
  tft.fillRect(184, 302, 13, 3, COL_GREY);
  tft.fillRect(189, 297, 3, 13, COL_GREY);
  tft.fillCircle(120, 303, 16, COL_WHITE);  // TALK: tạm dừng / phát tiếp
  if (paused) {
    tft.fillTriangle(114, 295, 114, 311, 128, 303, COL_BLACK);
  } else {
    tft.fillRect(113, 295, 5, 16, COL_BLACK);
    tft.fillRect(122, 295, 5, 16, COL_BLACK);
  }
}

void drawPlayer() {
  tft.fillScreen(COL_BG);
  drawTopBar();
  drawDisc(songTitle);
  String lines[3];
  bool tr = false;
  int font = 4, lh = 26;
  int n = wrapLines(songTitle, 4, 224, lines, 2, tr);
  if (tr) {  // tên dài: đổi sang chữ nhỏ hơn, tối đa 3 dòng
    font = 2;
    lh = 18;
    n = wrapLines(songTitle, 2, 224, lines, 3, tr);
    if (tr && n > 0) lines[n - 1] = ellipsize(lines[n - 1], 2, 224);
  }
  tft.setTextColor(COL_WHITE, COL_BG);
  int y = 164;
  for (int i = 0; i < n; i++) {
    tft.drawString(lines[i], 8, y, font);
    y += lh;
  }
  if (songArtist.length()) {
    tft.setTextColor(COL_GREY, COL_BG);
    tft.drawString(fitLine(songArtist, 2, 224), 8, y + 2, 2);
  }
  if (prevSong.length()) {
    tft.setTextColor(COL_DIM, COL_BG);
    tft.drawString(fitLine("Truoc: " + prevSong, 2, 224), 8, 240, 2);
  }
  drawProgress();
  drawControls();
}

void uiPlayer() {
  mode = MODE_PLAYER;
  answering = false;
  tempUntil = 0;
  discAngle = 0;
  releaseFaceSprites();  // trả RAM cho bộ giải mã nhạc
  drawPlayer();
}

// Báo âm lượng thay đổi
void showVolume() {
  if (mode == MODE_PLAYER) {
    drawTopBar();
  } else {
    tempCaption = "Am luong: " + String(volLevel) + "/10";
    tempUntil = millis() + 1500;
    drawCaption();
  }
}
// ==== UI END ====

// ---------- Âm thanh ----------
void onStatus(void* cbData, int code, const char* string) {
  if (millis() - lastErrLog > 1000) {  // lỗi giải mã có thể bắn liên tục
    lastErrLog = millis();
    Serial.printf("TRANG THAI (%s) %d: %s\n", (const char*)cbData, code, string);
  }
}

void stopStream() {
  if (mp3) { mp3->stop(); delete mp3; mp3 = nullptr; }
  if (buff) { buff->close(); delete buff; buff = nullptr; }
  if (file) { file->close(); delete file; file = nullptr; }
  playing = false;
  speaking = false;
}

// bufBytes: kích thước bộ đệm. Nhạc dùng 64 KB; giọng đọc ngắn nên dùng bộ đệm nhỏ để dành RAM cho khuôn mặt
bool startStreamSized(const String& url, uint32_t prefillMs, uint32_t bufBytes) {
  stopStream();
  Serial.println("Phat: " + url);
  file = new AudioFileSourceICYStream(url.c_str());
  buff = new AudioFileSourceBuffer(file, bufBytes);
  buff->RegisterStatusCB(onStatus, (void*)"dem");
  // Đổ đầy bộ đệm trước khi bắt đầu giải mã, để không bị hụt dữ liệu ngay đầu bài
  uint32_t t0 = millis();
  while (millis() - t0 < prefillMs) {
    buff->loop();
    delay(10);
  }
  mp3 = new AudioGeneratorMP3();
  mp3->RegisterStatusCB(onStatus, (void*)"mp3");
  return mp3->begin(buff, out);
}

bool startStream(const String& url, uint32_t prefillMs) {
  return startStreamSized(url, prefillMs, 65536);
}

String streamUrl(const String& path, uint32_t pos) {
  String u = "http://" + pcHost + ":" + String(pcPort) + path;
  if (pos > 0) u += "?pos=" + String(pos);
  return u;
}

// ---------- Lệnh từ máy tính ----------
void pauseToggle() {
  if (playing && curPath.length()) {  // đang phát -> tạm dừng, nhớ vị trí
    pausedPos = basePos + (buff ? buff->getPos() : (file ? file->getPos() : 0));
    pausedElapsed = millis() - startedAt;
    stopStream();
    paused = true;
    drawTopBar();
    drawControls();
  } else if (paused && curPath.length()) {  // phát tiếp đúng chỗ
    paused = false;
    basePos = pausedPos;
    resumeTries++;
    if (startStream(streamUrl(curPath, pausedPos), 1500)) {
      playing = true;
      startedAt = millis() - pausedElapsed;
    } else {
      curPath = "";
      uiFace(F_CRY, "Khong phat tiep duoc");
      return;
    }
    drawTopBar();
    drawControls();
  }
}

Face faceFromName(const String& n) {
  if (n == "love") return F_LOVE;
  if (n == "cry") return F_CRY;
  if (n == "sweat") return F_SWEAT;
  if (n == "question") return F_QUESTION;
  if (n == "sparkle") return F_SPARKLE;
  if (n == "sleepy") return F_SLEEPY;
  if (n == "bubble") return F_BUBBLE;
  return F_HAPPY;
}

// Hiện câu trả lời (các trang cách nhau bằng dấu |) với biểu cảm tương ứng
void showAnswer(const String& pages, Face f) {
  ansN = 0;
  int start = 0;
  for (int i = 0; i <= (int)pages.length() && ansN < 6; i++) {
    if (i == (int)pages.length() || pages[i] == '|') {
      String pg = pages.substring(start, i);
      pg.trim();
      if (pg.length()) ansPages[ansN++] = pg;
      start = i + 1;
    }
  }
  if (!ansN) return;
  uiFace(f, ansPages[0]);
  ansIdx = 0;
  answering = true;
  ansNext = millis() + 2600 + ansPages[0].length() * 35UL;
  nextFaceAt = ansNext + 600000UL;  // không tự đổi mặt trong lúc đang nói
}

void applyCommand(JsonObjectConst c) {
  ecoExit();
  lastActive = millis();
  String action = String((const char*)(c["action"] | ""));
  String heard = String((const char*)(c["heard"] | ""));
  Serial.println("Lenh: " + action + " | " + heard);

  if (action == "play") {
    String title = String((const char*)(c["title_ascii"] | ""));
    String artist = String((const char*)(c["artist_ascii"] | ""));
    String path = String((const char*)(c["play"] | ""));
    if (!path.length()) return;
    stopStream();
    paused = false;
    if (songOk && songTitle.length()) prevSong = songTitle;  // bài trước thành "Truoc: ..."
    songTitle = title;
    songArtist = artist;
    songOk = false;
    durationSec = c["duration"] | 0;
    curPath = path;
    basePos = 0;
    resumeTries = 0;
    startedAt = millis();
    pausedElapsed = 0;
    uiPlayer();  // hiện máy nghe nhạc ngay (đang tải...)
    if (!startStream(streamUrl(path, 0), 3000)) {
      curPath = "";
      uiFace(F_CRY, "Khong phat duoc luong nhac");
      return;
    }
    playing = true;
    songOk = true;
    startedAt = millis();
    drawTopBar();
  } else if (action == "chat") {
    String pages = String((const char*)(c["pages"] | ""));
    Face f = faceFromName(String((const char*)(c["emotion"] | "happy")));
    String speak = String((const char*)(c["speak"] | ""));
    if (speak.length()) {  // có giọng đọc: dừng nhạc (nếu đang phát), hiện mặt và đọc câu trả lời
      stopStream();
      paused = false;
      curPath = "";
      showAnswer(pages, f);
      if (mode != MODE_FACE) uiFace(f, "");
      if (startStreamSized(streamUrl(speak, 0), 600, 16384)) {
        speaking = true;
      } else {
        stopStream();
        Serial.println("Khong phat duoc giong noi");
      }
      Serial.printf("Heap trong: %u\n", ESP.getFreeHeap());
    } else if (mode == MODE_FACE) {  // không có giọng đọc: chỉ hiện chữ, không làm gián đoạn nhạc
      showAnswer(pages, f);
    }
  } else if (action == "stop") {
    stopStream();
    paused = false;
    curPath = "";
    uiFace(F_SLEEPY, "Da tat nhac. Go bai khac tai http://" + pcHost + ":" + String(pcPort));
  } else if (action == "louder" || action == "quieter") {
    volLevel = constrain(volLevel + (action == "louder" ? 2 : -2), 0, 10);
    out->SetGain(volGain());
    showVolume();
  }
}

// Hỏi máy tính xem có lệnh mới không
void buttonTask(void*) {
  const int pins[3] = {PIN_TALK, PIN_VOL_UP, PIN_VOL_DOWN};
  bool stable[3] = {false, false, false}, lastRaw[3] = {false, false, false};
  uint8_t same[3] = {0, 0, 0}, edges[3] = {0, 0, 0}, bounceDown[3] = {0, 0, 0};
  uint32_t tDown[3] = {0, 0, 0};
  for (;;) {
    for (int i = 0; i < 3; i++) {
      bool raw = gpio_get_level((gpio_num_t)pins[i]) == 0;  // đọc thẳng thanh ghi: nhẹ stack hơn digitalRead
      if (raw != lastRaw[i]) {  // một cạnh của tín hiệu thô
        lastRaw[i] = raw;
        same[i] = 0;
        if (edges[i] < 250) edges[i]++;
      } else if (same[i] < 250) {
        same[i]++;
      }
      if (same[i] >= BTN_DEBOUNCE_MS) {  // tín hiệu đứng yên đủ 15 ms
        if (raw != stable[i]) {          // và khác mức đã chấp nhận: đây là một lần nhấn hoặc nhả thật
          uint8_t bn = edges[i] > 0 ? edges[i] - 1 : 0;  // cạnh thừa = số lần nảy
          btnBounce += bn;
          stable[i] = raw;
          if (raw) {
            tDown[i] = millis() - BTN_DEBOUNCE_MS;
            bounceDown[i] = bn;
            btnCount[i]++;
            btnMask |= (1 << i);
          } else {
            btnMask &= ~(1 << i);
            uint32_t d = millis() - BTN_DEBOUNCE_MS - tDown[i];
            BtnEvt& e = btnQ[btnQw % BTN_Q];
            e.id = i;
            e.dur = d > 65000 ? 65000 : d;
            e.bounce = bounceDown[i] + bn;
            e.endMs = millis();
            btnQw++;
          }
        } else if (edges[i] > 0) {
          btnGlitch++;  // xung ngắn rồi quay lại mức cũ: nhiễu, đã bị bộ lọc bỏ
        }
        edges[i] = 0;
      }
    }
    vTaskDelay(1);
  }
}

// Đường bao âm thanh 24 ô, thang dB (0 = -60 dBFS, z = 0 dBFS), mỗi ô một ký tự 0-9 a-z
char ampLevelChar(int p) {
  if (p <= 0) return '0';
  float l = (20.0f * log10f(p / 32768.0f) + 60.0f) / 60.0f;
  int v = (int)(constrain(l, 0.0f, 1.0f) * 35.0f);
  return v < 10 ? '0' + v : 'a' + v - 10;
}

// Phần số đo âm thanh trước/sau gain phần mềm (chỉ có khi đang phát tiếng)
String ampQuery() {
  if (amp.n == 0 || millis() - amp.lastMs > 1500) {
    amp.n = 0; amp.sqPre = 0; amp.sqPost = 0; amp.pkPre = 0; amp.pkPost = 0;
    return "";
  }
  char ePre[AMP_BUCKETS + 1], ePost[AMP_BUCKETS + 1], b[120];
  uint32_t nowB = millis() / AMP_BUCKET_MS;
  for (int j = 0; j < AMP_BUCKETS; j++) {
    uint32_t bk = nowB - (AMP_BUCKETS - 1) + j;
    int k = bk % AMP_BUCKETS;
    ePre[j] = ampLevelChar(amp.stamp[k] == bk ? amp.bPre[k] : 0);
    ePost[j] = ampLevelChar(amp.stamp[k] == bk ? amp.bPost[k] : 0);
  }
  ePre[AMP_BUCKETS] = 0;
  ePost[AMP_BUCKETS] = 0;
  snprintf(b, sizeof(b), "&pp=%d&pr=%d&qp=%d&qr=%d&ae=", amp.pkPre, (int)sqrt((double)amp.sqPre / amp.n), amp.pkPost, (int)sqrt((double)amp.sqPost / amp.n));
  String q = String(b) + ePre + "&ao=" + ePost;
  amp.n = 0; amp.sqPre = 0; amp.sqPost = 0; amp.pkPre = 0; amp.pkPost = 0;  // cửa sổ đo mới cho lần gửi sau
  return q;
}

// Sự kiện nút chưa báo: "nút,thời gian giữ ms,số lần nảy,tuổi ms" nối bằng dấu _ (tối đa 6 sự kiện mỗi lần)
String buttonQuery() {
  char b[60];
  snprintf(b, sizeof(b), "&bt=%d&bc=%u,%u,%u&bg=%u&bb=%u", (int)btnMask, (unsigned)btnCount[0], (unsigned)btnCount[1], (unsigned)btnCount[2],
           (unsigned)btnGlitch, (unsigned)btnBounce);
  String q = String(b);
  if ((uint8_t)(btnQw - btnQr) > BTN_Q) btnQr = btnQw - BTN_Q;  // đầy: bỏ sự kiện cũ nhất
  String ev = "";
  for (int c = 0; c < 6 && btnQr != btnQw; c++, btnQr++) {
    BtnEvt e = btnQ[btnQr % BTN_Q];
    char t[40];
    snprintf(t, sizeof(t), "%s%d,%u,%u,%lu", ev.length() ? "_" : "", e.id, e.dur, e.bounce, (unsigned long)(millis() - e.endMs));
    ev += t;
  }
  if (ev.length()) q += "&be=" + ev;
  return q;
}

// Số đo gắn vào mỗi lần hỏi /poll để trang Thông số trên máy tính hiển thị trực tiếp
String telemetryQuery() {
  static const char* NAME[PW_COUNT] = {"IDLE", "REC", "TX", "WAIT", "SPEAK", "PLAY", "ECO", "SLEEP"};
  char b[200];
  int n = 0;
  if (inaOk && telV > 0) n += snprintf(b + n, sizeof(b) - n, "&v=%.2f&i=%.1f&p=%d&c=%d", telV, telmA, batPct, batCharging ? 1 : 0);
  n += snprintf(b + n, sizeof(b) - n, "&r=%d&st=%s&h=%u&vol=%d&up=%lu&cpu=%d", WiFi.RSSI(), NAME[curPwrState()], (unsigned)ESP.getFreeHeap(), volLevel,
                (unsigned long)(millis() / 1000), (int)getCpuFrequencyMhz());
  return String(b) + buttonQuery() + ampQuery();
}

void pollPC() {
  HTTPClient http;
  http.setConnectTimeout(1500);
  http.setTimeout(2500);
  String url = "http://" + pcHost + ":" + String(pcPort) + "/poll?since=" + String(lastSeq) + telemetryQuery();
  if (!http.begin(url)) return;
  int code = http.GET();
  static int pollFails = 0;
  if (code != 200) {
    http.end();
    if (++pollFails >= 3 && !playing && !speaking) {  // máy tính không trả lời 3 lần liền (có thể đổi địa chỉ IP): tự tìm lại
      pollFails = 0;
      Serial.println("May tinh khong tra loi, dang tim lai...");
      findServer();
    }
    return;
  }
  pollFails = 0;
  String body = http.getString();
  http.end();
  JsonDocument doc;
  if (deserializeJson(doc, body)) return;
  long seq = doc["seq"] | -1;
  if (seq < 0) return;
  if (lastSeq < 0 || seq < lastSeq) {  // lần đầu, hoặc máy chủ vừa khởi động lại: chỉ đồng bộ, không phát lại lệnh cũ
    lastSeq = seq;
    return;
  }
  if (seq > lastSeq && doc["cmd"].is<JsonObject>()) {
    lastSeq = seq;
    applyCommand(doc["cmd"].as<JsonObjectConst>());
  }
}

// ---------- Nút ----------
// ---------- Mic (I2S0; loa dùng I2S1) ----------
bool micOn = false;

// 16 bit -> 8 bit u-law (chuẩn điện thoại G.711): nhẹ một nửa, vẫn đủ rõ để nhận dạng giọng nói
uint8_t linear2ulaw(int16_t pcm) {
  const int BIAS = 0x84, CLIP = 32635;
  int v = pcm;
  int sign = (v >> 8) & 0x80;
  if (sign) v = -v;
  if (v > CLIP) v = CLIP;
  v += BIAS;
  int exponent = 7;
  for (int mask = 0x4000; (v & mask) == 0 && exponent > 0; mask >>= 1) exponent--;
  int mantissa = (v >> (exponent + 3)) & 0x0F;
  return (uint8_t)(~(sign | (exponent << 4) | mantissa));
}

// Đọc cả hai kênh của mic và tự chọn kênh có tiếng. Nếu chân L/R của mic lỏng hoặc nối chưa chắc thì mic nhảy
// qua lại giữa hai kênh, đọc một kênh cố định sẽ thu lúc được lúc không; chọn kênh mạnh hơn thì hết lỗi đó.
void micInit() {
  i2s_config_t cfg = {};
  cfg.mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX);
  cfg.sample_rate = MIC_RATE;
  cfg.bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT;  // INMP441: 24 bit nằm trong khung 32 bit
  cfg.channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT;
  cfg.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  cfg.intr_alloc_flags = ESP_INTR_FLAG_LEVEL1;
  cfg.dma_buf_count = 8;
  cfg.dma_buf_len = 256;
  cfg.use_apll = false;
  i2s_pin_config_t pins = {};
  pins.mck_io_num = I2S_PIN_NO_CHANGE;
  pins.bck_io_num = PIN_MIC_SCK;
  pins.ws_io_num = PIN_MIC_WS;
  pins.data_out_num = I2S_PIN_NO_CHANGE;
  pins.data_in_num = PIN_MIC_SD;
  i2s_driver_install(I2S_NUM_0, &cfg, 0, NULL);
  i2s_set_pin(I2S_NUM_0, &pins);
  micOn = true;  // mic chạy liên tục: sau mỗi lần bật INMP441 cần ~3 giây mới ổn định, nên không tắt nó
}

int32_t dcInA = 0, dcOutA = 0, dcInB = 0, dcOutB = 0;  // bộ lọc loại thành phần một chiều của từng kênh
float enA = 0, enB = 0;                                  // mức năng lượng trung bình của từng kênh
int micPick = 0;                                         // 0 = kênh A, 1 = kênh B

// Đọc một khối (tối đa 128 mẫu 16 bit) của kênh đang chọn. Trả về số mẫu.
int readMono(int16_t* out) {
  static int32_t raw[256];
  static int16_t va[128], vb[128];
  size_t br = 0;
  i2s_read(I2S_NUM_0, raw, sizeof(raw), &br, 100 / portTICK_PERIOD_MS);
  int frames = br / 8;
  if (frames > 128) frames = 128;
  long sa = 0, sb = 0;
  for (int i = 0; i < frames; i++) {
    int32_t xa = raw[2 * i] >> MIC_SHIFT, xb = raw[2 * i + 1] >> MIC_SHIFT;
    int32_t ya = xa - dcInA + (dcOutA * 995) / 1000;
    int32_t yb = xb - dcInB + (dcOutB * 995) / 1000;
    dcInA = xa;
    dcOutA = ya;
    dcInB = xb;
    dcOutB = yb;
    va[i] = (int16_t)constrain(ya, -32768, 32767);
    vb[i] = (int16_t)constrain(yb, -32768, 32767);
    sa += abs((int)va[i]);
    sb += abs((int)vb[i]);
  }
  if (frames > 0) {
    enA = 0.9f * enA + 0.1f * (sa / (float)frames);
    enB = 0.9f * enB + 0.1f * (sb / (float)frames);
    if (enB > enA * 1.6f + 20) micPick = 1;
    else if (enA > enB * 1.6f + 20) micPick = 0;
  }
  memcpy(out, micPick ? vb : va, frames * sizeof(int16_t));
  return frames;
}

// bỏ dữ liệu cũ tích lại trong bộ đệm
void micFlush(uint32_t ms) {
  static int16_t tmp[128];
  uint32_t t0 = millis();
  while (millis() - t0 < ms) readMono(tmp);
}

// Hiện khuôn mặt (chỉ sprite mắt) trong lúc ghi âm / gửi đi
void uiFaceLite(Face f, const String& cap) {
  liteSprites = true;
  uiFace(f, cap);
  liteSprites = false;
}

// Đang nghe: khuôn mặt "lắng nghe" (mắt tròn to, miệng nhỏ), sóng âm hai bên mặt to nhỏ theo tiếng nói
void drawListening() {
  micBars = -1;
  uiFaceLite(F_LISTEN, "Dang nghe... tha nut TALK de gui");
}

void drawLevel(int peak) {
  int bars = peak > 5000 ? 3 : peak > 1500 ? 2 : peak > 300 ? 1 : 0;
  if (bars == micBars) return;
  micBars = bars;
  G = &tft;
  OX = OY = 0;
  tft.fillRect(0, 84, 38, 68, COL_BLUE);
  tft.fillRect(202, 84, 38, 68, COL_BLUE);
  for (int i = 0; i < bars; i++) {
    int r = 92 + i * 8;
    uint16_t col = (i == 2) ? COL_YELLOW : COL_WHITE;
    thickArc(120, 120, r, 162, 198, 7, col);
    thickArc(120, 120, r, 342, 378, 7, col);
  }
}

// Đang xử lý: khuôn mặt "suy nghĩ", mắt vẫn đảo và chớp
void drawThinking(int dots) {
  if (dots == 0) uiFaceLite(F_BUBBLE, "Dang xu ly...");
  else animateFace(millis() / 1000.0f);
}

// Ghi âm trong lúc còn giữ nút TALK. Trả về true nếu đủ dài.
// ---------- Phân tích phổ (FFT 256 điểm) ngay trên ESP32 ----------
// Cửa sổ Hann 256 mẫu ở 16 kHz: mỗi bin rộng 62,5 Hz. Dùng để (1) vẽ 16 thanh phổ khi đang nghe và (2) tính tỉ lệ năng lượng
// trong dải tiếng nói 100-3400 Hz so với toàn dải: nếu rất thấp thì đó là tiếng ù, gió hoặc tiếng rít chứ không phải giọng nói.
const int FFT_N = 256;
const int SPEC_BANDS = 16;
const float SPEC_MIN_RATIO = 0.55f;  // dưới mức này thì bỏ, không gửi lên máy tính (đo thật: im lặng 0,37; giọng nói 0,91 đến 0,98; giọng nhỏ nhất 0,70)
const int MIC_CLIP_PEAK = 32000;     // biên độ chạm trần 16 bit: thổi vào mic hoặc quá to, bản thu bị méo nên bỏ
float fftRe[FFT_N], fftIm[FFT_N], fftWin[FFT_N], fftCos[FFT_N / 2], fftSin[FFT_N / 2], fftSum[FFT_N / 2];
int16_t fftBuf[FFT_N];
int fftFill = 0, fftWindows = 0;
float barLvl[SPEC_BANDS];
const uint8_t BAND_EDGE[SPEC_BANDS + 1] = {1, 2, 3, 4, 5, 6, 8, 10, 13, 17, 22, 29, 38, 50, 70, 95, 128};  // chỉ số bin của 16 thanh
float specRatio = 0, specPeakHz = 0, specCentroidHz = 0;
int specBandPct[SPEC_BANDS];  // mức 16 dải của cả lần nói (0..100), báo lên trang Thông số
bool specValid = false;

void specReset() {
  static bool inited = false;
  if (!inited) {
    inited = true;
    for (int i = 0; i < FFT_N; i++) fftWin[i] = 0.5f - 0.5f * cosf(2.0f * PI * i / (FFT_N - 1));
    for (int i = 0; i < FFT_N / 2; i++) {
      fftCos[i] = cosf(-2.0f * PI * i / FFT_N);
      fftSin[i] = sinf(-2.0f * PI * i / FFT_N);
    }
  }
  memset(fftSum, 0, sizeof(fftSum));
  memset(barLvl, 0, sizeof(barLvl));
  fftFill = 0;
  fftWindows = 0;
  specValid = false;
}

// FFT cơ số 2 tại chỗ (thuật toán Cooley-Tukey, rút gọn theo thời gian)
void fft256() {
  for (int i = 1, j = 0; i < FFT_N; i++) {  // đảo thứ tự bit
    int bit = FFT_N >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) {
      float t = fftRe[i]; fftRe[i] = fftRe[j]; fftRe[j] = t;
      t = fftIm[i]; fftIm[i] = fftIm[j]; fftIm[j] = t;
    }
  }
  for (int len = 2; len <= FFT_N; len <<= 1) {
    int half = len >> 1, step = FFT_N / len;
    for (int i = 0; i < FFT_N; i += len) {
      for (int k = 0; k < half; k++) {
        float wr = fftCos[k * step], wi = fftSin[k * step];
        int a = i + k, b = a + half;
        float tr = fftRe[b] * wr - fftIm[b] * wi, ti = fftRe[b] * wi + fftIm[b] * wr;
        fftRe[b] = fftRe[a] - tr;
        fftIm[b] = fftIm[a] - ti;
        fftRe[a] += tr;
        fftIm[a] += ti;
      }
    }
  }
}

void specProcess() {
  for (int i = 0; i < FFT_N; i++) {
    fftRe[i] = fftBuf[i] * fftWin[i];
    fftIm[i] = 0;
  }
  fft256();
  float p[FFT_N / 2];
  p[0] = 0;
  for (int k = 1; k < FFT_N / 2; k++) {
    p[k] = fftRe[k] * fftRe[k] + fftIm[k] * fftIm[k];
    fftSum[k] += p[k];
  }
  for (int b = 0; b < SPEC_BANDS; b++) {  // mức từng thanh: công suất trung bình mỗi bin, đổi ra dB, 40 dB = 0, 100 dB = đầy
    float sum = 0;
    int lo = BAND_EDGE[b], hi = BAND_EDGE[b + 1];
    for (int k = lo; k < hi; k++) sum += p[k];
    float db = 10.0f * log10f(sum / (hi - lo) + 1.0f);
    float v = constrain((db - 40.0f) / 60.0f, 0.0f, 1.0f);
    barLvl[b] = v > barLvl[b] ? v : barLvl[b] * 0.85f;
  }
  fftWindows++;
}

void specPush(int16_t sample) {
  fftBuf[fftFill++] = sample;
  if (fftFill == FFT_N) {
    specProcess();
    fftFill = 0;
  }
}

void specFinish() {
  float total = 0, speech = 0, centroid = 0, best = 0;
  int bestBin = 1;
  for (int k = 1; k < FFT_N / 2; k++) {
    float v = fftSum[k];
    total += v;
    centroid += v * k;
    if (k >= 2 && k <= 54) speech += v;  // bin 2..54 = 125..3375 Hz
    if (v > best) { best = v; bestBin = k; }
  }
  specValid = fftWindows >= 8 && total > 0;
  specRatio = specValid ? speech / total : 0;
  specPeakHz = bestBin * 62.5f;
  specCentroidHz = total > 0 ? centroid / total * 62.5f : 0;
  for (int b = 0; b < SPEC_BANDS; b++) {  // trung bình công suất mỗi dải qua mọi cửa sổ, đổi ra dB giống thanh trên màn hình
    float sum = 0;
    int lo = BAND_EDGE[b], hi = BAND_EDGE[b + 1];
    for (int k = lo; k < hi; k++) sum += fftSum[k];
    float db = 10.0f * log10f(sum / (hi - lo) / (fftWindows > 0 ? fftWindows : 1) + 1.0f);
    specBandPct[b] = (int)(constrain((db - 40.0f) / 60.0f, 0.0f, 1.0f) * 100.0f);
  }
  Serial.printf("Pho (FFT %d diem, %d cua so): ti le tieng noi=%.2f, dinh=%.0f Hz, trong tam=%.0f Hz\n", FFT_N, fftWindows, specRatio, specPeakHz, specCentroidHz);
}

// Vẽ 16 thanh phổ ở dải trống dưới khuôn mặt (y 228..256); thanh trong dải tiếng nói màu trắng, ngoài dải màu vàng
void drawSpectrum() {
  for (int b = 0; b < SPEC_BANDS; b++) {
    int x = 8 + b * 14, h = (int)(barLvl[b] * 28);
    bool speech = BAND_EDGE[b] >= 2 && BAND_EDGE[b] < 55;
    tft.fillRect(x, 228, 11, 28 - h, COL_BLUE);
    if (h > 0) tft.fillRect(x, 256 - h, 11, h, speech ? COL_WHITE : COL_YELLOW);
  }
}

bool recordWhileHeld(Rec& r, int& peakOut) {
  static int16_t buf[128];
  peakOut = 0;
  size_t skip = (size_t)MIC_RATE * MIC_SETTLE_MS / 1000;
  int winPeak = 0;
  uint32_t lastUi = 0, lastAn = 0;
  bool full = false;

  micFlush(100);
  specReset();
  while (digitalRead(PIN_TALK) == LOW && !full) {
    int n = readMono(buf);
    for (int i = 0; i < n; i++) {
      if (skip) {
        skip--;
        continue;
      }
      specPush(buf[i]);
      int a = abs((int)buf[i]);
      if (a > winPeak) winPeak = a;
      if (a > peakOut) peakOut = a;
      if (!r.add(linear2ulaw(buf[i]))) {
        full = true;
        break;
      }
    }
    if (millis() - lastUi > 100) {
      drawLevel(winPeak);
      drawSpectrum();
      winPeak = 0;
      lastUi = millis();
    }
    if (millis() - lastAn > 66) {
      lastAn = millis();
      animateFace(millis() / 1000.0f);
    }
  }
  specFinish();
  return r.bytes >= (size_t)MIC_RATE * MIN_RECORD_MS / 1000;
}

// ---------- tìm máy tính trong mạng ----------
// nhac_server.py trả lời lời gọi "NHAC?" (UDP, cổng 8001): ESP32 tự tìm ra máy tính dù địa chỉ IP bị đổi
bool findServer() {
  WiFiUDP udp;
  if (!udp.begin(8002)) return false;
  for (int attempt = 0; attempt < 3; attempt++) {
    udp.beginPacket(WiFi.broadcastIP(), 8001);
    udp.write((const uint8_t*)"NHAC?", 5);
    udp.endPacket();
    uint32_t t0 = millis();
    while (millis() - t0 < 700) {
      int n = udp.parsePacket();
      if (n >= 5) {
        char b[32];
        int m = udp.read(b, 31);
        b[m > 0 ? m : 0] = 0;
        if (strncmp(b, "NHAC:", 5) == 0) {
          pcHost = udp.remoteIP().toString();
          pcPort = atoi(b + 5);
          udp.stop();
          Serial.printf("Tim thay may tinh: %s:%d\n", pcHost.c_str(), pcPort);
          return true;
        }
      }
      delay(10);
    }
  }
  udp.stop();
  return false;
}

bool connectServer(WiFiClient& c) {
  if (c.connect(pcHost.c_str(), pcPort, 2500)) return true;
  Serial.printf("Khong noi duoc %s:%d, dang tim may tinh trong mang...\n", pcHost.c_str(), pcPort);
  if (findServer()) return c.connect(pcHost.c_str(), pcPort, 2500);
  return false;
}

// Ghi hết n byte, chia khúc nhỏ và thử lại khi mạng bận (write một lần có thể chỉ gửi được một phần)
bool writeAll(WiFiClient& c, const uint8_t* p, size_t n) {
  uint32_t t0 = millis();
  while (n > 0) {
    size_t w = c.write(p, n > 1024 ? 1024 : n);
    if (w == 0) {
      if (!c.connected() || millis() - t0 > 8000) return false;
      delay(3);
      continue;
    }
    p += w;
    n -= w;
    t0 = millis();
  }
  return true;
}

// Gửi một lần. Trả về 1 = có phản hồi, 0 = lỗi mạng (nên thử lại), -1 = lỗi khác
int postVoiceOnce(Rec& r, JsonDocument& doc, String& err) {
  WiFiClient c;
  if (!connectServer(c)) {
    err = "Khong noi duoc may tinh. Chay nhac_server.py (ban 1/12) va kiem tra WiFi";
    return -1;
  }
  c.setNoDelay(true);
  pwrForce = PW_TX;
  c.printf("POST /voice HTTP/1.0\r\nHost: %s\r\nX-Audio: ulaw16k\r\nX-Spec: %.2f,%d,%d\r\nContent-Type: application/octet-stream\r\nContent-Length: %u\r\nConnection: close\r\n\r\n",
           pcHost.c_str(), specRatio, (int)specPeakHz, (int)specCentroidHz, (unsigned)r.bytes);
  size_t left = r.bytes;
  bool ok = true;
  for (int i = 0; ok && i < r.n; i++) {
    size_t cnt = left < (size_t)BLOCK_BYTES ? left : (size_t)BLOCK_BYTES;
    ok = writeAll(c, r.blk[i], cnt);
    left -= cnt;
  }
  if (!ok) {
    String early;  // máy tính có thể đã trả lời sớm (báo lỗi) rồi đóng kết nối
    while (c.available() && early.length() < 80) early += (char)c.read();
    int nl = early.indexOf("\r");
    if (nl > 0) early = early.substring(0, nl);
    err = "Gui am thanh that bai (" + String((unsigned)((r.bytes - left) / 1024)) + "/" + String((unsigned)(r.bytes / 1024)) + " KB, WiFi " + String(WiFi.RSSI()) +
          " dBm" + (early.length() ? ", may tinh bao: " + early : "") + ")";
    c.stop();
    return 0;
  }
  pwrForce = PW_WAIT;
  String resp;
  uint32_t t0 = millis(), lastDots = 0;
  int dots = 1;
  while (millis() - t0 < 90000 && (c.connected() || c.available())) {  // chờ tối đa 90 giây (nhận dạng + tìm + tải bài)
    while (c.available()) {
      resp += (char)c.read();
      if (resp.length() > 8000) break;
    }
    if (resp.length() > 8000) break;
    if (millis() - lastDots > 80) {
      lastDots = millis();
      drawThinking(dots++);
    }
    delay(5);
  }
  c.stop();
  int bodyAt = resp.indexOf("\r\n\r\n");
  if (!resp.startsWith("HTTP/1.") || bodyAt < 0) {
    err = "May tinh khong tra loi";
    return 0;
  }
  if (deserializeJson(doc, resp.substring(bodyAt + 4))) {
    err = "Tra loi khong doc duoc";
    return -1;
  }
  return 1;
}

// Gửi âm thanh sang máy tính, nhận lại kết quả (JSON). Thử tối đa 3 lần khi lỗi mạng.
bool sendVoice(Rec& r, JsonDocument& doc, String& err) {
  for (int attempt = 1; attempt <= 3; attempt++) {
    int res = postVoiceOnce(r, doc, err);
    if (res == 1) return true;
    Serial.printf("Gui lan %d that bai: %s\n", attempt, err.c_str());
    if (res < 0) return false;
    delay(400);
  }
  return false;
}

// Quay lại màn hình trước khi nói (máy nghe nhạc hoặc khuôn mặt)
void restoreAfterVoice(bool musicWasPlaying) {
  if (musicWasPlaying && paused && curPath.length()) {  // phát tiếp bài đang nghe dở
    mode = MODE_PLAYER;
    drawPlayer();
    pauseToggle();
  } else if (curPath.length() && (playing || paused)) {
    mode = MODE_PLAYER;
    drawPlayer();
  } else {
    uiFace(faceBeforeVoice, capBeforeVoice);
  }
}

// Báo cho trang Thông số kết quả lần ghi âm vừa rồi (kể cả khi bị loại, không gửi lên Groq).
// res: 0 = đạt, 1 = quá ngắn, 2 = quá nhỏ, 3 = quá to/gió, 4 = chỉ có tiếng ồn
void reportRecording(int peak, int ms, int res) {
  if (WiFi.status() != WL_CONNECTED) return;
  String url = "http://" + pcHost + ":" + String(pcPort) + "/rec?peak=" + String(peak) + "&dur=" + String(ms) + "&res=" + String(res);
  char b[40];
  snprintf(b, sizeof(b), "&ratio=%.2f&hz=%d&cen=%d&b=", specValid ? specRatio : 0.0f, (int)specPeakHz, (int)specCentroidHz);
  url += b;
  for (int i = 0; i < SPEC_BANDS; i++) url += String(specValid ? specBandPct[i] : 0) + (i < SPEC_BANDS - 1 ? "," : "");
  HTTPClient http;
  http.setConnectTimeout(800);
  http.setTimeout(800);
  if (http.begin(url)) {
    http.GET();
    http.end();
  }
}

// Giữ nút TALK: ghi âm -> gửi lên máy tính (Groq nhận dạng) -> làm theo lệnh / trả lời
void voiceSession() {
  ecoExit();
  lastActive = millis();
  faceBeforeVoice = face == F_LISTEN ? F_HAPPY : face;
  capBeforeVoice = caption;
  bool musicWasPlaying = playing && !paused && curPath.length() && !speaking;
  if (speaking) stopStream();
  if (musicWasPlaying) pauseToggle();  // tạm dừng nhạc để nghe rõ và để dành RAM
  releaseFaceSprites();
  drawListening();

  struct PwrGuard { ~PwrGuard() { pwrForce = 255; } } pwrGuard;  // ra khỏi hàm (mọi đường) thì trả trạng thái nguồn về tự suy ra
  Rec rec;
  int peak = 0;
  pwrForce = PW_REC;
  bool longEnough = recordWhileHeld(rec, peak);
  pwrForce = PW_WAIT;
  Serial.printf("Ghi %.1f giay, dinh=%d, kenh=%c, heap trong %u\n", rec.bytes / (float)MIC_RATE, peak, micPick ? 'B' : 'A', ESP.getFreeHeap());

  String msg = "";
  if (!longEnough) msg = "Giu nut TALK lau hon va noi";
  else if (peak < MIC_MIN_PEAK) msg = "Mic nghe qua nho. Noi to hon, gan mic hon";
  else if (peak >= MIC_CLIP_PEAK) msg = "Tieng qua lon hoac gio thoi vao mic. Noi xa mic hon";
  else if (specValid && specRatio < SPEC_MIN_RATIO) msg = "Chi nghe thay tieng on, khong thay giong noi";
  int recRes = !longEnough ? 1 : peak < MIC_MIN_PEAK ? 2 : peak >= MIC_CLIP_PEAK ? 3 : (specValid && specRatio < SPEC_MIN_RATIO) ? 4 : 0;
  reportRecording(peak, (int)(rec.bytes * 1000UL / MIC_RATE), recRes);
  if (msg.length()) {
    rec.release();
    uiFace(F_QUESTION, msg);
    delay(1800);
    restoreAfterVoice(musicWasPlaying);
    return;
  }

  drawThinking(0);
  JsonDocument doc;
  String err;
  bool ok = sendVoice(rec, doc, err);
  rec.release();
  if (!ok) {
    Serial.println(err);
    uiFace(F_SWEAT, err);
    delay(2500);
    restoreAfterVoice(musicWasPlaying);
    return;
  }

  String act = String((const char*)(doc["action"] | ""));
  String heard = String((const char*)(doc["heard"] | ""));
  Serial.println("Nghe duoc: " + heard + " -> " + act);
  if (act == "error" || act == "none" || act == "") {
    String m = String((const char*)(doc["message"] | ""));
    uiFace(act == "error" ? F_SWEAT : F_QUESTION, m.length() ? m : "Khong nghe ro, thu lai nhe");
    delay(2500);
    restoreAfterVoice(musicWasPlaying);
    return;
  }
  bool chatNoSpeech = act == "chat" && !String((const char*)(doc["speak"] | "")).length();
  if (act == "louder" || act == "quieter") {  // chỉ đổi âm lượng, rồi nghe tiếp bài đang dở
    volLevel = constrain(volLevel + (act == "louder" ? 2 : -2), 0, 10);
    out->SetGain(volGain());
    restoreAfterVoice(musicWasPlaying);
    if (mode == MODE_FACE) showVolume();
    return;
  }
  if (chatNoSpeech && musicWasPlaying) {  // trả lời không có tiếng: không cắt nhạc, câu trả lời xem trên trang web
    restoreAfterVoice(true);
    return;
  }
  applyCommand(doc.as<JsonObjectConst>());  // phát nhạc / tắt nhạc / trả lời có giọng đọc
}

void handleButtons() {
  static bool prevUp = HIGH, prevDown = HIGH, talkPending = false;
  static uint32_t lastPress = 0, talkSince = 0;
  bool talk = digitalRead(PIN_TALK), up = digitalRead(PIN_VOL_UP), down = digitalRead(PIN_VOL_DOWN);
  bool canPress = millis() - lastPress > 250;
  bool musicScreen = curPath.length() && (playing || paused);

  if (talkPending) {  // đang nghe nhạc: bấm nhanh = tạm dừng/phát tiếp, giữ lâu = nói
    if (talk == LOW && millis() - talkSince >= HOLD_MS) {
      talkPending = false;
      voiceSession();
      while (digitalRead(PIN_TALK) == LOW) delay(10);  // nếu bộ nhớ ghi đầy mà vẫn giữ nút: chờ thả, tránh bắt đầu lượt mới
      lastPress = millis();
    } else if (talk == HIGH) {
      talkPending = false;
      lastPress = millis();
      pauseToggle();
    }
    return;
  }
  if (canPress && talk == LOW) {
    if (musicScreen) {
      talkPending = true;
      talkSince = millis();
    } else {  // đang ở mặt cười: giữ nút là nói luôn
      voiceSession();
      while (digitalRead(PIN_TALK) == LOW) delay(10);
      lastPress = millis();
    }
    return;
  }
  if (canPress && prevUp == HIGH && up == LOW) {
    lastPress = millis();
    if (volLevel < 10) volLevel++;
    out->SetGain(volGain());
    showVolume();
  } else if (canPress && prevDown == HIGH && down == LOW) {
    lastPress = millis();
    if (volLevel > 0) volLevel--;
    out->SetGain(volGain());
    showVolume();
  }
  prevUp = up;
  prevDown = down;
}

// Vào WiFi và in lý do nếu thất bại
bool connectWiFi(uint32_t waitMs) {
  WiFi.disconnect(true);
  delay(200);
  WiFi.mode(WIFI_STA);
  delay(300);  // chờ bộ phát Wi-Fi khởi động xong rồi mới nối (nối ngay sau khi bật hay bị "không thấy mạng")
  WiFi.setSleep(false);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  uint32_t t0 = millis();
  bool retried = false;
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < waitMs) {
    delay(300);
    Serial.print(".");
    if (!retried && millis() - t0 > 7000 && WiFi.status() != WL_CONNECTED) {  // 7 giây chưa vào được: ra lệnh nối lại một lần
      retried = true;
      WiFi.disconnect();
      delay(100);
      WiFi.begin(WIFI_SSID, WIFI_PASS);
    }
  }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.println("\nWiFi OK: " + WiFi.localIP().toString());
    return true;
  }
  int st = WiFi.status();
  Serial.printf("\nKhong vao duoc WiFi \"%s\" (ma %d).\n", WIFI_SSID, st);
  if (st == WL_NO_SSID_AVAIL) Serial.println("  -> Khong thay mang nay. Kiem tra ten WiFi (chu hoa/thuong, dau cach) va WiFi phai la 2.4 GHz.");
  else if (st == WL_CONNECT_FAILED) Serial.println("  -> Thay mang nhung bi tu choi. Rat co the sai mat khau.");
  else Serial.println("  -> Chua vao duoc. Kiem tra mat khau, tin hieu, hoac thu khoi dong lai router.");
  return false;
}

// Liệt kê các mạng ESP32 nhìn thấy (chỉ có 2.4 GHz)
void scanReport() {
  Serial.println("Cac mang WiFi 2.4 GHz ESP32 nhin thay:");
  int n = WiFi.scanNetworks();
  if (n <= 0) Serial.println("  (khong thay mang nao)");
  for (int i = 0; i < n && i < 15; i++) {
    Serial.printf("  %d. \"%s\"  tin hieu %d dBm\n", i + 1, WiFi.SSID(i).c_str(), (int)WiFi.RSSI(i));
  }
}

// Cập nhật vạch sóng WiFi (vẽ lại thanh trên cùng nếu đổi)
// ---------- Đo pin bằng INA219 ----------
bool inaRead(uint8_t reg, int16_t& v) {
  if (i2cMx) xSemaphoreTake(i2cMx, portMAX_DELAY);
  bool ok = false;
  Wire.beginTransmission(INA_ADDR);
  Wire.write(reg);
  if (Wire.endTransmission(false) == 0 && Wire.requestFrom((int)INA_ADDR, 2) == 2) {
    uint8_t hi = Wire.read(), lo = Wire.read();
    v = (int16_t)((hi << 8) | lo);
    ok = true;
  }
  if (i2cMx) xSemaphoreGive(i2cMx);
  return ok;
}

// ---------- Đo năng lượng theo trạng thái ----------
// INA219 nằm trước mạch tăng áp nên đo đúng dòng pin cấp cho cả hệ thống (ESP32, màn hình, mic, loa, mạch tăng áp).
// Task riêng lấy mẫu 100 lần/giây và cộng dồn vào "ô" của trạng thái hiện tại. Cứ 30 giây (lúc rảnh) gửi bảng tổng sang
// máy tính (/energy) để ghi file nang_luong.csv. Số liệu cộng dồn từ lúc bật nguồn: mỗi lần thử nghiệm nên khởi động lại.
int curPwrState() {
  if (pwrForce != 255) return pwrForce;
  if (speaking) return PW_SPEAK;
  if (playing && !paused) return PW_PLAY;
  return ecoOn ? PW_ECO : PW_IDLE;
}

// Cộng một mẫu vào ô của trạng thái s; w = trọng số (1 mẫu = 10 ms; lúc ngủ mỗi mẫu đại diện cả giây nên w = 100)
void energyAdd(int s, int16_t rs, int bus, int w) {
  portENTER_CRITICAL(&pwrMux);
  PwrAcc& a = pwrAcc[s];
  a.n += w;
  a.sumRs += (int64_t)rs * w;
  a.sumBus += (int64_t)bus * w;
  if (rs > a.maxRs) a.maxRs = rs;
  portEXIT_CRITICAL(&pwrMux);
}

void energyTask(void* arg) {
  for (;;) {
    int16_t rb, rs;
    if (!pwrSleeping && inaRead(0x02, rb) && inaRead(0x01, rs)) {
      int bus = rb >> 3;
      float busV = bus * 0.004f;
      if (busV > 2.5f && busV < 5.5f) energyAdd(curPwrState(), rs, bus, 1);  // bỏ số vô lý (dây lỏng)
    }
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

void energyReport() {
  static uint32_t last = 0;
  if (!inaOk || millis() - last < 30000 || (curPwrState() != PW_IDLE && curPwrState() != PW_ECO)) return;  // chỉ gửi lúc rảnh để không lẫn vào trạng thái đang đo
  last = millis();
  static const char* NAME[PW_COUNT] = {"IDLE", "REC", "TX", "WAIT", "SPEAK", "PLAY", "ECO", "SLEEP"};
  PwrAcc s[PW_COUNT];
  portENTER_CRITICAL(&pwrMux);
  memcpy(s, pwrAcc, sizeof(s));
  portEXIT_CRITICAL(&pwrMux);

  char buf[420];
  int len = 0;
  for (int i = 0; i < PW_COUNT; i++) {
    if (s[i].n < 5) continue;
    float mA = (float)s[i].sumRs / s[i].n * 0.01f / SHUNT_OHM;
    float maxA = s[i].maxRs * 0.01f / SHUNT_OHM;
    float v = (float)s[i].sumBus / s[i].n * 0.004f + (float)s[i].sumRs / s[i].n * 0.00001f;  // điện áp pin = bus + shunt
    len += snprintf(buf + len, sizeof(buf) - len, "%s%s,%lu,%.1f,%.1f,%.2f", len ? "_" : "", NAME[i], (unsigned long)s[i].n, mA, maxA, v);
    if (len > (int)sizeof(buf) - 50) break;
  }
  if (!len) return;
  Serial.printf("NANG LUONG: %s\n", buf);
  WiFiClient c;
  if (!connectServer(c)) return;
  c.printf("GET /energy?d=%s HTTP/1.0\r\nHost: %s\r\nConnection: close\r\n\r\n", buf, pcHost.c_str());
  uint32_t t0 = millis();
  while (c.connected() && !c.available() && millis() - t0 < 800) delay(5);
  c.stop();
}

void batteryInit() {
  i2cMx = xSemaphoreCreateMutex();
  Wire.begin(PIN_SDA, PIN_SCL);
  Wire.setTimeOut(50);
  Wire.beginTransmission(INA_ADDR);
  inaOk = Wire.endTransmission() == 0;
  Serial.println(inaOk ? "INA219: tim thay, do pin" : "INA219: KHONG thay (khong hien phan tram pin)");
  if (PIN_CHG >= 0) pinMode(PIN_CHG, INPUT);
  if (inaOk) {
    // Cấu hình INA219: trung bình 128 lần chuyển đổi (68 ms mỗi kết quả), thang 32 V, +-320 mV. Dòng trung bình không đổi,
    // nhưng lúc ngủ mỗi lần đọc là trung bình của ~68 ms vừa ngủ nên không dính xung dòng của lúc ESP32 vừa thức dậy.
    Wire.beginTransmission(INA_ADDR);
    Wire.write(0x00);
    Wire.write(0x3F);
    Wire.write(0xFF);
    Wire.endTransmission();
    xTaskCreatePinnedToCore(energyTask, "nangluong", 3072, NULL, 1, NULL, 0);
  }
}

// Điện áp pin (V) -> phần trăm: bảng tra gần đúng cho pin Li-ion 18650 khi xả nhẹ
int batteryPercent(float v) {
  static const float V[] = {4.15f, 4.05f, 3.95f, 3.87f, 3.80f, 3.72f, 3.65f, 3.55f, 3.40f, 3.30f};
  static const int P[] = {100, 88, 75, 62, 50, 37, 25, 14, 5, 0};
  if (v >= V[0]) return 100;
  for (int i = 1; i < 10; i++) {
    if (v >= V[i]) return P[i] + (int)lroundf((P[i - 1] - P[i]) * (v - V[i]) / (V[i - 1] - V[i]));
  }
  return 0;
}

// Gọi liên tục từ loop(): cứ nửa giây đo một lần, làm mượt rồi cập nhật màn hình khi số đổi
void batteryTick() {
  static uint32_t last = 0, lastLog = 0;
  static float vs = 0;
  static int fails = 0;
  uint32_t now = millis();
  if (!inaOk || now - last < 500) return;
  last = now;

  int16_t rb, rs;
  if (!inaRead(0x02, rb) || !inaRead(0x01, rs)) {
    if (++fails >= 8 && batPct >= 0) {  // mất tín hiệu INA219: ẩn phần trăm
      batPct = -1;
      if (mode == MODE_PLAYER) drawTopBar();
      else if (mode == MODE_FACE) tft.fillRect(84, 0, 72, 14, COL_BLUE);
    }
    return;
  }
  fails = 0;
  float busV = (rb >> 3) * 0.004f;
  float shuntMv = rs * 0.01f;
  float mA = shuntMv / SHUNT_OHM;
  float v = busV + shuntMv / 1000.0f + (mA / 1000.0f) * BAT_RINT;  // điện áp pin lúc nghỉ (đã bù sụt áp khi có tải)
  if (busV < 2.5f || busV > 5.5f) return;                          // số vô lý (dây chưa nối tốt): bỏ qua
  vs = (vs == 0) ? v : vs + 0.1f * (v - vs);
  telV = vs;
  telmA = mA;

  bool chg = PIN_CHG >= 0 && digitalRead(PIN_CHG) == HIGH;
  int pct = batteryPercent(vs);
  int shown = batPct;
  if (shown < 0 || pct > shown + 3 || chg) shown = pct;  // lần đầu, hoặc pin đầy lên (sạc), thì lấy ngay
  else if (pct < shown) shown = pct;                     // khi xả chỉ cho tụt, không nhảy lên xuống
  if (shown != batPct || chg != batCharging) {
    batPct = shown;
    batCharging = chg;
    if (mode == MODE_PLAYER) drawTopBar();
    else if (mode == MODE_FACE) drawBatteryFace();
  }
  if (now - lastLog > 10000) {
    lastLog = now;
    Serial.printf("Pin: %.2f V (%d%%), dong %.0f mA\n", vs, batPct, mA);
  }
}

// ---------- Tiết kiệm điện ----------
void ecoEnter() {
  if (ecoOn) return;
  WiFi.setSleep(true);  // Wi-Fi modem-sleep: tắt sóng vô tuyến giữa các gói beacon
  setCpuFrequencyMhz(80);
  ecoOn = true;
  Serial.println("Che do tiet kiem: CPU 80 MHz, WiFi modem-sleep");
}

void ecoExit() {
  if (!ecoOn) return;
  setCpuFrequencyMhz(240);
  WiFi.setSleep(false);
  ecoOn = false;
  Serial.println("Che do day du: CPU 240 MHz");
}

// Light-sleep: tắt Wi-Fi và mic, CPU dừng hẳn, cứ 1 giây thức dậy đo dòng một lần. Bấm nút thì thức dậy và nối lại Wi-Fi.
void sleepNow() {
  Serial.println("Vao light-sleep. Bam nut de danh thuc");
  uiFace(F_SLEEPY, "Dang ngu. Bam nut de danh thuc");
  delay(400);
  while (digitalRead(PIN_TALK) == LOW || digitalRead(PIN_VOL_UP) == LOW || digitalRead(PIN_VOL_DOWN) == LOW) delay(10);  // chờ thả hết nút
  pwrForce = PW_SLEEP;
  pwrSleeping = true;
  WiFi.disconnect(true);
  WiFi.mode(WIFI_OFF);
  i2s_driver_uninstall(I2S_NUM_0);  // dừng xung nhịp cấp cho mic
  micOn = false;
  const int btn[3] = {PIN_TALK, PIN_VOL_UP, PIN_VOL_DOWN};
  for (int i = 0; i < 3; i++) gpio_wakeup_enable((gpio_num_t)btn[i], GPIO_INTR_LOW_LEVEL);
  esp_sleep_enable_gpio_wakeup();
  esp_sleep_enable_timer_wakeup(1000000ULL);
  Serial.flush();
  uint32_t prev = millis();
  for (;;) {
    esp_light_sleep_start();
    if (esp_sleep_get_wakeup_cause() == ESP_SLEEP_WAKEUP_GPIO) break;
    int16_t rb, rs;
    if (inaOk && inaRead(0x02, rb) && inaRead(0x01, rs)) {
      uint32_t now = millis();
      int w = (int)((now - prev) / 10);  // số mẫu 10 ms mà lần đo này đại diện
      if (w > 0 && (rb >> 3) * 0.004f > 2.5f) energyAdd(PW_SLEEP, rs, rb >> 3, w);
    }
    prev = millis();
  }
  for (int i = 0; i < 3; i++) gpio_wakeup_disable((gpio_num_t)btn[i]);
  setCpuFrequencyMhz(240);
  ecoOn = false;
  pwrSleeping = false;
  pwrForce = 255;
  micInit();  // bật lại mic sớm: INMP441 cần ~3 giây để ổn định, trùng với lúc nối Wi-Fi
  uiFace(F_BUBBLE, "Dang thuc day, noi lai WiFi...");
  while (digitalRead(PIN_TALK) == LOW || digitalRead(PIN_VOL_UP) == LOW || digitalRead(PIN_VOL_DOWN) == LOW) delay(10);
  for (int attempt = 0; attempt < 3 && WiFi.status() != WL_CONNECTED; attempt++) connectWiFi(14000);  // thử tối đa 3 lần
  updateWifiInfo();
  if (WiFi.status() == WL_CONNECTED) uiFace(F_HAPPY, "Go ten bai hat tai http://" + pcHost + ":" + String(pcPort));
  else uiFace(F_CRY, "Chua vao duoc WiFi. Se tu thu lai");
  lastActive = millis();
  Serial.println("Da thuc day");
}

// Gọi mỗi vòng loop(): bận thì ở chế độ đầy đủ; rảnh lâu thì tiết kiệm; rảnh rất lâu thì ngủ
void powerTick() {
  uint32_t now = millis();
  bool busy = playing || speaking || answering || (curPath.length() && paused) || pwrForce != 255 || !appReady || WiFi.status() != WL_CONNECTED ||
              digitalRead(PIN_TALK) == LOW || digitalRead(PIN_VOL_UP) == LOW || digitalRead(PIN_VOL_DOWN) == LOW;
  if (busy) {
    lastActive = now;
    ecoExit();
    return;
  }
  if (!ecoOn && now - lastActive > ECO_AFTER_MS) ecoEnter();
  if (ecoOn && now - lastActive > SLEEP_AFTER_MS) sleepNow();
}

void updateWifiInfo() {
  int bars = 0;
  if (WiFi.status() == WL_CONNECTED) {
    int rssi = WiFi.RSSI();
    bars = rssi > -60 ? 4 : rssi > -70 ? 3 : rssi > -80 ? 2 : 1;
  }
  String label = String(WIFI_SSID);
  if (bars != wifiBarsNow || label != wifiLabel) {
    wifiBarsNow = bars;
    wifiLabel = label;
    if (mode == MODE_PLAYER) drawTopBar();
  }
}

void startApp() {
#if BAT_DO_AMPLI
  out = new MeterI2S(1);  // I2S1, có đo mẫu trước và sau gain (xem MeterI2S)
#else
  out = new AudioOutputI2S(1);  // bản gốc, không đo
#endif
  out->SetPinout(PIN_BCLK, PIN_LRC, PIN_DIN);
  out->SetGain(volGain());
  updateWifiInfo();
  uiFace(F_HAPPY, "Go ten bai hat tai http://" + pcHost + ":" + String(pcPort));
  appReady = true;
  Serial.println("San sang. Mo trinh duyet tren may tinh: http://localhost:" + String(pcPort) + "/");
}

// Chẩn đoán reset: in ra lý do lần khởi động này (brownout = sụt nguồn, panic = lỗi code, task_wdt = treo)
RTC_DATA_ATTR uint32_t bootCount = 0;
void printResetReason() {
  esp_reset_reason_t r = esp_reset_reason();
  const char* s = "khac";
  switch (r) {
    case ESP_RST_POWERON: s = "POWERON (cap nguon / bam EN)"; break;
    case ESP_RST_EXT: s = "EXT (chan EN)"; break;
    case ESP_RST_SW: s = "SW (ESP.restart)"; break;
    case ESP_RST_PANIC: s = "PANIC (loi code: tran stack, con tro null, het RAM...)"; break;
    case ESP_RST_INT_WDT: s = "INT_WDT (treo ngat)"; break;
    case ESP_RST_TASK_WDT: s = "TASK_WDT (mot tac vu treo qua lau)"; break;
    case ESP_RST_WDT: s = "WDT"; break;
    case ESP_RST_DEEPSLEEP: s = "DEEPSLEEP"; break;
    case ESP_RST_BROWNOUT: s = "BROWNOUT (SUT NGUON)"; break;
    default: break;
  }
  bootCount++;
  Serial.printf("\n>>> LY DO RESET: %s | lan khoi dong (giu qua reset mem): %u\n", s, (unsigned)bootCount);
}

void setup() {
  Serial.begin(115200);
  delay(300);
  printResetReason();
  Serial.println("\n=== NHAC AI - ban 1/12-e: FFT, tiet kiem dien ===");
  pinMode(PIN_TALK, INPUT_PULLUP);
  pinMode(PIN_VOL_UP, INPUT_PULLUP);
  pinMode(PIN_VOL_DOWN, INPUT_PULLUP);
#if BAT_TASK_NUT
  xTaskCreatePinnedToCore(buttonTask, "nutbam", 4096, NULL, 1, NULL, 0);  // đọc 3 nút 1 000 lần/giây, lọc chống dội
#endif

  batteryInit();
  micInit();  // bật mic sớm: INMP441 cần ~3 giây mới ổn định
  tft.init();
  tft.setRotation(0);
  uiFace(F_BUBBLE, "Dang ket noi WiFi...");

  if (connectWiFi(20000)) {
    startApp();
  } else {
    scanReport();
    uiFace(F_CRY, "Khong vao duoc WiFi. Xem Serial Monitor. Se tu thu lai");
  }
}

void loop() {
  batteryTick();
  if (!appReady) {  // chưa vào được WiFi: cứ 20 giây thử lại
    static uint32_t lastTry = 0;
    if (millis() - lastTry > 20000) {
      lastTry = millis();
      uiFace(F_BUBBLE, "Dang thu lai WiFi...");
      if (connectWiFi(15000)) startApp();
      else uiFace(F_CRY, "Khong vao duoc WiFi. Xem Serial Monitor. Se tu thu lai");
    }
    faceTick();
    return;
  }
  if (WiFi.status() != WL_CONNECTED) return;
  powerTick();
  handleButtons();
  energyReport();

  if (millis() - lastPoll > (ecoOn ? 3000UL : 1500UL)) {
    lastPoll = millis();
    pollPC();
  }

  if (mp3 && mp3->isRunning()) {
    bool alive = mp3->loop();
    if (!alive && speaking) {  // đọc xong câu trả lời
      stopStream();
      Serial.println("Noi xong.");
    } else if (!alive) {
      Serial.printf("MP3 dung sau %lu ms, da doc %lu byte, heap trong %u\n", (unsigned long)(millis() - startedAt),
                    file ? (unsigned long)file->getPos() : 0UL, ESP.getFreeHeap());
      uint32_t consumed = basePos + (file ? file->getPos() : 0);
      uint32_t thisRun = file ? file->getPos() : 0;
      mp3->stop();
      playing = false;
      // Bài ~128 kbps = 16000 byte/giây. Dừng khi chưa tới ~94% độ dài thì coi là bị đứt giữa chừng
      bool premature = (durationSec == 0) || (consumed < (uint32_t)durationSec * 15000UL);
      if (thisRun < 20000 && resumeTries == 0 && millis() - startedAt < 8000) {  // chưa phát được gì: lỗi thật
        Serial.println("Luong nhac dung qua som.");
        songOk = false;
        curPath = "";
        stopStream();
        uiFace(F_SWEAT, "Luong nhac dung qua som. Hay thu lai");
      } else if (premature && resumeTries < 30) {  // bị đứt: nối lại đúng chỗ đang nghe
        resumeTries++;
        basePos = consumed;
        Serial.printf("Dut giua chung, noi lai lan %d tai byte %lu\n", resumeTries, (unsigned long)basePos);
        if (startStream(streamUrl(curPath, basePos), 1000)) playing = true;
      } else {
        Serial.println("Het bai.");
        curPath = "";
        stopStream();
        uiFace(F_LOVE, "Het bai. Go bai khac tai http://" + pcHost + ":" + String(pcPort));
      }
    }
    if (playing && mode == MODE_PLAYER && millis() - lastTick > 1000) {
      lastTick = millis();
      drawProgress();
    }
  }
  if (playing && mode == MODE_PLAYER && millis() - lastSpin > 90) {  // đĩa xoay
    lastSpin = millis();
    spinStep();
  }
  if (millis() - lastWifiCheck > 4000) {
    lastWifiCheck = millis();
    updateWifiInfo();
  }
  // Nhật ký sức khỏe khi đang phát: dòng cuối cùng trước lúc reset cho biết nguồn hay RAM là thủ phạm
  static uint32_t lastHealth = 0;
  if (mp3 && mp3->isRunning() && millis() - lastHealth > 2000) {
    lastHealth = millis();
    Serial.printf("[suc khoe] pin %.2f V, %.0f mA | RAM trong %u, thap nhat tung co %u, khoi lon nhat %u | vol %d\n", telV, telmA,
                  (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMinFreeHeap(), (unsigned)ESP.getMaxAllocHeap(), volLevel);
  }
  faceTick();
}
