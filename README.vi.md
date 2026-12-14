# PRO-IDS
### Hệ thống phát hiện xâm nhập với cơ chế chuyển tải thích ứng Edge–Cloud

[English](README.md) | **Tiếng Việt**

---

PRO-IDS là hệ thống phát hiện xâm nhập phân tán (Intrusion Detection System – IDS), được phát triển nhằm nghiên cứu cơ chế chuyển tải thích ứng (Adaptive Offloading) giữa môi trường Edge và Cloud.

Hệ thống kết hợp mô hình mạng nơ-ron lượng tử hóa, dự đoán rủi ro phân loại, dự đoán độ trễ và cơ chế ra quyết định dựa trên chi phí dưới các ràng buộc về thời hạn xử lý.

Repository này chứa mã nguồn triển khai, các mô hình suy luận, thành phần testbed mạng và cấu hình vận hành hệ thống.

## Mục lục

- [1. Kiến trúc hệ thống](#1-kiến-trúc-hệ-thống)
- [2. Cấu trúc thư mục](#2-cấu-trúc-thư-mục)
- [3. Các module hệ thống](#3-các-module-hệ-thống)
- [4. Mô hình học máy](#4-mô-hình-học-máy)
- [5. Môi trường thực nghiệm](#5-môi-trường-thực-nghiệm)
- [6. Hướng dẫn cài đặt](#6-hướng-dẫn-cài-đặt)
- [7. Hướng dẫn vận hành](#7-hướng-dẫn-vận-hành)
- [8. Danh sách câu lệnh](#8-danh-sách-câu-lệnh)
- [9. Bộ dữ liệu](#9-bộ-dữ-liệu)
- [10. Cấu hình](#10-cấu-hình)
- [11. Kết quả vận hành](#11-kết-quả-vận-hành)
- [12. Hạn chế hiện tại](#12-hạn-chế-hiện-tại)
- [13. Xử lý lỗi thường gặp](#13-xử-lý-lỗi-thường-gặp)

## 1. Kiến trúc hệ thống

```mermaid
flowchart TD
    A[Dữ liệu PCAP] --> B[Traffic Generator]
    B --> C[Network Namespace và Veth]
    C --> D[CICFlowMeter LiveCapture]
    D --> E[M1 - Xử lý Flow]
    E --> F[M3 - Dự đoán]
    M[M2 - Giám sát hệ thống] --> F
    F --> G[M4 - Ra quyết định]
    G --> H[Xử lý tại Edge]
    G --> I[Chuyển tải lên Cloud]
    G --> J[Từ chối]
    H --> K[M5 - Edge INT7]
    I --> L[M5 - Cloud Inference]
    K --> N[Kết quả xử lý]
    L --> N
```

### Cấu trúc mạng

```mermaid
flowchart TD
    A[Traffic Generator - gen] --> B[v-gen]
    B --> C[v-ein]
    C --> D[Edge VM - 10.10.0.1]
    D <-->|TCP 5050| E[Cloud VM - 10.10.0.2]
```

Lưu lượng mạng được phát lại bằng tcpreplay trong Linux Network Namespace độc lập.

CICFlowMeter bắt các packet tại interface v-ein, tổng hợp thành flow, trích xuất đặc trưng và truyền dữ liệu trực tiếp vào pipeline Python.

## 2. Cấu trúc thư mục

| Thư mục | Chức năng |
|---|---|
| EDGE/2017v2 | Pipeline xử lý tại Edge |
| EDGE/tools/CICFlowMeter | Mã nguồn Java trích xuất flow đã chỉnh sửa |
| EDGE/FeatureAdapter | Ánh xạ và kiểm tra đặc trưng |
| EDGE/cloud_stress_test | Kiểm thử giao tiếp Cloud |
| EDGE/diagnostics | Công cụ chẩn đoán bắt packet |
| EDGE/scripts | Script vận hành Edge |
| EDGE/environment | Thông tin môi trường Edge |
| CLOUD/2017v2 | Mã nguồn triển khai Cloud |
| CLOUD/models | Mô hình suy luận Cloud |
| CLOUD/scripts | Script vận hành Cloud |
| CLOUD/environment | Thông tin môi trường Cloud |
| PREPROCESSING | Bộ chuẩn hóa StandardScaler |
| TESTBED | Hạ tầng tạo lưu lượng mạng |
| DOCUMENTATION | Danh sách checksum kiểm tra tính toàn vẹn |

## 3. Các module hệ thống

### M1 – Tiếp nhận và xử lý Flow

- Tiếp nhận flow trực tiếp qua stdin.
- Biểu diễn dữ liệu bằng 77 đặc trưng.
- Chuẩn hóa đặc trưng.
- Gán deadline theo loại dịch vụ.
- Sinh request theo cơ chế open-loop.
- Quản lý hàng đợi đầu vào.

### M2 – Giám sát hệ thống

Thu thập trạng thái hoạt động của Edge, Cloud và mạng truyền thông.

| Biến | Ý nghĩa |
|---|---|
| q_e | Độ dài hàng đợi Edge |
| q_c | Độ dài hàng đợi Cloud |
| u_e | Mức sử dụng CPU Edge |
| u_c | Mức sử dụng CPU Cloud |
| lambda_hat | Tốc độ request đến ước lượng |
| mu_e_hat | Tốc độ phục vụ Edge ước lượng |
| mu_c_hat | Tốc độ phục vụ Cloud ước lượng |
| rtt_ms | Độ trễ truyền thông khứ hồi |
| tau_hat_bps | Thông lượng mạng ước lượng |

RTT được tính bằng thời gian truyền từ Edge đến Cloud và thời gian phản hồi từ Cloud về Edge, loại trừ thời gian request lưu trú tại Cloud.

### M3 – Dự đoán

Dự đoán rủi ro phân loại và độ trễ xử lý cho cả hai lựa chọn Edge và Cloud.

Latency Predictor sử dụng phân vị 95 (P95) để ước lượng độ trễ.

### M4 – Ra quyết định chuyển tải

M4 đánh giá ba hành động:

- EDGE – Xử lý tại Edge.
- CLOUD – Chuyển tải lên Cloud.
- REJECT – Từ chối request.

Quyết định được đưa ra dựa trên độ trễ dự đoán, rủi ro phân loại, chi phí truyền thông và khả năng đáp ứng deadline.

### M5 – Thực thi phân tán

Quản lý quá trình suy luận, hàng đợi thực thi, kết nối TCP duy trì liên tục và thu thập thông số vận hành.

| Thông số | Edge | Cloud |
|---|---|---|
| Workers | 4 | 12 |
| Dung lượng hàng đợi | 200 | 600 |
| Detector | AD1v2 INT7 | AD1v2 |

## 4. Mô hình học máy

| Thành phần | Mô hình |
|---|---|
| Edge Detector | AD1v2 INT7 |
| Cloud Detector | AD1v2 |
| Edge Risk Predictor | GBM_R2 |
| Cloud Risk Predictor | GBM_R2 |
| Edge Latency Predictor | blocked_wide |
| Cloud Latency Predictor | blocked_wide |
| Latency Selection | balanced_no_ui |
| Phân vị | 0.95 |
| Chuẩn hóa | StandardScaler |
| Số đặc trưng | 77 |

### Cấu hình chi phí rủi ro

| Tham số | Giá trị |
|---|---:|
| Chi phí False Negative | 8 |
| Chi phí False Positive | 1 |
| Chi phí tối đa | 8 |

### CICFlowMeter đã chỉnh sửa

Các file Java được bổ sung hoặc chỉnh sửa:

- `LiveCapture.java`
- `FlowGenerator.java`
- `PacketReader.java`

LiveCapture xuất các bản ghi flow theo định dạng NDJSON thông qua stdout.

`PacketReader.java` sử dụng `ThreadLocal` để tái sử dụng các đối
tượng protocol trong quá trình xử lý packet.

Trong bài kiểm thử B4.2, phiên bản tối ưu tạo ra kết quả giống
hoàn toàn baseline trên cả 77 features, với cùng SHA256 của dữ
liệu feature đầu ra.

Khi cập nhật source Java, cần biên dịch lại CICFlowMeter trước
khi chạy thử nghiệm.

## 5. Môi trường thực nghiệm

| Thành phần | Edge | Cloud |
|---|---|---|
| Hệ điều hành | Ubuntu 24.04 LTS | Ubuntu 24.04 LTS |
| Python | 3.13.15 | 3.13.15 |
| vCPU | 4 | 8 |
| IP nội bộ | 10.10.0.1 | 10.10.0.2 |
| Interface | enp0s8 | enp0s8 |
| TCP Port | Client | 5050 |

Các thư viện và công cụ bổ sung trên Edge:

- Java 17
- Apache Maven
- jNetPcap 1.4.r1425
- tcpreplay
- capinfos (wireshark-common)
- tcpdump
- iproute2
- libpcap

## 6. Hướng dẫn cài đặt

### 6.1 Tải mã nguồn

Thực hiện trên cả hai máy ảo.

```bash
git clone https://github.com/Cong-Huan-Chuoi/PROIDS_DELIVERY_UNOFFICAL.git

cd PROIDS_DELIVERY_UNOFFICAL
```

Cấu hình mạng nội bộ riêng biệt giữa hai máy ảo.

Cần cài đặt Python 3.13 có hỗ trợ venv trước khi thực hiện các bước tiếp theo.

### 6.2 Cài đặt Edge

```bash
sudo apt update

sudo apt install -y \
    openjdk-17-jdk \
    maven \
    libpcap-dev \
    tcpreplay \
    wireshark-common \
    tcpdump \
    iproute2
```

```bash
mkdir -p "$HOME/proids" "$HOME/.local/bin" "$HOME/captures"

cp -r EDGE/2017v2 "$HOME/proids/"
cp -r EDGE/tools "$HOME/proids/"
cp -r EDGE/FeatureAdapter "$HOME/proids/"
cp -r PREPROCESSING "$HOME/proids/"

python3.13 -m venv "$HOME/proids/.venv-ad1-py313"

source "$HOME/proids/.venv-ad1-py313/bin/activate"

python -m pip install -r EDGE/environment/requirements-runtime.txt

install -m 755 EDGE/scripts/proids-* "$HOME/.local/bin/"

export PATH="$HOME/.local/bin:$PATH"
```

Kiểm tra scaler và các công cụ replay:

```bash
test -s "$HOME/proids/PREPROCESSING/CICIDS2017v2_scaler.joblib" && echo "Scaler OK"

command -v tcpreplay
command -v capinfos
```

Config mặc định sử dụng đường dẫn tương đối:

```yaml
scaler_path: ../PREPROCESSING/CICIDS2017v2_scaler.joblib
```

Không cần sửa username hoặc thiết lập Shared Folder nếu giữ
nguyên cấu trúc cài đặt trên.

Đảm bảo `~/.local/bin` có trong PATH của các terminal mới.

### 6.3 Cài đặt Cloud

```bash
mkdir -p "$HOME/proids" "$HOME/.local/bin"

cp -r CLOUD/2017v2 "$HOME/proids/"
cp -r CLOUD/models "$HOME/proids/"

python3.13 -m venv "$HOME/proids/.venv-ad1-py313"

source "$HOME/proids/.venv-ad1-py313/bin/activate"

python -m pip install -r CLOUD/environment/requirements-runtime.txt

install -m 755 CLOUD/scripts/proids-* "$HOME/.local/bin/"

export PATH="$HOME/.local/bin:$PATH"
```

Đảm bảo `~/.local/bin` nằm trong PATH khi mở terminal mới.

Kiểm tra model Cloud:

```bash
test -s "$HOME/proids/models/AD1v2_model.joblib" && echo "Cloud model OK"
```

Config Cloud mặc định:

```yaml
model: ../models/AD1v2_model.joblib
```

Script `proids-cloud-on` chuyển working directory về
`$HOME/proids/2017v2` trước khi khởi động server.

Nếu model không tồn tại, kiểm tra lại bước sao chép `CLOUD/models`.

### 6.4 Thiết lập Traffic Generator

Thực hiện trên Edge từ thư mục gốc repository.

```bash
sudo install -m 755 \
    TESTBED/proids-traffic-generator.sh \
    /usr/local/sbin/

sudo install -m 644 \
    TESTBED/proids-traffic-generator.service \
    /etc/systemd/system/

sudo systemctl daemon-reload

sudo systemctl enable --now proids-traffic-generator.service
```

Kiểm tra interface:

```bash
ip -br addr show v-ein

sudo ip netns exec gen ip -br addr show v-gen
```

### 6.5 Biên dịch CICFlowMeter

```bash
cd "$HOME/proids/tools/CICFlowMeter"

mvn -DskipTests compile dependency:build-classpath \
    -Dmdep.outputFile=target/runtime-classpath.txt
```

Kiểm tra thư viện native:

```bash
ldd jnetpcap/linux/jnetpcap-1.4.r1425/libjnetpcap.so
```

Tùy môi trường triển khai, có thể cần cấu hình thêm dependency jNetPcap trong Maven.

## 7. Hướng dẫn vận hành

### Bước 1 – Khởi động Cloud

Trên Cloud:

```bash
proids-cloud-on
```

Mở terminal khác để kiểm tra:

```bash
proids-cloud-status

ss -ltn | grep 5050
```

### Bước 2 – Khởi động Edge

Trên Edge, terminal 1:

```bash
proids-edge-on
```

Chờ đến khi xuất hiện:

```text
[M5] READY
```

### Bước 3 – Phát lại lưu lượng mạng

Trên Edge, mở terminal thứ hai.

Đợi terminal Edge đầu tiên hiển thị `[M5] READY` và xác nhận
LiveCapture đang hoạt động trước khi bắt đầu replay.

Thay `example.pcap` bằng tên file hoặc đường dẫn PCAP thực tế.

#### 3.1 Smoke test

```bash
proids-replay-smoke 10 example.pcap
```

Phát tối đa 5.000 packet ở tốc độ 10 Mbps.

#### 3.2 Phát theo tốc độ cố định

```bash
proids-replay 20 example.pcap
```

Phát toàn bộ file ở tốc độ mục tiêu 20 Mbps.

Giới hạn số packet:

```bash
proids-replay 20 example.pcap 10000
```

Cú pháp:

```text
proids-replay <Mbps> <pcap_file> [packet_limit]
```

`packet_limit = 0` tương ứng với toàn bộ file.

#### 3.3 Phát theo timestamp gốc

```bash
proids-replay-auto example.pcapng
```

Hoặc giới hạn số packet:

```bash
proids-replay-auto example.pcapng 10000
```

Chế độ này sử dụng timestamp của dataset với multiplier 1.0x.
Tốc độ thực tế còn phụ thuộc vào khả năng xử lý của hệ thống.

Script kiểm tra thông tin PCAP bằng `capinfos`, trạng thái
LiveCapture, M5, interface và một số điều kiện cách ly mạng.

| Chế độ | Tốc độ | Giới hạn packet |
|---|---|---|
| Smoke | Mbps do người dùng đặt | 5.000 |
| Replay | Mbps do người dùng đặt | Tùy chọn |
| Auto | Timestamp gốc, 1.0x | Tùy chọn |

#### 3.4 Sau khi replay hoàn tất

Các script replay thực hiện quy trình sau:

1. Hoàn tất phát packet.
2. Chờ 150 giây để các active flow có thời gian hết hạn tự nhiên.
3. Gọi `proids-edge-off` để dừng capture.
4. Cho phép M5 xử lý các request còn lại trong queue.

Không đóng terminal Edge hoặc ép dừng M5 trong thời gian này.

Kiểm tra kết quả cuối cùng tại terminal chạy `proids-edge-on`.

Khởi động lại Edge trước mỗi lần replay độc lập.

Tốc độ replay tính bằng Mbps mô tả lưu lượng packet đầu vào.
Arrival rate của M1 tính bằng flow/giây phụ thuộc vào đặc điểm
dataset và quá trình kết thúc flow.

### Bước 4 – Giám sát Cloud

Trên Cloud, terminal 2:

```bash
proids-cloud-count
```

Lệnh này đếm số packet TCP nhận được. Một request offload có thể tương ứng với nhiều packet TCP.

### Bước 5 – Dừng hệ thống

Các script replay tự động dừng capture sau thời gian chờ 150 giây.

Nếu cần dừng capture thủ công trên Edge:

```bash
proids-edge-off
```

Đợi M5 hoàn tất xử lý trước khi dừng Cloud.

Trên Cloud:

```bash
proids-cloud-off
```

## 8. Danh sách câu lệnh

| Câu lệnh | Chức năng |
|---|---|
| proids-edge-on | Khởi động Edge |
| proids-edge-off | Dừng Edge |
| proids-edge-status | Kiểm tra Edge |
| proids-replay | Phát lại PCAP |
| proids-replay-smoke | Phát tối đa 5.000 packet |
| proids-replay-auto | Phát theo timestamp gốc của PCAP |
| proids-cloud-on | Khởi động Cloud |
| proids-cloud-off | Dừng Cloud |
| proids-cloud-status | Kiểm tra Cloud |
| proids-cloud-count | Đếm packet TCP nhận được |

## 9. Bộ dữ liệu

Thực nghiệm gốc sử dụng CICIDS2017.

Repository không cung cấp các file PCAP. Người dùng cần chuẩn
bị dữ liệu được phép sử dụng trong môi trường thử nghiệm cách ly.

Các script replay chấp nhận phần mở rộng `.pcap` và `.pcapng`.
File cần tương thích với phiên bản tcpreplay đang cài đặt.

Không bắt buộc sử dụng Friday hoặc đặt tên file theo dataset gốc.

### Vị trí tìm kiếm

1. Đường dẫn trực tiếp hoặc thư mục hiện tại.
2. `$HOME/captures/`.
3. `/mnt/pcap_split/` nếu tồn tại.

Ví dụ:

```bash
proids-replay 10 Monday.pcap
proids-replay 20 "$HOME/captures/Tuesday.pcap"
proids-replay-auto "/data/captures/example.pcapng"
```

Kiểm tra thông tin file trước khi replay:

```bash
capinfos "$HOME/captures/Monday.pcap"
```

Model và scaler được cung cấp dựa trên CICIDS2017 với 77 features.
Khi sử dụng dataset khác, cần đánh giá lại tính tương thích của
feature và khả năng tổng quát hóa của model.

## 10. Cấu hình

Hai file cấu hình chính:

```text
EDGE/2017v2/config.edge.yaml
CLOUD/2017v2/config.cloud.yaml
```

Kiểm tra đường dẫn cục bộ, địa chỉ mạng và đường dẫn model trước khi triển khai.

Deadline mặc định là 50 ms. Cơ chế gán deadline theo dịch vụ có thể thay đổi giá trị này đối với từng request.

### Đường dẫn tương đối

Các script khởi động sử dụng `$HOME/proids/2017v2` làm working directory.

| Thành phần | Đường dẫn mặc định |
|---|---|
| Edge scaler | `../PREPROCESSING/CICIDS2017v2_scaler.joblib` |
| Cloud model | `../models/AD1v2_model.joblib` |
| Edge detector | `models/detector/AD1v2_int7.npz` |
| CSV tùy chọn | `../features/input.csv` |

Chế độ mặc định của M1 là `stdin`. File CSV chỉ cần thiết khi
chuyển sang chế độ đọc CSV.

Kiểm tra lại địa chỉ IP và cổng nếu sử dụng cấu hình mạng khác.

## 11. Kết quả vận hành

Log thực thi tại Edge:

```text
~/proids/2017v2/results/runtime/edge/
```

Các kết quả phục vụ đánh giá:

- Độ trễ đầu cuối (End-to-End Latency).
- Tỷ lệ vi phạm deadline (Deadline Miss Ratio).
- Tỷ lệ chuyển tải (Offloading Ratio).
- Tỷ lệ từ chối (Rejection Ratio).
- Hiệu năng xử lý Edge và Cloud.
- Hiệu năng truyền thông mạng.

## 12. Hạn chế hiện tại

- Hệ thống đang trong giai đoạn nghiên cứu thực nghiệm.
- Có thể xuất hiện cảnh báo tương thích phiên bản scikit-learn.
- Thư viện Java native phụ thuộc nền tảng triển khai.
- Repository không chứa dataset huấn luyện gốc.
- Repository không chứa toàn bộ pipeline huấn luyện model.
- Quá trình dựng lại từ repository trên hai máy ảo mới chưa được kiểm chứng độc lập.

## 13. Xử lý lỗi thường gặp

| Lỗi | Cách xử lý |
|---|---|
| Cloud FP32 detector not found | Kiểm tra `$HOME/proids/models/AD1v2_model.joblib` |
| Scaler not found | Kiểm tra `$HOME/proids/PREPROCESSING/CICIDS2017v2_scaler.joblib` |
| PCAP file not found | Truyền đường dẫn đầy đủ và kiểm tra quyền đọc |
| LiveCapture is not running | Chạy `proids-edge-on` và kiểm tra log Java |
| M5 runner is not running | Kiểm tra terminal Edge và trạng thái Cloud |
| Missing command: capinfos | Cài đặt `wireshark-common` |
| Command not found | Kiểm tra PATH và `$HOME/.local/bin` |
| Port 5050 is already in use | Kiểm tra `proids-cloud-status` và tiến trình đang sử dụng cổng |
| Generator has a default route | Kiểm tra lại cấu hình mạng cách ly trước khi replay |

### Kiểm tra trên Edge

```bash
proids-edge-status
command -v tcpreplay
command -v capinfos
ls -lh "$HOME/proids/PREPROCESSING/"
```

### Kiểm tra trên Cloud

```bash
proids-cloud-status
ls -lh "$HOME/proids/models/"
ss -ltn | grep ':5050'
```


---

Repository phục vụ mục đích nghiên cứu khoa học và đánh giá thực nghiệm trong môi trường mạng được kiểm soát.

Vui lòng kiểm tra giấy phép thư viện bên thứ ba và nguồn gốc model trước khi tái sử dụng.

[English](README.md) | **Tiếng Việt**

<!-- PROIDS-DELIVERY-REPLAY-V2 -->
