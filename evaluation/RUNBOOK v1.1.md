# PRO-IDS — Runbook chạy test suite P / R / L

*v1.1 · 23/12/2026 · khớp bộ script `proids_scripts_bundle_86f7ea`. Địa chỉ, tên user và tên file khai báo một lần ở mục 1.2; mọi lệnh sau đó dùng biến. Lệnh chạy trên máy Edge, trong tmux, trừ khi ghi “trên Cloud”.*

## 0. Đọc trước

**Edge** là máy chạy pipeline và test suite. **Cloud** là máy chạy Cloud server.

**Luồng làm việc:** chuẩn bị (mục 1, một lần) → chốt quyết định (mục 2) → Phase 0 → smoke test → Tier 1 → phân tích → Tier 2–5.

**Quy tắc bắt buộc:**

1. Không chạy hai run song song, và không làm việc nặng trên Edge khi đang đo.
2. Chọn chế độ netem một lần cho cả suite (mục 2.1). Không trộn hai chế độ trong cùng một cell.
3. Không sửa `experiment.yaml` hoặc `scenarios.yaml` giữa chừng một tier. Nếu phải sửa thì ghi lại và chạy lại tier đó.
4. Mỗi tier dùng một `--suite-dir` riêng. Run không hợp lệ được giữ nguyên, driver tự chạy lại tối đa 3 lần.
5. Máy (hoặc máy host của VM) không được sleep trong lúc chạy.

**Mỗi terminal mới trên Edge** chạy một lệnh để nạp biến và vào đúng thư mục (file này tạo ở mục 1.2):

```bash
source ~/proids/2017v2/test_suite/env.sh
```

Trong tài liệu, `$TEN_BIEN` là biến từ `env.sh`; `<...>` là chỗ bạn tự điền.

## 1. Chuẩn bị (làm một lần)

### 1.1 Yêu cầu trước khi bắt đầu

- Hai máy Ubuntu 24.04 (VM hoặc máy thật) đã cài dự án theo README: thư mục `~/proids`, venv `~/proids/.venv-ad1-py313`, các lệnh `proids-*` trong `~/.local/bin`. Các script giả định đúng bố cục này.
- Một **link dữ liệu** Edge–Cloud (netem sẽ bóp đường này) và một **mạng quản lý** riêng để SSH. Nếu chỉ có một mạng thì dùng `edge_egress` (mục 2.1) và đặt `CLOUD_MGMT_IP` bằng `CLOUD_DATA_IP`.
- Trên Edge đã cài traffic generator theo README (namespace `gen`, interface `v-gen` và `v-ein`).
- Ít nhất hai file pcap có traffic IPv4 TCP/UDP trong `~/captures`.
- Bộ test nằm ở `~/proids/2017v2/test_suite/`:

```
test_suite/
  env.sh                              # bạn tạo ở mục 1.2
  experiment.yaml  scenarios.yaml  phase0.py  run_matrix.py  run_one.py
  proids-edge-on-tee
  lib/  analysis/  tools/             # tools/ tạo ở mục 1.8
  results/                            # sinh ra khi chạy
```

### 1.2 Cấu hình máy của bạn

**Bước 1 — lấy các giá trị.** Chạy `ip -br addr` trên cả hai máy, `id -un` trên Cloud, `ls ~/captures` trên Edge.

| Biến | Ý nghĩa | Ví dụ |
| --- | --- | --- |
| `EDGE_DATA_IP` | IP của Edge trên link dữ liệu | 10.0.0.1 |
| `CLOUD_DATA_IP` | IP của Cloud trên link dữ liệu | 10.0.0.2 |
| `CLOUD_PORT` | cổng Cloud server | 5050 |
| `CLOUD_MGMT_IP` | IP của Cloud trên mạng quản lý | 192.168.100.2 |
| `CLOUD_USER` | user đăng nhập SSH trên Cloud | ubuntu |
| `ATK1_PCAP`, `ATK2_PCAP` | tên file pcap trong `~/captures` | attack\_a.pcap |

Các ví dụ chỉ để minh hoạ; dùng giá trị thật của bạn.

**Bước 2 — tạo `env.sh`**, rồi điền phần trên cùng:

```bash
cat > ~/proids/2017v2/test_suite/env.sh <<'EOF'
# ---- ĐIỀN CÁC GIÁ TRỊ CỦA BẠN ----
export EDGE_DATA_IP=<IP_Edge_link_du_lieu>
export CLOUD_DATA_IP=<IP_Cloud_link_du_lieu>
export CLOUD_PORT=5050
export CLOUD_MGMT_IP=<IP_Cloud_mang_quan_ly>
export CLOUD_USER=<user_tren_Cloud>
export ATK1_PCAP=<file_1.pcap>
export ATK2_PCAP=<file_2.pcap>
export NETEM_MODE=both
# ---- KHÔNG CẦN SỬA PHẦN DƯỚI ----
export CLOUD_SSH=$CLOUD_USER@$CLOUD_MGMT_IP
export PROIDS_HOME=$HOME/proids
export T=$PROIDS_HOME/2017v2/test_suite
export R=$T/results
export CAPTURES=$HOME/captures
source $PROIDS_HOME/.venv-ad1-py313/bin/activate
export IF=$(ip -o -4 addr show | grep -F ' '$EDGE_DATA_IP/ | awk '{print $2}')
export CIF=$(ssh -o BatchMode=yes -o ConnectTimeout=5 $CLOUD_SSH ip -o -4 addr show 2>/dev/null | grep -F ' '$CLOUD_DATA_IP/ | awk '{print $2}')
cd $T
echo Edge IF=$IF Cloud IF=$CIF
EOF
nano ~/proids/2017v2/test_suite/env.sh
source ~/proids/2017v2/test_suite/env.sh
```

