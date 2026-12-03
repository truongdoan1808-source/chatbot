Chatbot loa AI trên ESP32

Một chiếc loa nhỏ dùng ESP32 có khuôn mặt biểu cảm trên màn hình LCD. Bạn nói vào mic (giữ nút TALK) hoặc gõ chữ trên trang web, rồi:

Nói "mở / bật / phát bài ...": tìm bài trên YouTube và phát qua loa, màn hình hiện đĩa than xoay (giống Spotify).
Hỏi bất cứ điều gì khác: AI trả lời bằng giọng nói tiếng Việt qua loa, khuôn mặt đổi biểu cảm theo nội dung câu trả lời.
Hiện phần trăm pin trên màn hình khi chạy bằng pin 18650.

Phần "bộ não" (nhận dạng giọng nói, hiểu lệnh, trả lời, tìm nhạc, tạo giọng đọc) chạy trên máy tính của bạn bằng nhac_server.py. ESP32 chỉ lo thu âm, phát âm thanh và vẽ màn hình.

Cách hoạt động
 ┌───────────────┐   WiFi    ┌──────────────────────────┐        ┌──────────────┐
 │    ESP32      │ ────────► │  nhac_server.py (PC)     │ ─────► │  Groq API    │
 │ mic, loa, LCD │ ◄──────── │  Python, yt-dlp, ffmpeg  │ ◄───── │  (Whisper +  │
 └───────────────┘  âm thanh └──────────────────────────┘        │   gpt-oss)   │
                                      │                           └──────────────┘
                                      ▼
                                  YouTube
Giữ nút TALK, nói, rồi thả. ESP32 nén âm thanh (u-law 8 bit) và gửi lên máy tính.
Máy tính nhận dạng giọng nói bằng Groq Whisper, rồi dùng mô hình chat của Groq để hiểu bạn muốn gì.
Câu có từ khóa nhạc (mở, bật, phát, nghe, hát, nhạc, bài hát...) thì máy tính tìm bài bằng yt-dlp, đổi sang MP3 bằng ffmpeg và phát luồng cho ESP32.
Các câu khác thì trả lời bằng chữ và đọc thành tiếng (edge-tts), kèm biểu cảm khuôn mặt.
ESP32 gửi hỏi máy tính mỗi 1,5 giây để nhận lệnh gõ từ trang web.
Nếu địa chỉ IP máy tính đổi, ESP32 tự tìm lại máy tính trong mạng (UDP cổng 8001).
Phần cứng
Linh kiện	Ghi chú
ESP32 DevKit V1 (30 chân)	
Màn hình LCD SPI 2,4" 240x320, chip ST7789	Không phải ILI9341
Loa + mạch khuếch đại MAX98357A (I2S)	
Mic INMP441 (I2S)	
3 nút bấm	TALK, VOL+, VOL−
(Tùy chọn, chạy bằng pin) pin 18650, mạch sạc TP4056 (USB-C, có bảo vệ), mạch tăng áp MT3608, cảm biến INA219	Xem mục "Chạy bằng pin"
Bảng chân
Thiết bị	Chân thiết bị	GPIO ESP32
Màn hình ST7789	MOSI / SCLK / CS / DC / RST	23 / 18 / 5 / 21 / 22
	LED (đèn nền)	3V3
Loa MAX98357A	BCLK / LRC / DIN	26 / 27 / 4
Mic INMP441	SCK / WS / SD	32 / 25 / 33
	L/R	nối chắc vào GND (hoặc 3V3)
Nút TALK	một chân nối GND	13
Nút VOL+	một chân nối GND	16
Nút VOL−	một chân nối GND	17
INA219 (đo pin)	SDA / SCL	19 / 14

Cấp nguồn 3V3 cho mic và INA219. Đừng dùng GPIO21/22 cho I2C vì màn hình đã dùng làm DC và RST.

Chạy bằng pin (tùy chọn)
USB-C ─► TP4056 ──B+/B-──► Pin 18650
         OUT+ ─► INA219 VIN+ ... VIN- ─► MT3608 VIN+
         OUT- ───────────────────────► MT3608 VIN-
