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
#include <WiFi.h>
#include "AudioFileSourceBuffer.h"
#include "AudioFileSourceICYStream.h"
#include "AudioGeneratorMP3.h"
#include "AudioOutputI2S.h"

// ====== SỬA CÁC DÒNG NÀY ======
const char* WIFI_SSID = "TEN_WIFI_CUA_BAN";   // WiFi 2.4 GHz
const char* WIFI_PASS = "MAT_KHAU_WIFI";
const char* PC_HOST = "192.168.1.7";           // địa chỉ IP máy tính in ra khi chạy nhac_server.py
const int PC_PORT = 8000;
// ==============================

// Chân loa MAX98357A và nút (giống các bước trước)
const int PIN_BCLK = 26, PIN_LRC = 27, PIN_DIN = 4;
const int PIN_TALK = 13, PIN_VOL_UP = 16, PIN_VOL_DOWN = 17;

// ==== TYPES BEGIN ====
// Kiểu dữ liệu phải khai báo trước mọi hàm (Arduino tự thêm khai báo hàm lên đầu file)
enum Face { F_HAPPY, F_LOVE, F_CRY, F_SWEAT, F_QUESTION, F_SPARKLE, F_SLEEPY, F_BUBBLE };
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

// ==== UI BEGIN ====
// Bộ đệm vẽ nhỏ (sprite) cho các phần chuyển động của khuôn mặt: vẽ xong mới đẩy lên màn hình nên không bị nháy
TFT_eSprite spEyeL = TFT_eSprite(&tft);
TFT_eSprite spEyeR = TFT_eSprite(&tft);
TFT_eSprite spMouth = TFT_eSprite(&tft);
TFT_eSprite spExtra = TFT_eSprite(&tft);
bool okEyeL = false, okEyeR = false, okMouth = false, okExtra = false;

Mode mode = MODE_FACE;
Face face = F_HAPPY;
String caption = "";       // dòng chữ nhỏ dưới khuôn mặt
String tempCaption = "";   // thông báo tạm (ví dụ âm lượng)
uint32_t tempUntil = 0;
uint32_t nextBlinkAt = 0, nextFaceAt = 0, lastAnim = 0;
int wifiBarsNow = 0;       // 0..4, cập nhật từ vòng lặp chính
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

bool hasExtras(Face f) { return f != F_HAPPY && f != F_CRY; }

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
    int ry = 15 + (int)lroundf(3.0f * sinf(3.2f * t));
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
  if (now >= nextFaceAt) {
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
  tft.drawString(fitLine(wifiBarsNow ? wifiLabel : String("Mat WiFi"), 2, 110), 32 + (wifiBarsNow ? 0 : 12), 3, 2);
  // loa nhỏ + số âm lượng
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
}

bool startStream(const String& url, uint32_t prefillMs) {
  stopStream();
  Serial.println("Phat: " + url);
  file = new AudioFileSourceICYStream(url.c_str());
  buff = new AudioFileSourceBuffer(file, 65536);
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

String streamUrl(const String& path, uint32_t pos) {
  String u = "http://" + String(PC_HOST) + ":" + String(PC_PORT) + path;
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

void applyCommand(JsonObjectConst c) {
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
  } else if (action == "stop") {
    stopStream();
    paused = false;
    curPath = "";
    uiFace(F_SLEEPY, "Da tat nhac. Go bai khac tai http://" + String(PC_HOST) + ":" + String(PC_PORT));
  } else if (action == "louder" || action == "quieter") {
    volLevel = constrain(volLevel + (action == "louder" ? 2 : -2), 0, 10);
    out->SetGain(volGain());
    showVolume();
  }
}

// Hỏi máy tính xem có lệnh mới không
void pollPC() {
  HTTPClient http;
  http.setConnectTimeout(1500);
  http.setTimeout(2500);
  String url = "http://" + String(PC_HOST) + ":" + String(PC_PORT) + "/poll?since=" + String(lastSeq);
  if (!http.begin(url)) return;
  int code = http.GET();
  if (code != 200) {
    http.end();
    return;
  }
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
void handleButtons() {
  static bool prevTalk = HIGH, prevUp = HIGH, prevDown = HIGH;
  static uint32_t lastPress = 0;
  bool talk = digitalRead(PIN_TALK), up = digitalRead(PIN_VOL_UP), down = digitalRead(PIN_VOL_DOWN);
  bool canPress = millis() - lastPress > 250;
  if (canPress && prevTalk == HIGH && talk == LOW) {
    lastPress = millis();
    pauseToggle();
  } else if (canPress && prevUp == HIGH && up == LOW) {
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
  prevTalk = talk;
  prevUp = up;
  prevDown = down;
}

// Vào WiFi và in lý do nếu thất bại
bool connectWiFi(uint32_t waitMs) {
  WiFi.disconnect(true);
  delay(200);
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < waitMs) {
    delay(300);
    Serial.print(".");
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
  out = new AudioOutputI2S(1);  // I2S1
  out->SetPinout(PIN_BCLK, PIN_LRC, PIN_DIN);
  out->SetGain(volGain());
  updateWifiInfo();
  uiFace(F_HAPPY, "Go ten bai hat tai http://" + String(PC_HOST) + ":" + String(PC_PORT));
  appReady = true;
  Serial.println("San sang. Mo trinh duyet tren may tinh: http://localhost:" + String(PC_PORT) + "/");
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println("\n=== NHAC AI (go chu tren may tinh) ===");
  pinMode(PIN_TALK, INPUT_PULLUP);
  pinMode(PIN_VOL_UP, INPUT_PULLUP);
  pinMode(PIN_VOL_DOWN, INPUT_PULLUP);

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
  handleButtons();

  if (millis() - lastPoll > 1500) {
    lastPoll = millis();
    pollPC();
  }

  if (mp3 && mp3->isRunning()) {
    if (!mp3->loop()) {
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
        uiFace(F_LOVE, "Het bai. Go bai khac tai http://" + String(PC_HOST) + ":" + String(PC_PORT));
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
  faceTick();
}