Phải thấy `Edge IF=` có tên interface. `Cloud IF=` còn trống cho tới khi làm xong mục 1.4.

**Bước 3 — sửa các file của dự án cho khớp.** Script không đọc `env.sh` để tự cấu hình, nên phải sửa tay:

| File | Sửa |
| --- | --- |
| `$T/experiment.yaml`, mục `env` | `edge_data_ip`, `cloud_data_ip`, `cloud_port`, `cloud_ctrl_host` (= `CLOUD_MGMT_IP`), `cloud_ctrl_user` (= `CLOUD_USER`) |
| `$T/experiment.yaml`, mục `datasets` | `pcap` của `ATK1` và `ATK2` |
| `$PROIDS_HOME/2017v2/config.edge.yaml` | `m5.network.host` và `port` |
| `config.cloud.yaml` trên Cloud | server phải lắng nghe đúng `CLOUD_DATA_IP:CLOUD_PORT` |
| `proids-edge-on-tee` | lệnh `sed` ở mục 1.5 |

Hai trường hợp đặc biệt:

- Card của link dữ liệu trên Edge tên `enp0s8`: `phase0.py` coi đó là mạng quản lý và báo lỗi giả ở P0.1. Xoá điều kiện kiểm `enp0s8` trong file đó.
- `CLOUD_PORT` khác 5050: chạy `sed -i s/5050/$CLOUD_PORT/g $T/lib/health.py` để preflight kiểm đúng cổng.

Mục 1.8 có lệnh kiểm tra tất cả các chỗ này.

### 1.3 Quyền sudo không mật khẩu

Trên **Edge**, driver gọi `sudo -n` cho `env`, `tc`, `ip`, `iptables`, `stress-ng`, `pkill`:

```bash
P=$(for c in env tc ip iptables stress-ng pkill java; do command -v $c; done | paste -sd,)
echo $P                                      # phải đủ 7 đường dẫn
sudo tee /etc/sudoers.d/proids >/dev/null <<EOF
$(id -un) ALL=(root) NOPASSWD: $P
EOF
sudo visudo -cf /etc/sudoers.d/proids        # PHẢI báo parsed OK; lỗi cú pháp làm hỏng sudo của cả máy
sudo -k; sudo -n env true && sudo -n tc -V && sudo -n ip -V && sudo -n iptables -V && sudo -n pkill --version && sudo -n stress-ng --version && echo SUDO_OK
grep -n sudo $(command -v proids-edge-off)    # lệnh sudo trong script này cũng phải có trong danh sách
```

Thiếu lệnh nào (ví dụ `stress-ng`) thì cài trước. Trên máy lab có thể cấp `NOPASSWD: ALL` thay cho danh sách. Lưu ý `env` không mật khẩu tương đương root không mật khẩu.

Trên **Cloud** (chỉ cần khi `NETEM_MODE=both`):

```bash
sudo tee /etc/sudoers.d/proids >/dev/null <<EOF
$(id -un) ALL=(root) NOPASSWD: $(command -v tc)
EOF
sudo visudo -cf /etc/sudoers.d/proids
```

### 1.4 SSH từ Edge tới Cloud (qua mạng quản lý)

```bash
[ -f ~/.ssh/id_ed25519 ] || ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519
ssh-copy-id $CLOUD_SSH
ssh -o BatchMode=yes $CLOUD_SSH 'sudo -n tc -V; ip -br addr'
source ~/proids/2017v2/test_suite/env.sh      # lúc này Cloud IF phải có giá trị
```

Với mode `edge_egress`, lệnh `sudo -n tc` trên Cloud có thể báo lỗi mà không sao.

### 1.5 `proids-edge-on-tee`

Bản sao của `proids-edge-on` có lưu NDJSON thô vào `flows.ndjson`. Trong file mẫu, địa chỉ Cloud ghi cứng là `10.10.0.2:5050`, nên cài xong phải thay:

```bash
install -m 755 $T/proids-edge-on-tee ~/.local/bin/
sed -i -e s/10[.]10[.]0[.]2/$CLOUD_DATA_IP/g -e s/5050/$CLOUD_PORT/g ~/.local/bin/proids-edge-on-tee
grep -nF $CLOUD_DATA_IP ~/.local/bin/proids-edge-on-tee        # phải thấy địa chỉ của bạn
grep -nE 'flows.ndjson|PIPE_STATUS' ~/.local/bin/proids-edge-on-tee | head
```

Cài lại từ repo thì phải chạy lại lệnh `sed`.

### 1.6 Cloud server (giữ sống suốt phiên chạy)

Trên Cloud:

```bash
tmux new -s cloud
proids-cloud-on            # đợi dòng Cloud ready, rồi Ctrl-b d để thoát tmux
```

Trên Edge, kiểm trước mỗi phiên:

```bash
timeout 3 bash -c '</dev/tcp/'$CLOUD_DATA_IP/$CLOUD_PORT && echo cloud OK
```

Suite không tự khởi động lại Cloud: nếu Cloud server rớt giữa chừng thì mọi run sau đó đều fail ở preflight.

### 1.7 Thư viện và pcap