MT3608 VOUT (chỉnh đúng 5,0 V) ─► chân VIN của ESP32 và nguồn của MAX98357A
Cực âm của mạch pin phải nối chung với GND của ESP32 (INA219 cần mốc chung này)
Vặn MT3608 ra đúng 5,0 V (đo bằng đồng hồ) trước khi nối với ESP32.
INA219 chỉ xen vào dây dương, nằm giữa TP4056 và MT3608.
Chọn TP4056 loại có mạch bảo vệ (4 chỗ hàn OUT+ B+ B- OUT- cạnh phải).
Đừng cắm cáp USB nạp code cùng lúc với nguồn từ MT3608.
Phần trăm pin được tính từ điện áp pin (có bù sụt áp khi loa kêu). Số này chỉ là ước lượng.
Muốn hiện biểu tượng đang sạc: nối 5 V của cổng USB-C TP4056 qua cầu chia áp (10 kΩ và 15 kΩ) vào GPIO34, rồi đặt PIN_CHG = 34 trong nhac_pc.ino.
Cài đặt phần mềm
1. Máy tính (Windows/macOS/Linux)

Cần cài:

Python 3.8+
ffmpeg (phải gõ được lệnh ffmpeg trong cửa sổ lệnh)
yt-dlp: pip install -U yt-dlp
edge-tts (giọng đọc tiếng Việt, nên cài): pip install edge-tts
Khóa Groq API (miễn phí tại https://console.groq.com)

Đặt khóa Groq theo một trong hai cách (khóa không được đưa lên GitHub):

Tạo file groq_key.txt cạnh nhac_server.py, bên trong chỉ có khóa; hoặc
Đặt biến môi trường GROQ_API_KEY.

Chạy máy chủ:

python nhac_server.py

Nếu đường dẫn có dấu cách hoặc dấu ngoặc thì để trong dấu nháy kép, ví dụ python "D:\a\nhac_server (5).py".

Khi chạy, cửa sổ in ra địa chỉ IP máy tính và dòng Khoa Groq: da doc duoc. Lần đầu Windows có thể hỏi quyền tường lửa: chọn cho phép mạng riêng. Nếu ESP32 không nối được, mở PowerShell bằng quyền Administrator và chạy:

New-NetFirewallRule -DisplayName "nhac_server TCP" -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow -Profile Any
New-NetFirewallRule -DisplayName "nhac_server UDP" -Direction Inbound -Protocol UDP -LocalPort 8001 -Action Allow -Profile Any
2. ESP32 (Arduino IDE 2.x)
Board: ESP32 Dev Module, gói esp32 by Espressif phiên bản 2.0.17.
Thư viện:
ESP8266Audio 1.9.7
TFT_eSPI
ArduinoJson 7.x
Cấu hình TFT_eSPI: sửa User_Setup.h trong thư viện (hoặc dùng file cấu hình của bạn) với nội dung chính:
cpp
#define ST7789_DRIVER
#define TFT_WIDTH  240
#define TFT_HEIGHT 320
#define TFT_RGB_ORDER TFT_BGR
#define TFT_INVERSION_OFF
#define TFT_MISO -1
#define TFT_MOSI 23
#define TFT_SCLK 18
#define TFT_CS    5
#define TFT_DC   21
#define TFT_RST  22
#define LOAD_GLCD
#define LOAD_FONT2
#define LOAD_FONT4
#define SPI_FREQUENCY 20000000

Nếu hai màu đỏ và xanh bị đổi chỗ thì đổi TFT_BGR thành TFT_RGB.

Mở nhac_pc.ino, sửa vài dòng đầu:
cpp
const char* WIFI_SSID = "TEN_WIFI_CUA_BAN";   // WiFi 2,4 GHz
const char* WIFI_PASS = "MAT_KHAU_WIFI";
const char* PC_HOST   = "192.168.1.x";         // IP máy tính (sai cũng không sao, ESP32 tự tìm lại)
Bấm Upload, mở Serial Monitor (115200) để xem trạng thái.

Chỉ dùng WiFi 2,4 GHz. Máy tính và ESP32 phải ở cùng một mạng.

Cách dùng

Nút bấm

Nút	Màn hình khuôn mặt	Màn hình phát nhạc
TALK	giữ để nói, thả để gửi	bấm nhanh: tạm dừng/phát tiếp; giữ hơn 0,45 giây: nói
VOL+ / VOL−	tăng / giảm âm lượng	tăng / giảm âm lượng

Nói cách mic khoảng 10–20 cm. Khi nghe, mặt chuyển sang biểu cảm "đang nghe" với các vạch sóng âm hai bên; sau khi thả nút, mặt "suy nghĩ" trong lúc xử lý.

Ví dụ câu nói

"Mở bài Có chàng trai viết lên cây", "Bật nhạc Sơn Tùng"
"Tắt nhạc", "To lên", "Nhỏ lại"
"Hôm nay ăn gì?", "Kể một chuyện cười" (câu không có từ khóa nhạc sẽ được trả lời, không mở nhạc)

Trang web: mở http://localhost:8000/ trên máy tính (hoặc http://<IP máy tính>:8000/ trên điện thoại) để gõ lệnh, xem lịch sử, đổi giao diện sáng/tối. Nút mic trên trang dùng nhận dạng giọng nói của trình duyệt, chỉ chạy trên Chrome/Edge qua localhost.

API của máy chủ
Đường dẫn	Chức năng
GET /	trang web điều khiển
GET /say?q=...	gửi lệnh gõ
GET /poll?since=N	ESP32 hỏi lệnh mới
GET /search?q=...	tìm bài, trả JSON
GET /play?q=...	tìm và phát luôn (thử bằng trình duyệt)
GET /play/<id>.mp3[?pos=N]	luồng MP3 cho ESP32
POST /voice	nhận âm thanh từ mic, nhận dạng, thực hiện lệnh
POST /transcribe	chỉ nhận dạng thành chữ (để thử mic)
GET /tts/<id>.mp3	giọng đọc câu trả lời
Tinh chỉnh thường dùng

Trong nhac_server.py:

PORT = 8000
TTS_VOICE = "vi-VN-NamMinhNeural" (giọng nữ: vi-VN-HoaiMyNeural)
VOICE_GAIN, VOICE_PITCH: độ to và độ cao của giọng đọc
STT_MODEL, CHAT_MODEL: tên mô hình Groq (đổi nếu Groq đổi tên)

Trong nhac_pc.ino:

MIC_SHIFT = 16: độ nhạy mic. Hạ xuống 15 nếu mic quá nhỏ; tăng 17 nếu bị méo.
BAT_RINT: điện trở trong ước tính của pin, dùng để bù sụt áp.
Xử lý sự cố
Hiện tượng	Cách xử lý
Gui am thanh that bai, Khong noi duoc may tinh	Server chưa chạy hoặc bản cũ (phải là bản có chữ "ban 1/12"); tường lửa chặn (xem lệnh PowerShell ở trên); IP máy tính khác PC_HOST
Mic thu nhỏ hoặc lúc có lúc không	Nối chân L/R của mic chắc vào GND; dây ngắn; gắn tụ 100 nF và 10 µF giữa VDD và GND ngay sát mic; nói cách 10–20 cm; xem dòng dinh= trên Serial (32768 là bị méo, dưới 150 là quá nhỏ)
Chữ nhận dạng vô nghĩa ("Hãy subscribe cho kênh...")	Âm thanh quá nhỏ hoặc nhiễu: nói to rõ hơn, gần hơn một chút
Màn hình trắng	Kiểm tra User_Setup.h (chân và chip ST7789); chân I2C của INA219 không được trùng chân màn hình
Không lấy được nhạc	pip install -U yt-dlp, kiểm tra ffmpeg
Lỗi biên dịch 0xc0000142 trên Windows	Khởi động lại máy, thêm thư mục Arduino vào danh sách loại trừ của phần mềm diệt virus, xóa thư mục tạm, cài lại gói esp32
Không thấy phần trăm pin	Serial phải in INA219: tim thay; nếu không thì kiểm tra dây SDA (GPIO19), SCL (GPIO14), VCC (3V3), GND chung
Số đo pin nhảy lung tung	Thiếu dây GND chung giữa mạch pin và ESP32
Đĩa phát nhạc đứng giữa chừng	WiFi yếu (dưới -75 dBm): đặt gần router hơn
Cấu trúc thư mục
nhac_server.py   máy chủ chạy trên máy tính
nhac_pc.ino      chương trình cho ESP32
README.md
.gitignore
Lưu ý
Không đưa khóa Groq lên GitHub. File groq_key.txt đã nằm trong .gitignore. Nếu từng lỡ đưa lên, hãy xóa khóa cũ trên Groq và tạo khóa mới.
Dự án dùng cho mục đích cá nhân, trong mạng WiFi nhà bạn. Hãy tuân thủ điều khoản sử dụng của YouTube và các dịch vụ bạn gọi.
Giọng nói được gửi lên Groq để nhận dạng và trả lời, nên cần có kết nối Internet.
Phần trăm pin chỉ là ước lượng từ điện áp.