```bash
pip freeze > /tmp/pip_before.txt
pip install scapy matplotlib scipy
python -c 'import scapy, matplotlib, scipy, sklearn, pandas, yaml; print(1)'
pip freeze > /tmp/pip_after.txt; diff /tmp/pip_before.txt /tmp/pip_after.txt | head -20
for f in $ATK1_PCAP $ATK2_PCAP; do echo == $f; capinfos $CAPTURES/$f | grep -E 'Number of packets|Capture duration'; tcpdump -nr $CAPTURES/$f -c 2000 'ip and (tcp or udp)' 2>/dev/null | wc -l; done
```

Số đếm cuối phải lớn hơn 0 (parser chỉ xử lý IPv4 TCP/UDP). Nếu `diff` cho thấy numpy hoặc pandas bị đổi phiên bản thì kiểm lại `proids-edge-on` vẫn tới được `[M5] READY`. Mỗi run cắt `slice_s` giây đầu của pcap (mặc định 300) bằng scapy.

### 1.8 Tạo `tools/` và kiểm tra cấu hình

Chạy các khối lệnh ở **Phụ lục A**, rồi:

```bash
python3 tools/check_config.py
```

Dòng cuối phải là `TAT CA OK`. Mục nào `FAIL` thì sửa theo giá trị ghi sau chữ `can:`.

### 1.9 Checklist đầu mỗi phiên chạy

```bash
uptime; nproc; df -h ~ | tail -1                         # load < 0.3 × nproc; còn ≥ 10 GB trống
pgrep -af 'LiveCapture|M5.run_m5|tcpreplay|stress-ng'    # phải rỗng
tc qdisc show dev $IF                                    # không có netem hoặc htb
sudo iptables -S OUTPUT | grep $CLOUD_PORT               # phải rỗng
tmux ls                                                  # không còn phiên proids_* cũ
ssh -o BatchMode=yes $CLOUD_SSH tc qdisc show dev $CIF   # Cloud không còn netem
ssh -o BatchMode=yes $CLOUD_SSH '~/.local/bin/proids-cloud-status'
```

Mỗi run sinh khoảng 40–50 MB; toàn bộ 105 run cỡ 5 GB.

## 2. Quyết định cần chốt trước khi chạy

### 2.1 Chế độ netem

|  | `both` | `edge_egress` |
| --- | --- | --- |
| Mô phỏng | link đối xứng: shape cả Edge và Cloud | link bất đối xứng: chỉ chiều Edge→Cloud |
| Delay D | D/2 mỗi bên, RTT thêm = D | D ở Edge, RTT thêm = D |
| Loss p (D3, F1–F3) | p mỗi chiều, khứ hồi ≈ 1 − (1 − p)² | p ở chiều lên, khứ hồi = p |
| Cần | SSH và `sudo tc` trên Cloud | chỉ Edge |

Kết quả của hai chế độ **không so sánh trực tiếp được** ở kịch bản có loss. Nên dùng `both` nếu mục 1.3 và 1.4 đã xong; dùng `edge_egress` nếu không cấu hình được Cloud. Sau khi chọn:

1. Sửa `netem.mode` trong `experiment.yaml` (P0.8 đọc từ đây).
2. Sửa `NETEM_MODE` trong `env.sh` cho khớp, rồi `source` lại.
3. Ghi quyết định vào báo cáo.

### 2.2 Dataset và nhãn

Cấu hình mẫu gán cả file pcap là attack (`label_mode: file`, `label: attack`) cho `ATK1` và `ATK2`, và tắt `BEN`. Với cấu hình đó:

- **Dùng được:** DMR, offload, reject, latency, TAR (recall đúng hạn).
- **Không có nghĩa:** F1, FPR, benign\_on\_time\_rate, AUROC (P0.7), vì chỉ có một lớp.
- Muốn có F1 thì cần slice trộn benign và attack với `label_mode: attacker_ip`, hoặc bật `BEN` bằng một pcap benign thật.

### 2.3 Hệ số tải K

`K_low = 1` là timing gốc của pcap. `K_high` trong yaml đang là `auto`: sau P0.5 **phải** điền số cụ thể vào `load.K_high`, vì Tier 5 từ chối chạy khi còn `auto`.

## 3. Phase 0 — hiệu chuẩn và cổng (khoảng 4 giờ)

Thứ tự: P0.1 → P0.10, rồi smoke test (mục 4), P0.11 làm ngay trên run smoke. Ghi số đo và quyết định vào `$R/phase0/phase0_report.md`. Chưa qua cổng thì không chạy Tier 1.

```bash
export P0=$R/phase0; mkdir -p $P0
```

| ID | Việc | Thời gian | Đạt khi |
| --- | --- | --- | --- |
| P0.1 | Môi trường | 1 phút | không còn issue |
| P0.2 | Một run đầy đủ | 12 phút | run hợp lệ, có NDJSON |
| P0.3 | Ánh xạ request ↔ NDJSON | 2 phút | suffix liền mạch, coverage ≥ 0.95 |
| P0.4 | Đúng policy | 35 phút | V5 đạt cho P, R, L |
| P0.5 | Quét K | 45 phút | chọn được `K_high` |
| P0.6 | Lặp lại | 35 phút | DMR lệch ≤ 0.03 |
| P0.7 | AUROC | — | không áp dụng (mục 2.2) |
| P0.8 | Netem | 5 phút | mọi kịch bản `ok` |
| P0.9 | Băng thông và M2 | 5 phút | chỉ ghi nhận |
| P0.10 | Lỗi H5, H6 | 25 phút | lỗi có hiệu lực và hồi phục |
| P0.11 | Đủ request mỗi phase | 2 phút | mỗi phase ≥ 60 |

### P0.1 Môi trường

```bash
python3 phase0.py --step P0.1 --out $P0
cat $P0/p0_1.json
```

Đạt: danh sách `issues` rỗng, interface Edge trùng với `$IF`, các kiểm tra sudo qua, SSH qua (mode `both`).

### P0.2 Một run đầy đủ

```bash
python3 run_one.py --dataset ATK1 --scenario A --policy P --K 1 --rep 1 --suite-dir $P0/p02 --netem-mode $NETEM_MODE
export RUN=$(ls -d $P0/p02/runs/*/ | head -1); echo $RUN
python3 tools/check_validity.py $RUN
wc -l $RUN/edge/flows.ndjson; tail -3 $RUN/replay.log; ls $RUN/derived
head -1 $RUN/edge/flows.ndjson | python3 -c 'import json,sys; print(list(json.loads(sys.stdin.readline())))'
```

Đạt: `valid: True`; `flows.ndjson` có dòng; `derived/` có `requests_labelled.csv` và `join_labels_meta.json`. Ghi lại tên các trường NDJSON (dòng lệnh cuối).

### P0.3 Ánh xạ request ↔ NDJSON

```bash
python3 tools/check_p03.py $RUN
cat $RUN/derived/join_labels_meta.json
```

Đạt: suffix liền mạch; `t0_mono` không giảm theo suffix; số dòng NDJSON trừ số request bằng số bị M1 bỏ (kỳ vọng 0); `label_coverage` ≥ 0.95. `join_labels.py` đang giả định suffix bắt đầu từ 0: nếu thấy bắt đầu từ 1 thì sửa trước khi dùng `attacker_ip`.

### P0.4 Đúng policy

```bash
for pol in P R L; do python3 run_one.py --dataset ATK1 --scenario A --policy $pol --K 1 --rep 1 --suite-dir $P0/p04_$pol --netem-mode $NETEM_MODE; done
for pol in P R L; do echo == $pol; python3 tools/check_validity.py $(ls -d $P0/p04_$pol/runs/*/ | head -1) | grep -E 'valid|V5'; done
```

Đạt: V5 OK cả ba; P gọi cả hai predictor, R chỉ risk, L chỉ latency.

### P0.5 Quét K, chọn điểm vận hành

```bash
for K in 1 2 4 8 16; do python3 run_one.py --dataset ATK1 --scenario A --policy P --K $K --rep 1 --suite-dir $P0/p05_K$K --netem-mode $NETEM_MODE; done
for K in 1 2 4 8 16; do echo == K=$K; python3 tools/check_k.py $(ls -d $P0/p05_K$K/runs/*/ | head -1); done
```

Mỗi K cần suite dir riêng, vì run id của mọi K dạng số đều ghi là `Kc`.

Đạt: K = 1 phải có cả ba `True` (drop pcap, số request, reject ≤ 0.05). `K_high` = K lớn nhất còn đủ cả ba. Điền vào `load.K_high` trong yaml. Nếu K = 1 cũng không đạt thì dừng và xử lý (mục 10) trước khi đi tiếp.

### P0.6 Lặp lại

```bash
for r in 1 2 3; do python3 run_one.py --dataset ATK1 --scenario A --policy P --K 1 --rep $r --suite-dir $P0/p06 --netem-mode $NETEM_MODE; done
for d in $P0/p06/runs/*/; do python3 tools/check_k.py $d | head -1; done
```

Đạt: DMR (max − min) ≤ 0.03 và `offered` chênh ≤ 3%. Không đạt thì reboot Edge bằng tay rồi chạy lại; vẫn không đạt thì ghi nhận và tăng số rep. (Tham số `reboot_edge_every_n_runs` trong yaml chỉ in cảnh báo, driver không tự reboot.)

### P0.7 AUROC — không áp dụng

Khi mọi slot đang bật chỉ có một lớp (cấu hình mẫu) thì không tính được. Ghi vào báo cáo: “P0.7 N/A, không kết luận về chất lượng phát hiện”.

### P0.8 Netem

Cloud VM phải bật; mode `both` cần SSH và `sudo tc`. Bước này đọc `netem.mode` từ yaml.

```bash
grep -A2 '^netem:' experiment.yaml      # mode phải bằng $NETEM_MODE
python3 phase0.py --step P0.8 --out $P0
cat $P0/p0_8.json
```

Đạt: mọi kịch bản được kiểm (có delay hoặc loss) đều `ok`. Bước này không kiểm `rate`.

### P0.9 Băng thông và M2 (chỉ ghi nhận)

Terminal 1: `proids-edge-on-tee`, đợi `[M5] READY`. Terminal 2 (đã đặt biến ở mục 0), không replay:

```bash
T0=$(date +%s); sleep 30
sudo tc qdisc replace dev $IF root netem rate 1mbit; sleep 30
sudo tc qdisc change dev $IF root netem rate 256kbit; sleep 30
sudo tc qdisc del dev $IF root
proids-edge-off
```

Đợi terminal 1 in `PRO-IDS EDGE: PASS`, rồi ở terminal 2:

```bash
M2=$(ls -dt $PROIDS_HOME/2017v2/results/runtime/edge/*/ | head -1)m5/m2/m2_monitoring.jsonl
python3 tools/check_m2_epoch.py $M2 $T0
```

Dự đoán: `tau_hat_bps` gần như không đổi theo rate, vì nó được suy từ RTT của probe nhỏ. Nếu đúng vậy, ghi vào báo cáo rằng M2 không quan sát được băng thông, nên E1/E3 không phải phép thử khả năng nhận biết băng thông.

### P0.10 Lỗi H5 và H6

```bash
python3 run_one.py --dataset ATK1 --scenario H5 --policy P --K 1 --rep 1 --suite-dir $P0/p10_h5 --netem-mode $NETEM_MODE
python3 run_one.py --dataset ATK1 --scenario H6 --policy P --K 1 --rep 1 --suite-dir $P0/p10_h6 --netem-mode $NETEM_MODE
```

Trong lúc H6 chạy, mở terminal khác: `watch -n 2 pgrep -x stress-ng` (PID phải xuất hiện khoảng 60 s). Sau đó:

```bash
for s in h5 h6; do D=$(ls -d $P0/p10_$s/runs/*/ | head -1); echo == $s; python3 tools/check_validity.py $D; python3 tools/check_m2.py $D 0,60,120; done
```

- **H5 đạt:** `cloud_ok` thấp trong khoảng \[60,120) và trở lại gần 1 sau đó. Nếu không hồi phục trong khoảng 60 s (TCP backoff, hoặc M5 không tự kết nối lại) thì thử `faults.H5.method: cloud_stop` và ghi rõ. Cách này cần `proids-cloud-on` và `proids-cloud-off` chạy được qua SSH không login.
- **H6 đạt:** thấy `stress-ng` chạy và `u_e` trong \[60,120) cao hơn rõ so với \[0,60). Trên máy Edge ít vCPU, `u_e` có thể đã gần 100 khi chưa ép; khi đó H6 khó cho tín hiệu và phải ghi nhận.

## 4. Smoke test (khoảng 30 phút)

Kiểm đường chạy qua `run_matrix`, một kịch bản tĩnh và một kịch bản động. (H5 và H6 đã kiểm ở P0.10.)

```bash
export SM=$R/smoke
python3 run_matrix.py --cells ATK1:B5:P,ATK1:G3:P --suite-dir $SM --netem-mode $NETEM_MODE
for d in $SM/runs/*/; do echo == $d; python3 tools/check_validity.py $d; done
G3=$(ls -d $SM/runs/*G3*/ | head -1); B5=$(ls -d $SM/runs/*B5*/ | head -1)
grep -c anchor_set $G3/netem_timeline.jsonl        # 1
grep -c netem_change $G3/netem_timeline.jsonl      # 3
python3 tools/check_m2.py $G3 0,60,120,180         # rtt_ms tăng theo phase: nền + 10, 50, 100, 200
python3 tools/check_phases.py $G3 0,60,120,180     # đây là P0.11
wc -l $B5/replay.log
```

**P0.11:** mỗi phase của G3 cần ≥ 60 request. Không đạt thì kéo dài phase (sửa `t_s` trong `scenarios.yaml`, áp dụng cho G3, G5) và tăng `slice_s` tương ứng.

### 4.1 Phá có chủ đích

**(a) Ctrl-C giữa replay.**

```bash
python3 run_one.py --dataset ATK1 --scenario A --policy P --K 1 --rep 1 --suite-dir $R/break_ctrlc --netem-mode $NETEM_MODE
# đợi replay chạy khoảng 1 phút, nhấn Ctrl-C, rồi:
pgrep -af 'tcpreplay|LiveCapture|M5.run_m5|stress-ng'; tc qdisc show dev $IF; sudo iptables -S OUTPUT | grep 5050; tmux ls
```

Đạt: không còn `tcpreplay`, netem hay rule iptables. Nếu còn LiveCapture hoặc phiên `proids_*` thì dọn theo mục 9 và ghi nhận.

**(b) Chỉ mode `both`: mất SSH tới Cloud giữa G3.** Chạy G3 ở terminal 1; khoảng 1 phút sau khi replay bắt đầu, chạy ở terminal 2:

```bash
sudo iptables -I OUTPUT -d $CLOUD_MGMT_IP -p tcp --dport 22 -j DROP
```

Kỳ vọng: lần đổi phase kế tiếp thất bại, replay dừng sớm, `meta.json` có `scheduler_failed`, run invalid. Tối thiểu V6 phải fail vì lệnh `tc` trên Cloud lỗi. Sau đó **phải** dọn tay:

```bash
sudo iptables -D OUTPUT -d $CLOUD_MGMT_IP -p tcp --dport 22 -j DROP
ssh $CLOUD_SSH sudo tc qdisc del dev $CIF root      # teardown không gỡ được khi SSH bị chặn
grep -o 'scheduler_failed[^,]*' $(ls -d $R/break_ssh/runs/*/ | head -1)meta.json
```

Lệnh chạy G3 cho bước này: `python3 run_one.py --dataset ATK1 --scenario G3 --policy P --K 1 --rep 1 --suite-dir $R/break_ssh --netem-mode both`.

**Qua smoke khi:** B5 và G3 `valid: True`; G3 có 1 anchor và 3 lần đổi; RTT đổi theo phase; đủ request mỗi phase; phá có chủ đích không để sót trạng thái.

## 5. Tier 1 — bằng chứng cốt lõi (45 run, khoảng 9–10 giờ)

ATK1 × {A, B5, F3, G3, H6} × {P, R, L} × 3 rep. Chạy theo từng rep (mỗi rep 15 run, khoảng 3 giờ) để có điểm reboot Edge giữa chừng.

```bash
tmux new -s suite            # rồi đặt lại các biến ở mục 0
export S1=$R/tier1
python3 run_matrix.py --tier 1 --reps 1 --suite-dir $S1 --netem-mode $NETEM_MODE --dry-run     # phải ra 15 run
python3 run_matrix.py --tier 1 --reps 1 --suite-dir $S1 --netem-mode $NETEM_MODE 2>&1 | tee -a $R/tier1.log
```

Hết rep 1: phân tích nhanh (mục 6), reboot Edge, bật lại biến, kiểm Cloud, chạy `--reps 2`, rồi `--reps 3`, **cùng** `--suite-dir`.

**Bị gián đoạn:** chạy lại đúng lệnh cũ thêm `--resume`. Run đã `valid` được bỏ qua; `--resume` bắt buộc có `--suite-dir`.

**Theo dõi** (terminal khác, chỉ đọc, không mở phiên tmux `proids_*`):

```bash
ls -d $S1/runs/*/ | wc -l
for d in $S1/runs/*/; do [ -f $d/validity.json ] && python3 tools/check_validity.py $d | head -1; done | sort | uniq -c
```

Thoát tmux mà không dừng suite: `Ctrl-b d`. Quay lại: `tmux attach -t suite`.

**Dừng để xử lý** khi từ 3 run liên tiếp invalid cùng một mã: Ctrl-C, sửa theo mục 10, rồi `--resume`.

## 6. Phân tích sau mỗi tier

```bash
cd $T
python3 -m analysis.aggregate --suite $S1
python3 -m analysis.dynamic   --suite $S1
python3 -m analysis.events    --suite $S1
python3 -m analysis.report    --suite-dir $S1
ls $S1/aggregate $S1/aggregate/tables $S1/aggregate/figures
```

Kiểm trước khi đọc kết quả:

- Mỗi cell đủ 3 rep hợp lệ.
- `pcap_drop` ≤ 0.01 và `reject_ratio` không tăng bất thường ở kịch bản A.
- `exceedance_edge` được ghi nhận (predictor v0).
- Đọc DMR, offload, TAR, latency. **Bỏ qua** các cột F1 và FPR (mục 2.2).

## 7. Tier 2 đến 5

| Tier | Nội dung | Số run |
| --- | --- | --- |
| 2 | ATK1 × {B3, G5, G6} × 3 policy × 1 rep (BEN đang tắt) | 9 |
| 3 | ATK1 × {C1, C4, D3, E1, E3, F1, F2, H5} × 3 policy | 24 |
| 4 | ATK2 × {A, B5, F3, G3, H6} × 3 policy | 15 |
| 5 | Trục tải: ATK1 × {A, B5} ở `K_high` × 3 policy | 6 |

```bash
python3 run_matrix.py --tier 2 --suite-dir $R/tier2 --netem-mode $NETEM_MODE
python3 run_matrix.py --tier 3 --suite-dir $R/tier3 --netem-mode $NETEM_MODE
python3 run_matrix.py --tier 4 --suite-dir $R/tier4 --netem-mode $NETEM_MODE
python3 run_matrix.py --tier 5 --suite-dir $R/tier5 --netem-mode $NETEM_MODE      # cần load.K_high là số
```

Chỉ chạy tiếp khi Tier 1 cho tín hiệu rõ. Muốn gộp nhiều tier để phân tích (run id không trùng vì có tiền tố tier):

```bash
mkdir -p $R/all/runs
for s in tier1 tier2 tier3 tier4 tier5; do [ -d $R/$s/runs ] && cp -al $R/$s/runs/. $R/all/runs/; done
python3 -m analysis.aggregate --suite $R/all
```

## 8. Thư mục một run và mã kiểm

```
<suite>/runs/<run_id>/
  meta.json  validity.json            # tham số; valid và lý do
  edge/                               # bản copy log của Edge
    flows.ndjson  cicflowmeter.log  m5.log
    m5/m5_summary.json  m5/m5_requests.csv  m5/m4_decisions.jsonl  m5/m2/m2_monitoring.jsonl
  derived/requests_labelled.csv  join_labels_meta.json  windows.csv
  netem_apply_phase0.json  netem_verify_phase0.json  netem_timeline.jsonl  fault_timeline.jsonl
  pcap_slice.json  replay.log  edge_output.log
```

Run id: `<tier>_<dataset>_<scenario>_<policy>_<K>_r<rep>`. Khi chạy lại, file lần trước được đổi tên thành `.try.*`.

| Mã | Kiểm |
| --- | --- |
| V1 | replay thoát mã 0 |
| V2 | pipeline PASS |
| V3 | accounting và `metrics_valid` |
| V4 | drop pcap ≤ 1% |
| V5 | đúng policy, đúng predictor |
| V6 | netem verify đạt, có anchor, đủ lần đổi, lệnh `tc` và lỗi trả mã 0 |
| V7 | số request ≥ 300 |
| V8 | không còn request treo ở Cloud |

## 9. Dọn dẹp khẩn cấp

Dùng khi suite bị ngắt mà còn sót tiến trình hoặc netem. Lỗi kiểu không có qdisc hoặc không có rule là bình thường.

```bash
tmux ls 2>/dev/null | grep -o '^proids_[^:]*' | xargs -r -n1 tmux kill-session -t
sudo pkill -x tcpreplay; sudo pkill -f LiveCapture; pkill -f M5.run_m5; sudo pkill -x stress-ng
sudo tc qdisc del dev $IF root
sudo iptables -D OUTPUT -d $CLOUD_DATA_IP -p tcp --dport $CLOUD_PORT -j DROP
ssh $CLOUD_SSH sudo tc qdisc del dev $CIF root
```

Rồi chạy lại checklist 1.9.

## 10. Xử lý sự cố

| Triệu chứng | Kiểm | Xử lý |
| --- | --- | --- |
| Preflight báo sudo | `sudo -n env true` và các lệnh ở 1.3 | sửa sudoers, `visudo -cf` |
| Chờ `[M5] READY` quá lâu | `tail -40 <run>/edge_output.log` | Cloud còn nghe đúng cổng không; sudo cho `env`; còn LiveCapture cũ không |
| V4 fail (drop > 1%) | `grep PCAP <run>/edge/cicflowmeter.log` | giảm K, kiểm tải máy, reboot Edge. Nếu nới `pcap_drop_max` thì áp cho mọi run và ghi báo cáo |
| V6 fail | `netem_verify_phase0.json`, `netem_timeline.jsonl`, `validity.json` (`all_issues`) | qdisc sót hai bên; lệnh `tc` trả mã khác 0; lệch RTT nền |
| `scheduler_error`, không anchor được | `total_arrivals` trong `m2_monitoring.jsonl` | cần ≥ 20 flow trong 300 s; chỉnh `anchor_arrivals` hoặc slice |
| V7 fail (< 300 request) | `pcap_slice.json`, số flow | tăng `slice_s` |
| V5 fail | `policy_runtime` trong `m4_decisions.jsonl` | biến môi trường policy không tới Edge |
| V8 fail | `proids-cloud-status` | khởi động lại Cloud server |
| Replay timeout | `replay.log` | kiểm `tcpreplay`, CPU |
| H6 invalid, stress-ng thoát sớm | `fault_timeline.jsonl` | `command -v stress-ng`, sudo |
| DMR tăng dần theo phiên | `mean_standardization_ms`, `uptime` | reboot Edge, chạy tiếp bằng `--resume` |

## 11. Thời gian và dung lượng (ước tính trên Edge 1 vCPU; đo lại trên máy của bạn)

| Giai đoạn | Run | Thời gian |
| --- | --- | --- |
| Phase 0 | khoảng 18 | khoảng 4 giờ |
| Smoke và phá có chủ đích | khoảng 4 | khoảng 0,7 giờ |
| Tier 1 | 45 | 9–10 giờ |
| Tier 2 | 9 | khoảng 2 giờ |
| Tier 3 | 24 | khoảng 5 giờ |
| Tier 4 | 15 | khoảng 3 giờ |
| Tier 5 | 6 | khoảng 1 giờ |

Phase 0, smoke và Tier 1 khoảng 15 giờ; tất cả khoảng 26 giờ. Mỗi run khoảng 11–13 phút ở K = 1 và 40–50 MB. Đây là ước tính; lấy thời gian thật của P0.2 để tính lại.

## 12. Được và không được kết luận

- TAR là recall đúng hạn trên nhãn mức pcap (mọi flow tính là attack, gồm cả flow nền), nên đọc như cận dưới. Với dataset một lớp, không báo F1, FPR, AUROC.
- Ghi phiên bản latency predictor và `exceedance` đo được; kết quả của P và L phụ thuộc nó.
- Nếu traffic test khác dữ liệu train của model (model mẫu train trên CICIDS2017), ghi rõ.
- Ghi rõ `netem.mode`, K, số vCPU và RAM của hai máy; không gộp hai chế độ netem.
- So sánh P/R/L chỉ có nghĩa trong cùng một testbed. Khi chưa có baseline force edge và force cloud, R và L là ablation của P.
- Với n = 3, báo cả hiệu của từng rep, không chỉ trung bình và CI.

## Phụ lục A — tạo `tools/`

Chạy nguyên khối này một lần trong `$T`.

```bash
mkdir -p tools

cat > tools/check_validity.py <<'EOF'
import json, sys
from pathlib import Path
run = Path(sys.argv[1])
v = json.load(open(run / 'validity.json'))
print('valid:', v['valid'], '| failed:', v['failed_codes'])
for k, c in v['checks'].items():
    print(' ', k, 'OK ' if c['passed'] else 'FAIL', str(c.get('detail', ''))[:90])
EOF

cat > tools/check_p03.py <<'EOF'
import csv, re, sys
from pathlib import Path
run = Path(sys.argv[1])
n_nd = sum(1 for _ in open(run / 'edge/flows.ndjson'))
rows = list(csv.DictReader(open(run / 'edge/m5/m5_requests.csv', encoding='utf-8-sig')))
sfx = lambda r: int(re.search(r'_req_(\d+)$', r['request_id']).group(1))
rows.sort(key=sfx)
idx = [sfx(r) for r in rows]
t0 = [float(r['t0_mono']) for r in rows]
print('NDJSON dong:', n_nd, '| request:', len(idx), '| suffix:', idx[0], '..', idx[-1])
print('suffix lien mach:', idx == list(range(idx[0], idx[0] + len(idx))), '| bat dau tu', idx[0])
print('t0_mono khong giam theo suffix:', all(a <= b for a, b in zip(t0, t0[1:])))
print('dong NDJSON khong co request:', n_nd - len(idx))
EOF

cat > tools/check_k.py <<'EOF'
import json, sys
from pathlib import Path
run = Path(sys.argv[1])
v = json.load(open(run / 'validity.json'))['checks']
s = json.load(open(next(run.glob('edge/m5/m5_summary.json'))))
rej = s['policy_decisions']['reject_ratio_of_offered']
print('offered=%s DMR=%.3f reject=%.3f offered_rps=%.2f' % (s['offered_requests'], s['DMR'], rej, s['throughput_statistics']['offered_rps']))
print('V4 drop:', v['V4_pcap_drop']['passed'], '| V7 requests:', v['V7_requests']['passed'], '| reject<=0.05:', rej <= 0.05)
EOF

cat > tools/check_phases.py <<'EOF'
import json, sys
import pandas as pd
from pathlib import Path
run = Path(sys.argv[1]); bounds = [float(x) for x in sys.argv[2].split(',')]
tl = [json.loads(l) for l in open(run / 'netem_timeline.jsonl')]
anchor = next(e['anchor_mono'] for e in tl if e.get('event') == 'anchor_set')
t = pd.read_csv(run / 'edge/m5/m5_requests.csv', encoding='utf-8-sig')['t0_mono'] - anchor
edges = bounds + [1e9]
for i, (a, b) in enumerate(zip(edges, edges[1:]), 1):
    n = int(((t >= a) & (t < b)).sum())
    print('phase', i, '[%g,%g)' % (a, min(b, 9999)), 'n =', n, 'OK' if n >= 60 else 'THIEU (<60)')
EOF

cat > tools/check_m2.py <<'EOF'
import json, sys, statistics as st
from pathlib import Path
run = Path(sys.argv[1]); bounds = [float(x) for x in sys.argv[2].split(',')]
tl = [json.loads(l) for l in open(run / 'netem_timeline.jsonl')]
anchor = next(e['anchor_mono'] for e in tl if e.get('event') == 'anchor_set')
m2 = [json.loads(l) for l in open(next(run.glob('edge/m5/m2/m2_monitoring.jsonl')))]
edges = bounds + [1e9]
for a, b in zip(edges, edges[1:]):
    rows = [r for r in m2 if a <= r['timestamp_mono'] - anchor < b]
    if not rows:
        continue
    rtt = st.median(r['rtt_ms'] for r in rows)
    ue = st.median(r['u_e'] for r in rows)
    ok = sum(1 for r in rows if r['cloud_service_ok']) / len(rows)
    print('[%4.0f,%6.0f) n=%3d rtt_ms p50=%6.1f u_e p50=%5.1f cloud_ok=%.2f' % (a, min(b, 9999), len(rows), rtt, ue, ok))
EOF

cat > tools/check_m2_epoch.py <<'EOF'
import json, sys, statistics as st
m2 = [json.loads(l) for l in open(sys.argv[1])]
t0 = float(sys.argv[2])
names = ['khong shaping', 'rate 1mbit', 'rate 256kbit']
for i, name in enumerate(names):
    rows = [r for r in m2 if t0 + 30 * i <= r['timestamp'] < t0 + 30 * (i + 1)]
    if not rows:
        print(name, '-> khong co mau'); continue
    rtt = st.median(r['rtt_ms'] for r in rows)
    bw = st.median(r['tau_hat_bps'] for r in rows)
    print('%-14s n=%3d rtt_ms p50=%7.2f tau_hat_bps p50=%12.0f' % (name, len(rows), rtt, bw))
EOF

ls tools
```

Khối thứ hai tạo script kiểm tra cấu hình (mục 1.8):

```bash
cat > tools/check_config.py <<'EOF'
import os, sys, yaml
from pathlib import Path
E = os.environ
T = Path(E['T']); H = Path(E['PROIDS_HOME']); C = Path(E['CAPTURES'])
bad = 0

def check(name, got, want):
    global bad
    ok = str(got) == str(want)
    bad += not ok
    print('OK  ' if ok else 'FAIL', name, '=', got, '' if ok else '(can: %s)' % want)

x = yaml.safe_load(open(T / 'experiment.yaml'))
env = x['env']
check('experiment.env.edge_data_ip', env['edge_data_ip'], E['EDGE_DATA_IP'])
check('experiment.env.cloud_data_ip', env['cloud_data_ip'], E['CLOUD_DATA_IP'])
check('experiment.env.cloud_port', env['cloud_port'], E['CLOUD_PORT'])
check('experiment.env.cloud_ctrl_host', env['cloud_ctrl_host'], E['CLOUD_MGMT_IP'])
check('experiment.env.cloud_ctrl_user', env['cloud_ctrl_user'], E['CLOUD_USER'])
check('experiment.env.project_root', Path(env['project_root']).expanduser(), H)
check('experiment.env.pcap_dir', Path(env['pcap_dir']).expanduser(), C)
for slot in ('ATK1', 'ATK2'):
    pcap = x['datasets'][slot]['pcap']
    check('experiment.datasets.%s.pcap' % slot, pcap, E[slot + '_PCAP'])
    check('file pcap %s ton tai' % slot, (C / pcap).is_file(), True)
check('experiment.netem.mode', x['netem']['mode'], E['NETEM_MODE'])
e = yaml.safe_load(open(H / '2017v2' / 'config.edge.yaml'))
check('config.edge.m5.network.host', e['m5']['network']['host'], E['CLOUD_DATA_IP'])
check('config.edge.m5.network.port', e['m5']['network']['port'], E['CLOUD_PORT'])
tee = (Path.home() / '.local/bin/proids-edge-on-tee').read_text()
check('proids-edge-on-tee tro dung Cloud', '%s:%s' % (E['CLOUD_DATA_IP'], E['CLOUD_PORT']) in tee, True)
check('IF (interface Edge)', bool(E.get('IF')), True)
print('TAT CA OK' if not bad else 'CON %d muc FAIL' % bad)
sys.exit(1 if bad else 0)
EOF
```
