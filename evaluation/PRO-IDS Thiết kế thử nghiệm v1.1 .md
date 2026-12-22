# PRO-IDS — Thiết kế thử nghiệm so sánh P / R / L (live capture)

**v1.1 · 19/12/2026 · soạn cho Cường và Huân.** Dùng cho hai việc: làm đặc tả để sinh script tự động và làm hướng dẫn chạy tay. Mọi giá trị "mặc định" đều là tham số, đổi trong `experiment.yaml` (mục 3).

**Changelog v1.0 → v1.1:**
- Thêm `netem.mode: both` (mặc định, link đối xứng) và `edge_egress` (tuỳ chọn bất đối xứng).
- Thêm §15.3 Test selection mode (`--scenarios`, `--policies`, `--datasets`, `--reps`, `--cells`, `--dry-run`).
- Bổ sung §7 Preflight/Teardown cho hai bên, §14.7 (mô tả hai mode), §15.2 (`lib/netem.py` API).
- Thêm §5.4: quyết định dùng CICIoT 2023 (ngoài phân phối); hệ quả khi AUROC thấp.
- Ghi rõ triết lý: **không có fail-fast cho kết quả P vs R** (mục 1.1). Mọi kết quả đều được báo cáo.
- Chốt H5: `blackhole` làm mặc định, `cloud_stop` là tuỳ chọn.
- Ghi chú: phân tích động cần loại requests trong ±`netem_skew_max_ms` quanh mỗi phase transition.

---

## 0. Tóm tắt

**Câu hỏi.** Khi quyết định offload Edge–Cloud cho từng flow, dùng cả hai predictor (P) có tốt hơn chỉ dùng risk (R) hoặc chỉ dùng latency (L) không, khi mạng và hệ thống thay đổi?

**Cách đo.** Live capture end-to-end (`tcpreplay → veth → CICFlowMeter → M1…M5`) trên testbed 2 VM. Một *run* = 1 policy × 1 dataset × 1 kịch bản mạng/lỗi × 1 hệ số tốc độ K × 1 lần lặp.

**Quy mô.** 3 policy · 3 dataset slot (BEN, ATK1, ATK2) · 16 kịch bản (A, B3, B5, C1, C4, D3, E1, E3, F1, F2, F3, G3, G5, G6, H5, H6). Nhóm lõi lặp 3 lần. Khoảng 105 run chính (~20 giờ ở cấu hình mặc định), đi sau một Phase 0 (~3–4 giờ) kiểm tra các cổng.

**Sáu quyết định thiết kế** (rút từ các lần chạy thử):

1. **Tải điều khiển bằng K**, hệ số nén thời gian của tcpreplay (`--multiplier=K`), không dùng Mbps. K = 1 là timing gốc của pcap. Lý do: cùng "1 Mbps" cho mỗi pcap một mức nén khác nhau, và flow ra theo đợt do flow timeout 120 s, nên Mbps không phản ánh tải thật đến M1.
2. **Netem mặc định là `both`**: shape egress của cả Edge và Cloud, link đối xứng. Tuỳ chọn `edge_egress` cho trường hợp không có sudo trên Cloud hoặc mô phỏng uplink bất đối xứng (ADSL/4G). Một qdisc `netem` mỗi bên đang bật.
3. **Nhãn không đi vào pipeline.** Mỗi run lưu NDJSON thô của CICFlowMeter và chấm F1/TAR offline (mục 5).
4. **Lịch phase và lịch lỗi neo vào lúc request bắt đầu đến**, đo bằng `total_arrivals` của M2, trên đồng hồ `CLOCK_MONOTONIC`. Mọi mốc ghi vào timeline để so với `t0_mono`.
5. **Mỗi run tự kiểm tra hợp lệ** (drop pcap, accounting, đúng policy, đúng netem). Run không hợp lệ bị đánh dấu và chạy lại, không xoá.
6. **Lặp, xáo thứ tự theo khối, so sánh cặp.** Kết luận bằng hướng và khoảng tin cậy, không bằng một con số đơn.

---

## 1. Mục tiêu, giả thuyết, phạm vi

### 1.1 Giả thuyết

Ghi theo hướng và tiêu chí bác bỏ, không ghi số kỳ vọng: số tuyệt đối phụ thuộc máy (VM 1 vCPU của Cường khác máy của Huân). Các ngưỡng là tham số (`analysis.*`, mục 3).

| ID | Loại | Phát biểu | Kịch bản | Thống kê | Bác bỏ nếu |
| --- | --- | --- | --- | --- | --- |
| HY1 | xác nhận | Khi RTT cao làm cloud không kịp deadline, P có DMR thấp hơn R và offload thấp hơn R | B5, C4, F3 (thêm B3) | DMR_R − DMR_P, theo rep và theo flow | CI 95% của hiệu chứa 0, hoặc hiệu < delta_min_dmr |
| HY2 | xác nhận, có điều kiện | Khi cloud khả thi, P có TAR ≥ L và offload cao hơn L | A, B3, F1 | ΔTAR, Δoffload | CI của ΔTAR chứa 0. Chỉ xét nếu P0.7 đạt (risk tách được hai lớp) |
| HY3 | xác nhận | P bám theo mạng: offload giảm khi RTT tăng (G3) và tăng lại khi RTT giảm (G5). R không đổi theo mạng | G3, G5 | Spearman ρ giữa offload theo phase và delay | ρ_P > −0.5 ở G3, hoặc abs(ρ_R) ≥ 0.5 |
| HY4 | xác nhận | Khi CPU Edge bị ép (H6), P và L tăng offload so với trước sự cố, R thì không | H6 | offload(trong sự cố) − offload(trước) | P hoặc L tăng < 0.10, hoặc R tăng ≥ 0.05 |
| HY5 | khám phá | Khi RTT dao động (G6), policy phụ thuộc latency (P, L) đổi route nhiều hơn R. So P với L về độ ổn định | G6 | flip rate, phương sai DMR theo cửa sổ | không có ngưỡng cứng |
| HY6 | khám phá | Băng thông thấp (E3) làm cloud chậm thêm cỡ thời gian serialization (~21 ms cho 2.64 KB ở 1 Mbit). Xem P có nhận ra không | E3 (E4) | DMR, exceedance của predictor | không có ngưỡng cứng |
| HY0 | kiểm tra hợp lý | Trên BEN ở A, ba policy gần như giống nhau. Ở H5 (mất cloud) kết quả ít phụ thuộc policy vì M2 quyết định | BEN×A, H5 | chênh edge_ratio | lệch ≥ 0.05 → nghi lỗi cấu hình |

**Triết lý thí nghiệm.** Mọi kết quả đều được báo cáo. **Không có gate fail-fast cho kết quả P vs R ở Phase 0.** Nếu P không vượt R ở một kịch bản, đó là observation cần phân tích nguyên nhân (predictor v0, calibration, đặc thù testbed, ...), không phải lý do dừng thí nghiệm. Gate ở Phase 0 chỉ kiểm tra tính hợp lệ và khả năng đo (environment, netem, nhãn, policy assert, K calibration, phase coverage, ...), không kiểm tra hướng của kết quả.

### 1.2 Ngoài phạm vi v1 (đã dành chỗ trong cấu hình)

- **Baseline B-E (force edge), B-C (force cloud), B-S (ngưỡng RTT tĩnh)** — sẽ xem xét sau. `PROIDS_FORCE_ROUTE` đã hoạt động, nên thêm entry `B_EDGE`, `B_CLOUD` vào `policies` là chạy được, không sửa code. Khi chưa có baseline, R và L chỉ nên mô tả là ablation của P. v1 chỉ chạy P, R, L.
- Ablation bỏ thông tin hàng đợi khỏi đầu vào latency predictor (cần train lại).
- Train lại latency predictor; quét tải dày hơn; phân tích chi phí predictor chi tiết.
- ADSL / 4G bất đối xứng theo tốc độ (up 1 Mbit / down 10 Mbit). v1 chỉ có `rate` đối xứng cho mode `both`, hoặc dùng `edge_egress` cho asymmetric-uplink.

---

## 2. Thuật ngữ

| Thuật ngữ | Nghĩa |
| --- | --- |
| run | một lần chạy trọn vẹn (khởi động Edge → replay → dừng → thu kết quả). Id: `{tier}_{ds}_{scn}_{pol}_K{K}_r{rep}` |
| policy | P, R hoặc L (mục 4) |
| dataset slot | BEN, ATK1, ATK2: mỗi slot là một slice pcap cố định (mục 5) |
| scenario | điều kiện mạng/lỗi (mục 6) = danh sách phase. Kịch bản tĩnh có 1 phase |
| phase | đoạn thời gian có điều kiện mạng không đổi |
| K | hệ số nén thời gian replay (`tcpreplay --multiplier=K`) |
| rep | lần lặp |
| cell | bộ ba (dataset, scenario, policy) |
| block | các run cùng (dataset, scenario, rep) của 3 policy, thứ tự policy xáo ngẫu nhiên |
| anchor | gốc thời gian t = 0 của lịch phase/lỗi (mục 6.1) |
| `t0_mono` | lúc feature của request sẵn sàng (M1), tính bằng `CLOCK_MONOTONIC`. Trên Linux `time.perf_counter()` và `time.monotonic()` đều là đồng hồ này. Quan sát: `timestamp_mono` của M2 ≈ 8695 s và `t0_mono` ≈ 8721 s trong cùng một run. P0.2 xác nhận lại |
| flow lag | độ trễ từ lúc flow bắt đầu trong pcap tới lúc CICFlowMeter phát flow ra (tối đa `flow_timeout_s` = 120 s) |
| netem_mode | `both` (đối xứng) hoặc `edge_egress` (một chiều, bất đối xứng) |

---

## 3. Tham số — `experiment.yaml`

Một file duy nhất. Script đọc file này, người chạy tay đổi file này. Kịch bản nằm ở `scenarios.yaml` (mục 6).

```yaml
suite:
  order_seed: 2026
  max_retries: 2
  reboot_edge_every_n_runs: 0    # VM yếu nên đặt ~20 (mục 14)
env:
  edge_data_ip: 10.10.0.1
  edge_data_if: auto             # tự tìm interface giữ edge_data_ip (hiện là enp0s9)
  cloud_data_ip: 10.10.0.2
  cloud_data_if: auto            # tìm qua SSH interface giữ cloud_data_ip trên Cloud (hiện là enp0s9)
  cloud_port: 5050
  cloud_ctrl_host: 192.168.56.2  # SSH điều khiển Cloud qua mạng quản lý, không qua 10.10.0.x
  cloud_ctrl_user: cuong
  project_root: ~/proids
  pcap_dir: ~/captures
  edge_on_cmd: proids-edge-on-tee
  netns: gen
  gen_if: v-gen
  capture_if: v-ein
netem:
  mode: both                     # both: shape cả Edge và Cloud (link đối xứng); edge_egress: chỉ chiều Edge→Cloud
  loss_basis: per_direction      # chỉ mode both: per_direction (p mỗi chiều) hoặc round_trip (khứ hồi = p)
  jitter_split: sqrt2            # chỉ mode both: mỗi chiều J/sqrt(2) để RTT jitter = J; half = J/2
  ssh_control_persist_s: 3600    # SSH ControlMaster giữ lâu hơn run (10-12 phút)
timing:
  settle_s: 60
  flow_timeout_s: 120            # = FLOW_TIMEOUT_US trong LiveCapture.java
  post_wait_s: 150               # phải >= flow_timeout_s + 30
  cooldown_s: 60
  load_max_per_vcpu: 0.3         # loadavg1 / nproc tối đa trước khi bắt đầu run
  edge_off_timeout_s: 600
  anchor_mode: arrivals          # arrivals, replay_start hoặc fixed_offset
  anchor_arrivals: 20            # anchor = lúc total_arrivals của M2 đạt giá trị này
  anchor_fixed_offset_s: 0
load:
  K_low: 1
  K_high: auto                   # chốt ở P0.5
  K_dynamic: low                 # K cho G* và H*: low, high hoặc một số
gates:
  pcap_drop_max: 0.01
  saturation_reject_max: 0.05
  netem_rtt_tol_frac: 0.20
  netem_rtt_tol_ms_min: 5
  netem_loss_tol_abs: 0.02
  netem_skew_max_ms: 300         # mode both: lệch giờ áp lệnh giữa Edge và Cloud
  min_requests_per_run: 300
  min_requests_per_phase: 60
  min_flows_per_class: 100
  label_coverage_min: 0.95
  pairing_coverage_min: 0.95
  auroc_min: 0.7
  repeat_dmr_spread_max: 0.03
datasets:
  BEN:  {pcap: BEN.pcap, slice_s: 300, label_mode: file, label: benign}
  ATK1: {pcap: Uploading_Attack.pcap, slice_s: 300, label_mode: file, label: attack}
  ATK2: {pcap: ATK2.pcap, slice_s: 300, label_mode: file, label: attack}
  # label_mode: file, attacker_ip (thêm attacker_ips: [...]) hoặc table (thêm table: duong_dan.csv)
policies:
  P: {PROIDS_DECISION_MODE: auto,         PROIDS_FORCE_ROUTE: auto}
  R: {PROIDS_DECISION_MODE: risk_only,    PROIDS_FORCE_ROUTE: auto}
  L: {PROIDS_DECISION_MODE: latency_only, PROIDS_FORCE_ROUTE: auto}
  # dành sẵn, v1 không chạy: B_EDGE (force_route: edge), B_CLOUD (force_route: cloud)
dynamic:
  phase_len_s: 60                # G3, G5
  g6: {low_ms: 10, high_ms: 100, half_period_s: 30, cycles: 4, shape: square}
faults:
  H5: {method: blackhole, pre_s: 60, fault_s: 60}
  H6: {cpu_load_pct: 80, workers: auto, nice: 0, pre_s: 60, fault_s: 60}
analysis:
  window_s: 15
  hop_s: 5
  min_n_per_window: 10
  ref_window_s: 20
  confirm_windows: 3
  delta_offload: 0.10
  delta_dmr: 0.05
  delta_min_dmr: 0.05
  flip_hysteresis: 0.10
  bootstrap_B: 2000
```

**Hồ sơ máy.** Cùng một file, chỉ vài tham số đổi theo máy. Cột giá trị là dự kiến, quyết định bằng đo ở Phase 0.

| Tham số | VM 1 vCPU (Cường) | Máy lớn (Huân) |
| --- | --- | --- |
| `K_high` | thấp (khoảng 2–4) | cao hơn (khoảng 8–16) |
| `reboot_edge_every_n_runs` | 20 | 0, bật nếu thấy suy giảm |
| `faults.H6.workers` | 1 | bằng số vCPU |
| các tham số còn lại | giống nhau | giống nhau |

Không chạy hai run song song, và đóng các ứng dụng nặng trên máy host trong lúc đo.

---

## 4. Policy

| Policy | Biến môi trường | M3 gọi | λ_r / λ_t / λ_b | Cost M4 tính |
| --- | --- | --- | --- | --- |
| P | `PROIDS_DECISION_MODE=auto` | risk + latency | 1.0 / 1.0 / 0.1 (theo config) | risk + latency + truyền |
| R | `PROIDS_DECISION_MODE=risk_only` | chỉ risk | 1.0 / 0 / 0 | risk |
| L | `PROIDS_DECISION_MODE=latency_only` | chỉ latency | 0 / 1.0 / 0 | latency |

- Mọi run đặt `PROIDS_FORCE_ROUTE=auto`.
- Kiểm tra mỗi run: trong `m4_decisions.jsonl`, `decision_context.policy_runtime.decision_mode` đúng và `predictors_invoked` khớp (R = risk, L = latency, P = cả hai) ở ít nhất 99% bản ghi không bị reject sớm. Sai thì run không hợp lệ.
- Reject `deadline_expired_before_dispatch` là do chờ hàng đợi trước M4, không phụ thuộc policy. Nếu hệ thống bão hoà, phần lớn miss thuộc loại này và khác biệt P/R/L bị nén. Phase 0 phải chọn điểm vận hành không bão hoà (mục 8).
- Latency predictor hiện là v0 (GBM, train trên dữ liệu tự sinh). `latency_predictor_exceedance` của edge đã quan sát ở 46–62%. Mọi kết quả gắn nhãn "predictor v0", ghi exceedance của từng run. Khi train lại predictor thì chạy lại ma trận.

---

## 5. Dataset và nhãn

### 5.1 Yêu cầu cho mỗi slice

| Yêu cầu | Mặc định | Lý do |
| --- | --- | --- |
| Giao thức | IPv4 TCP/UDP | Parser chỉ xử lý loại này (`[LIVE] IPv4 TCP/UDP only`). Pcap chủ yếu ICMP (ví dụ `DDoS-ICMP_Flood.pcap`) gần như không sinh flow |
| Độ dài `slice_s` | 300 s ở K = 1 | G3/G6 cần ~240 s phase, flow còn ra thêm tới 120 s sau |
| Số flow | ≥ `min_requests_per_run` (300) ở K đã chọn | đủ để tính p95 và DMR |
| Cỡ | BEN và ATK cùng cỡ số flow (±30%) | so DMR/latency công bằng giữa dataset |
| Cố định | cùng slice, cùng sha256 cho mọi policy và kịch bản | so sánh cặp |
| Hai lớp trong một run | slice ATK có cả flow benign và attack, mỗi lớp ≥ `min_flows_per_class` | xem 5.3 |

Kiểm bằng `capinfos <file>` (độ dài, số gói) trước khi đưa vào slot.

### 5.2 Vì sao chấm nhãn offline và lưu NDJSON

Trong thực tế flow live không có nhãn, nên nhãn chỉ dùng để chấm điểm và không đi vào M1–M5. Hiện `m5_requests.csv` có `true_label` rỗng và không có 5-tuple (`source_row_index` luôn bằng 0). Vì vậy mỗi run phải lưu NDJSON thô: dùng `proids-edge-on-tee`, bản sao của `proids-edge-on` có thêm `tee $LOG_DIR/flows.ndjson` giữa LiveCapture và M5, đồng thời dịch chỉ số `PIPE_STATUS` để phần kiểm tra mã thoát vẫn đúng. Không sửa file gốc.

CSV nhãn của CIC IoT 2023 không có khoá flow. `Uploading_Attack.pcap.csv` có 1252 dòng trong khi CICFlowMeter phát ra khoảng 550–1900 flow tuỳ run, và 12,939 gói / 10 ≈ 1294 gợi ý mỗi dòng là một cửa sổ cỡ 10 gói (chưa xác nhận). Vì vậy không nối được theo flow bằng CSV này.

### 5.3 Chế độ nhãn (`label_mode`)

| Chế độ | Quy tắc | Dùng khi |
| --- | --- | --- |
| `file` | mọi flow của slice nhận nhãn của slice (BEN = benign, ATK = attack) | slice thuần một lớp |
| `attacker_ip` | attack nếu IP nguồn hoặc đích thuộc `attacker_ips`, ngược lại benign | slice trộn, biết IP kẻ tấn công |
| `table` | tra bảng ngoài (khoá flow → nhãn) | khi có nhãn mức flow |

Quy tắc đi kèm:

- **Khoá nối NDJSON ↔ `m5_requests.csv`** là thứ tự dòng. Giả thuyết: hậu tố số của `request_id` (ví dụ `_req_000800`) bằng chỉ số dòng NDJSON. P0.3 kiểm tra. Khi M1 có ingress drop hoặc không khớp, chỉ nối phần khớp và báo `label_coverage` (ngưỡng ≥ 0.95).
- **Điều kiện để F1 có nghĩa.** F1 cần cả hai lớp trong cùng một run. Với `file` trên slice thuần attack, mọi flow là positive, FP = 0, và F1 = 2R/(1+R) chỉ là hàm đơn điệu của recall. Vì vậy: (a) ưu tiên slice ATK trộn benign và attack, dùng `attacker_ip` hoặc `table`; hoặc (b) tạm thời gộp run BEN và run ATK cùng (scenario, policy, rep) để tính F1 gộp. Cách (b) chỉ có ở các ô có cả BEN lẫn ATK (A và B5). TAR và recall hợp lệ ở mọi chế độ.
- **BEN cho FPR sạch** và tỉ lệ benign đúng hạn. Trong slice ATK thuần, "attack" có thể lẫn flow nền benign, nên TAR là cận dưới.
- **Ngoài phân phối.** Model train trên CICIDS2017 (77 đặc trưng CICFlowMeter), còn traffic CICIoT 2023 là dữ liệu ngoài phân phối. P0.7 đo AUROC. Nếu không đạt thì chỉ báo cáo metric hệ thống (DMR, offload, latency) và ghi rõ không kết luận về chất lượng phát hiện. Slot dataset không gắn với một bộ cụ thể: đổi sang pcap trong phân phối không phải đổi gì khác.

### 5.4 Quyết định dùng CICIoT 2023 (v1)

**Bối cảnh.** Model risk và latency trong v0 được train trên CICIDS2017 với bộ 77 đặc trưng CICFlowMeter. Traffic CICIoT 2023 là dữ liệu ngoài phân phối (OOD — out-of-distribution). Lý do chọn: không tìm được bộ nào khác vừa phù hợp (IPv4 TCP/UDP, có slice đủ dài, có cả benign và attack) vừa có sẵn để chạy ngay.

**Hệ quả và cách xử lý:**

- **Chất lượng phát hiện tuyệt đối có thể thấp.** Đây là kỳ vọng, không phải lỗi. P0.7 đo AUROC của `probability_attack` trên flow hoàn thành.
- **Nếu AUROC ≥ `auroc_min` (0.7)**: báo cáo đầy đủ F1, on-time F1, TAR, FPR, và hệ thống metrics.
- **Nếu AUROC < 0.7**: báo cáo **chỉ system metrics** (DMR, offload ratio, edge ratio, reject ratio, total latency p50/p95, pre-decision p50/p95, adaptation time). Ghi rõ trong paper: "risk predictor v0 không tách được hai lớp trên CICIoT 2023; kết luận về chất lượng phát hiện không đưa ra; kết luận về routing behavior dựa trên các system metrics."
- **Nếu AUROC < 0.5 (tệ hơn random)**: ghi rõ trong paper và xem xét train lại risk predictor trước khi so sánh P vs R.
- **Không loại bỏ kết quả** chỉ vì AUROC thấp. Mọi kết quả vẫn được báo cáo, với nhãn "predictor v0, ngoài phân phối".

**Ghi chú thiết kế.** Slot dataset không gắn với một bộ cụ thể. Nếu sau này tìm được pcap trong phân phối hoặc train lại risk predictor, có thể đổi `datasets.<slot>.pcap` mà không phải thay đổi gì khác trong script. Quyết định dùng CICIoT 2023 chỉ ở v1 và có thể thay đổi.

---

## 6. Kịch bản mạng và lỗi

### 6.1 Quy ước chung

- **Hai chế độ**, chọn bằng `netem.mode` (hoặc `--netem-mode` cho từng run) và chuyển qua lại được:
    - `both` (**mặc định**): shape chiều ra (egress) của cả Edge và Cloud, mỗi bên ở interface giữ IP dữ liệu của nó (hiện là `enp0s9` ở cả hai VM). Mô phỏng link đối xứng. Cần `sudo tc` trên Cloud.
    - `edge_egress`: chỉ shape egress của Edge (Edge→Cloud), Cloud→Edge giữ nguyên. Không cần quyền trên Cloud, nhưng là link bất đối xứng.
- **Tham số kịch bản viết ở mức link**: delay D là RTT thêm, jitter J là jitter của RTT, loss p là xác suất mất gói (đơn vị link, xem bảng quy đổi ở 6.2), rate R là tốc độ mỗi chiều. Script quy đổi sang lệnh netem của từng bên theo bảng ở 6.2.
- **Không đụng `enp0s8` (mạng quản lý) và `enp0s3` (NAT).** Edge điều khiển Cloud (SSH, `tc`) qua `cloud_ctrl_host`, không qua 10.10.0.x, vì đường đó bị netem làm nhiễu. Dùng SSH ControlMaster (`ssh_control_persist_s`) để lệnh tới Cloud nhanh và ổn định.
- **Mỗi bên chỉ một qdisc `netem`.** Tạo bằng `tc qdisc replace dev $IF root netem <tham số>`. Đổi giữa chừng bằng `tc qdisc change` (đổi tại chỗ, giữ hàng đợi). Không dùng `replace` giữa chừng vì nó huỷ qdisc và làm rớt các gói đang xếp. Kịch bản A cũng cài netem rỗng để mọi run có cùng overhead.
- **Mode `both`:** scheduler gửi lệnh tới Edge và Cloud cùng lúc và ghi mốc riêng của từng bên vào `netem_timeline.jsonl`. Lệch giữa hai bên phải ≤ `netem_skew_max_ms` (V6).
- **Gỡ** bằng `tc qdisc del dev $IF root` ở mọi bên đang bật, luôn nằm trong khối cleanup (kể cả khi Ctrl-C). Preflight kiểm cả Edge và Cloud, vì qdisc sót trên Cloud làm sai run kế tiếp.
- **Jitter** ở mức link J ≤ D/2, `distribution normal`. Phần đuôi âm bị cắt về 0 nên jitter thực hơi thấp hơn danh nghĩa. Jitter có thể đảo thứ tự gói, TCP xử lý được.
- **Nhiễu nền**: ping Edge–Cloud chưa shape đã có spike 12–14 ms (mdev 3–5 ms). Vì vậy jitter thấp C1 chọn 20 ms để vượt nền. RTT nền được đo lại mỗi phiên (P0.8).
- **Không trộn hai mode** giữa các rep của cùng một cell, và không gộp kết quả của hai mode khi so sánh (mục 14).

**Neo thời gian (anchor).** Phase đầu của kịch bản được áp từ lúc bắt đầu run, trước replay. Các phase sau có `t_s` tính từ anchor. Với `anchor_mode: arrivals`, scheduler đọc `m2_monitoring.jsonl` (M2 ghi mỗi 500 ms, có `total_arrivals` và `timestamp_mono`) và đặt anchor = `timestamp_mono` của mẫu đầu tiên có `total_arrivals ≥ anchor_arrivals`. Lý do: flow ra trễ so với replay tới 120 s, nên mốc replay không phải mốc request đến. Mỗi lần đổi, scheduler ghi vào `netem_timeline.jsonl`: `t_mono`, `t_epoch`, `anchor_mono`, `offset_s`, lệnh, mã thoát. Mọi phân tích động tính theo `t0_mono − anchor_mono`.

**Định dạng `scenarios.yaml`** (mỗi kịch bản là danh sách phase; tham số ở mức link nên cùng một file chạy được cả hai mode, script tự quy đổi):

```yaml
B5: {phases: [{t_s: 0, delay_ms: 200}]}
C4: {phases: [{t_s: 0, delay_ms: 200, jitter_ms: 80}]}
F3: {phases: [{t_s: 0, delay_ms: 200, jitter_ms: 80, loss_pct: 5, rate: 1mbit}]}
G3: {phases: [{t_s: 0, delay_ms: 10}, {t_s: 60, delay_ms: 50}, {t_s: 120, delay_ms: 100}, {t_s: 180, delay_ms: 200}]}
H6: {phases: [{t_s: 0}], fault: H6}
# netem_raw (tuỳ chọn, trong một phase): chuỗi tham số netem áp nguyên văn lên mọi bên đang bật, không quy đổi
```

### 6.2 Kịch bản tĩnh

Mỗi kịch bản ghi ở mức link. Script quy đổi sang lệnh `tc qdisc replace dev $IF root netem <tham số>` cho từng bên:

| Tham số (mức link) | `edge_egress`: lệnh ở Edge | `both`: lệnh ở mỗi bên (Edge và Cloud) |
|---|---|---|
| delay D | D | D/2 |
| jitter J | J | J/√2 (hai nguồn độc lập cộng lại thành J) |
| loss p | p | `per_direction` (mặc định): p mỗi chiều, khứ hồi ≈ 1 − (1 − p)². `round_trip`: 1 − √(1 − p) mỗi chiều, khứ hồi = p |
| rate R | R | R mỗi chiều |

Ví dụ C4 (D = 200 ms, J = 80 ms):

```
edge_egress → chỉ Edge:       netem delay 200ms 80ms distribution normal
both        → Edge và Cloud:  netem delay 100ms 56.6ms distribution normal   (mỗi bên)
```

Với loss, D3 (p = 5%) cho khứ hồi 5% ở `edge_egress` nhưng khoảng 9.75% ở `both` với `per_direction`. Vì vậy hai chế độ không so sánh trực tiếp được ở các kịch bản có loss (mục 14).

| ID | Mô tả | D (ms) | J (ms) | p (%) | R | Mục đích |
|---|---|---|---|---|---|---|
| A | Lý tưởng | 0 | 0 | 0 | không | Cả hai route khả thi; chỉ risk phân biệt P với L |
| B3 | RTT +100 ms | 100 | 0 | 0 | không | Cloud chỉ kịp với deadline dài (120–180 ms), không kịp nhóm ngắn (≤ 60 ms): kiểm tra chọn lọc theo deadline |
| B5 | RTT +200 ms | 200 | 0 | 0 | không | Cloud gần như không bao giờ kịp: R vẫn offload theo risk, P và L ở edge |
| C1 | Jitter thấp | 50 | 20 | 0 | không | Độ nhạy với phương sai RTT (EMA α = 0.3 chậm hơn jitter) |
| C4 | Jitter cao, RTT cao | 200 | 80 | 0 | không | Như B5 cộng đuôi lớn |
| D3 | Mất gói 5% | 0 | 0 | 5 | không | TCP retransmit tạo đuôi ≥ 200 ms (RTO tối thiểu). M4 không mô hình hoá loss |
| E1 | 100 Mbit | 0 | 0 | 0 | 100 mbit | Đối chứng: không nghẽn, kỳ vọng ≈ A |
| E3 | 1 Mbit | 0 | 0 | 0 | 1 mbit | Serialization ~21 ms cho mỗi request offload (2.64 KB). Xem M2 và P có thấy không (HY6) |
| E4 (tuỳ chọn) | 256 kbit | 0 | 0 | 0 | 256 kbit | ~82 ms mỗi request, nghẽn rõ |
| F1 | Kết hợp, thường | 50 | 20 | 0.5 | 20 mbit | Điều kiện WAN điển hình |
| F2 | Kết hợp, xấu | 100 | 40 | 2 | 5 mbit | Xấu vừa: RTT cao, loss vừa, băng thông thấp |
| F3 | Kết hợp, rất xấu | 200 | 80 | 5 | 1 mbit | M2 có thể đánh dấu `cloud_service_ok=false` (probe timeout 1 s). Ghi lại tỉ lệ thời gian cờ này sai |

### 6.3 Kịch bản động

| ID | Lịch (offset từ anchor) | Ghi chú |
| --- | --- | --- |
| G3 | delay 10 → 50 → 100 → 200 ms, mỗi phase `phase_len_s`; phase cuối kéo dài tới hết run | HY3 |
| G5 | delay 200 → 10 ms, mỗi phase `phase_len_s`; phase cuối kéo dài tới hết run | HY3 |
| G6 | sóng vuông 10 ↔ 100 ms, nửa chu kỳ 30 s, 4 chu kỳ. Tuỳ chọn `shape: random_walk` theo seed | HY5 |

Mỗi phase phải có ≥ `min_requests_per_phase` request (P0.11).

### 6.4 Lỗi

| ID | Nền mạng | Lịch | Cách thực hiện |
| --- | --- | --- | --- |
| H5 mất cloud | A | bật tại `pre_s`, tắt sau `fault_s`, quan sát tới hết run | **Mặc định `blackhole`**: `sudo iptables -I OUTPUT 1 -d 10.10.0.2 -p tcp --dport 5050 -j DROP`, gỡ bằng `-D`. **Tuỳ chọn `cloud_stop`**: SSH chạy `proids-cloud-off`, rồi bật lại bằng `tmux new -d -s cloud proids-cloud-on`. Chọn ở P0.10 |
| H6 ép CPU Edge | A | như H5 | `stress-ng --cpu 0 --cpu-load 80 --timeout 60s` (cpu 0 = mọi vCPU), có thể thêm `nice` |

**Lưu ý H5:** `blackhole` làm TCP backoff, nên thời gian hồi phục đo được gồm cả backoff (RTO có thể lên hàng chục giây sau 60 s mất gói). `cloud_stop` còn cần biết M5 có tự kết nối lại khi Cloud trở lại không (chưa xác minh, thuộc P0.10). **Chốt v1: `blackhole` làm mặc định.** Nếu `cloud routes during fault > 0` hoặc `recovery_time > 30s` ở P0.10 thì ghi rõ trong `phase0_report.md` và có thể thử `cloud_stop` ở P0.10.

**Lưu ý H6:** trên Edge 1 vCPU, tải ép tranh chấp với toàn pipeline (M1–M5), không chỉ detector. Máy nhiều vCPU phải đặt `workers` bằng số vCPU thì mới so được. Ghi rõ điều này khi báo cáo.

### 6.5 Kiểm tra netem trước khi replay

Ping 100 gói (`-i 0.2`) từ Edge tới Cloud sau khi áp phase đầu:

| Đại lượng | Kỳ vọng | Dung sai |
|---|---|---|
| median RTT | RTT_nền + D (cả hai mode) | `max(netem_rtt_tol_frac × D, netem_rtt_tol_ms_min)` |
| mất gói khứ hồi | `edge_egress`: p. `both` với `per_direction`: 1 − (1 − p)². `both` với `round_trip`: p | `netem_loss_tol_abs` (100 gói chỉ phát hiện sai lệch lớn) |
| rate | `tc qdisc show` có `rate` đúng ở mọi bên đang bật | kiểm bằng `tc qdisc show` |
| trạng thái hai bên (mode `both`) | `tc qdisc show` trên Cloud (qua SSH) khớp lệnh vừa áp | khớp hoàn toàn |

RTT_nền lấy từ 50 ping với netem rỗng đo ở đầu phiên. Sai dung sai thì run không hợp lệ và không replay.

Giới hạn bám của M2: RTT được lấy bằng probe mỗi 500 ms qua EMA α = 0.3, nên nhanh nhất cũng cần vài giây để thấy một bước đổi. Đây là cận dưới của adaptation time.

---

## 7. Quy trình một run

| # | Bước | Ghi nhận |
| --- | --- | --- |
| 1 | **Preflight cả hai bên.** Edge: không còn tiến trình LiveCapture, `M5.run_m5`, `tcpreplay`, `stress-ng`; không còn qdisc hay rule iptables cũ; `loadavg1 / nproc ≤ load_max_per_vcpu` (chờ tối đa 5 phút). Cloud (qua SSH): không còn M5 server cũ (trừ khi H5 `cloud_stop` đang chạy); `tc qdisc show dev $CIF` không có `netem`; `iptables -S OUTPUT \| grep 5050` rỗng; SSH ControlMaster tới Cloud hoạt động; nếu `netem.mode == both` thì `ssh $CLOUD sudo -n true` phải thành công | `preflight.json` (bao gồm cả Cloud state: qdisc, iptables, ssh_ok, sudo_ok) |
| 2 | Cooldown `cooldown_s` |  |
| 3 | Áp phase đầu của netem (theo `netem.mode`), ping 100 gói tới Cloud, so với kỳ vọng (6.5). Nếu mode `both`, kiểm cả Cloud qdisc | `netem_verify.json` |
| 4 | Khởi động Edge với biến môi trường của policy, trong tmux (cần TTY vì `proids-edge-on` có `sudo -v </dev/tty`, không tách session). Bắt dòng `Log : <thư mục>` và chờ `[M5] READY` | đường dẫn `LOG_DIR` |
| 5 | Chờ `settle_s`. Bật monitor: `vmstat -t 1`, ping 1 Hz tới Cloud. Chụp `/proc/net/softnet_stat` và `ip -s link show v-ein` | `vmstat.log`, `ping.log`, `softnet_before` |
| 6 | Replay: ghi `t_replay_start` (mono và epoch), chạy `sudo ip netns exec gen tcpreplay -i v-gen --multiplier=K --loop=1 <pcap>`. Scheduler chạy song song, chờ anchor rồi thực hiện lịch phase/lỗi (mỗi lệnh `tc` tới Edge và Cloud, ghi mốc riêng của từng bên vào timeline) | `replay.log`, `netem_timeline.jsonl`, `fault_timeline.jsonl` |
| 7 | Sau replay chờ `post_wait_s` (scheduler vẫn chạy nếu lịch chưa xong), rồi `proids-edge-off`. Chờ dòng `PRO-IDS EDGE: PASS` (CICFlowMeter thoát mã 143 là bình thường), tối đa `edge_off_timeout_s` |  |
| 8 | **Teardown (luôn chạy, kể cả khi Ctrl-C hoặc lỗi ở bước trên, qua `try/finally` + signal handler cho SIGINT/SIGTERM):** gỡ netem trên **cả hai bên** (`tc qdisc del dev $IF root` trên Edge; `ssh $CLOUD sudo tc qdisc del dev $CIF root` trên Cloud nếu `netem.mode == both`); gỡ iptables H5 nếu đang bật; dừng stress-ng nếu đang chạy; dừng monitor; verify cleanup (`tc qdisc show dev $IF` trên Edge và `ssh $CLOUD tc qdisc show dev $CIF` trên Cloud không còn `netem`); chụp lại softnet và link; copy `LOG_DIR`; chạy kiểm tra hợp lệ; ghi `meta.json`. Nếu Ctrl-C xảy ra, vẫn phải hoàn tất dọn dẹp hai bên trước khi thoát | `teardown.json` (bao gồm cleanup verification) |
| 9 | Sau H5 kiểu `cloud_stop`, hoặc khi `cloud_outstanding ≠ 0`: khởi động lại Cloud trong tmux phiên `cloud` và chờ TCP 5050 |  |

`proids-replay-auto` làm tương đương bước 6 cho K = 1 (kèm các kiểm tra cô lập mạng và hỏi y/N, đọc từ stdin). Driver gọi tcpreplay trực tiếp để đặt được K, và tự thực hiện lại các kiểm tra: generator không có default route, `ip_forward = 0`.

`proids-edge-on` gọi `sudo -n` cho Java sau `sudo -v`; thông tin sudo mặc định hết hạn sau 15 phút, nên driver chạy vòng `sudo -n -v` mỗi 60 s, hoặc phiên lab cấu hình NOPASSWD cho `java`, `tc`, `ip`, `iptables`, `stress-ng`, `pkill`, và (cho Cloud) `tc` qua SSH không mật khẩu.

### 7.1 Kiểm tra hợp lệ của run

| Mã | Kiểm tra | Ngưỡng | Nếu sai |
| --- | --- | --- | --- |
| V1 | replay thoát mã 0 |  | invalid |
| V2 | pipeline PASS và M5 thoát mã 0 |  | invalid |
| V3 | `accounting_checks.passed` và `metrics_valid` |  | invalid |
| V4 | tỉ lệ drop pcap = `drop / recv` từ dòng `[PCAP] stats_rc=0 recv=R drop=D` trong `cicflowmeter.log` | ≤ `pcap_drop_max` | invalid |
| V5 | `policy_runtime` đúng (mục 4) |  | invalid |
| V6 | netem verify đạt; mọi bước lịch đã thực thi với lệch giờ ≤ 1 s; mode `both`: lệch giữa Edge và Cloud ≤ `netem_skew_max_ms` |  | invalid |
| V7 | số request ≥ `min_requests_per_run` |  | invalid |
| V8 | `cloud_outstanding_at_end = 0` |  | invalid |

Cảnh báo (không làm invalid, nhưng ghi vào kết quả): W1 bão hoà (reject `deadline_expired_before_dispatch` > `saturation_reject_max`; ở kịch bản A đây là điều kiện chặn của Phase 0); W2 phase thiếu request; W3 `label_coverage` dưới ngưỡng; W4 loadavg đầu run cao hoặc `mean_standardization_ms` > 15 ms (VM suy giảm); W5 `latency_predictor_exceedance`.

Run invalid được ghi `valid=false` cùng lý do, thư mục giữ nguyên, và chạy lại tối đa `max_retries` lần. Nếu V4 hoặc W4 lặp lại thì reboot Edge.

---

## 8. Phase 0 — hiệu chuẩn và các cổng

Chạy trước ma trận chính (~3–4 giờ). Kết quả ghi vào `phase0_report.md`: các số đã đo và quyết định `K_low`, `K_high`, `label_mode`, cách làm H5, cách diễn giải E1/E3. Chưa qua cổng thì không chạy ma trận.

**Quan trọng:** Phase 0 chỉ có gate về **tính hợp lệ và khả năng đo**. **Không có gate về hướng kết quả P vs R.** Nếu sau khi qua hết gate, ở B5 P không vượt R, ta vẫn chạy ma trận đầy đủ; đó là observation cần phân tích, không phải lỗi.

| ID | Việc | Tiêu chí |
| --- | --- | --- |
| P0.1 | Môi trường: tmux, sudo, SSH key Edge→Cloud qua `cloud_ctrl_host`, `nproc`, RAM, phiên bản, interface tự dò (`enp0s9`), không tiến trình lạ, `sudo -n true` trên Cloud (cho `netem.mode == both`) | `env_snapshot.json` đủ; mọi kiểm tra qua |
| P0.2 | Smoke: `proids-edge-on-tee`, replay 600 gói, K = 1, policy P, kịch bản A. Xác nhận `t0_mono` và `timestamp_mono` cùng đồng hồ, và flow bắt đầu ra từ lúc nào so với replay | pipeline PASS; `flows.ndjson` có dữ liệu |
| P0.3 | Nhãn: NDJSON có những trường nào (IP, port, protocol, timestamp), ánh xạ `request_id` ↔ dòng NDJSON, áp `label_mode` | số dòng NDJSON = `offered_requests`; `t0_mono` tăng theo dòng; `label_coverage` ≥ 0.95; mỗi lớp ≥ `min_flows_per_class` |
| P0.4 | Policy assert: ba run ngắn P, R, L | `policy_runtime` đúng như mục 4 |
| P0.5 | Điểm vận hành: P, A, ATK1, mỗi K ∈ {1, 2, 4, 8, 16} một run | `K_low` = 1 nếu qua cổng. `K_high` = K lớn nhất mà drop pcap ≤ 1% và reject trước hàng đợi ≤ 5%. Ghi flow/s đỉnh. Nếu K = 1 cũng không qua: giảm tải hoặc đổi máy |
| P0.6 | Lặp lại: P, A, ATK1, `K_low`, 3 lần | DMR (max − min) ≤ `repeat_dmr_spread_max`; số flow chênh ≤ 3% |
| P0.7 | Tách lớp: P, A, `K_low` trên slice có cả hai lớp (hoặc BEN cộng ATK1) | AUROC của `probability_attack` trên flow hoàn thành ≥ `auroc_min` (0.7). Kiểm cả `risk_edge`, `risk_cloud`. Nếu không đạt: **vẫn chạy ma trận**, nhưng chỉ báo cáo system metrics (xem §5.4). Ghi rõ trong `phase0_report.md` |
| P0.8 | Netem: áp từng kịch bản (không replay), ping 100 gói; đo RTT nền với netem rỗng; kiểm `distribution normal` dùng được; kiểm cả hai mode (`both` và `edge_egress`), đo skew giữa hai bên | đúng dung sai 6.5; skew ≤ `netem_skew_max_ms` |
| P0.9 | Băng thông và M2: không replay, áp `rate 1mbit` rồi `rate 256kbit` (30 s mỗi bước), đọc `rtt_ms` và `tau_hat_bps` trong `m2_monitoring.jsonl` | không pass/fail. Dự đoán `tau_hat_bps` gần như không đổi vì probe chỉ ~380 B. Kết quả quyết định cách diễn giải E1/E3 |
| P0.10 | Lỗi: H5 (`blackhole` mặc định; thử `cloud_stop` nếu `blackhole` fail), H6 | `cloud_service_ok` đảo sang false ≤ 10 s sau khi bật lỗi và về true sau khi gỡ; request cloud hoàn thành trở lại ≤ 60 s sau khi gỡ (nếu không: chọn `cloud_stop` hoặc ghi rõ M5 không tự kết nối lại); H6 đẩy `u_e` ≥ 80% |
| P0.11 | Phủ phase: từ run baseline của P0.5/P0.6, đếm request theo từng khoảng `phase_len_s` của thời gian đến (kể cả lag) | mỗi phase ≥ `min_requests_per_phase`; nếu không thì tăng `K_dynamic` hoặc kéo dài slice |

---

## 9. Ma trận chạy

| Tier | Nội dung | Số run | Mục đích |
| --- | --- | --- | --- |
| 1 | ATK1 × {A, B5, F3, G3, H6} × 3 policy × 3 rep | 45 | bằng chứng cốt lõi cho HY1–HY4 |
| 2 | ATK1 × {B3, G5, G6} + BEN × {A, B5}, × 3 policy × 1 rep | 15 | HY3, HY5, HY0 |
| 3 | ATK1 × {C1, C4, D3, E1, E3, F1, F2, H5} × 3 policy × 1 rep | 24 | độ phủ điều kiện mạng |
| 4 | ATK2 × {A, B5, F3, G3, H6} × 3 policy × 1 rep | 15 | tổng quát hoá sang dataset khác |
| 5 | Trục tải: ATK1 × {A, B5} ở `K_high` × 3 policy × 1 rep | 6 | ở tải thấp hàng đợi trống nên L gần như luôn chọn edge; cần tải để L khác đi |
| 6 (tuỳ chọn) | Các ô còn lại: BEN 14 kịch bản, ATK2 11 kịch bản | 75 | lấp đủ 144 ô (16 × 3 × 3) |

**Thời gian.** `T_run ≈ khởi động 45 s + settle 60 + slice/K + post_wait 150 + teardown 30 + kiểm tra 30 + cooldown 60`. Với slice 300 s và K = 1 là khoảng 11–12 phút. Tier 1 ≈ 8.5 giờ, Tier 2 ≈ 3 giờ, Tier 3 ≈ 4.5 giờ, Tier 4 ≈ 3 giờ, Tier 5 ≈ 1 giờ. Tổng ≈ 20 giờ cho 105 run, chia thành các phiên qua đêm; kết thúc từng khối thì dừng được và `--resume`.

**Thứ tự.** Chạy theo khối: mỗi khối là (tier, dataset, scenario, rep) gồm 3 policy, thứ tự policy xáo bằng `order_seed`; các khối cũng xáo trộn. Không chạy hết P rồi R rồi L, vì hiệu năng VM đã quan sát là trôi theo thời gian (`mean_standardization_ms` đi 6 → 11 → 22 ms qua ba run liên tiếp, chưa rõ nguyên nhân). Ghi `run_index` của phiên vào `meta.json` để kiểm tra trôi.

**Cách rút ngắn nếu cần:** giảm rep của Tier 1 xuống 2; bỏ C1, E1, D3 (gần giống A); tăng K lên 2 (ghi rõ đặc trưng thời gian bị nén).

---

## 10. Metric

### 10.1 Metric chính

Tất cả lấy từ `m5_summary.json` (phía Edge) hoặc tính offline từ `m5_requests.csv` cộng nhãn. Cột dùng: `status` (on_time, late_completed, rejected, dropped), `route`, `prediction`, `probability_attack`, `deadline_budget_ms`, `decision_reason`, `t0_mono`, `td_mono`, `result_mono`. Đọc CSV bằng `encoding=utf-8-sig` (có BOM) và xử lý trường hợp CSV rỗng (run không có request).

| Metric | Định nghĩa | Nguồn |
| --- | --- | --- |
| DMR | 1 − on_time / offered = (rejected + dropped + late_completed + lỗi) / offered. Tách thành reject_ratio, drop_ratio (execution drop), late_ratio | `summary.DMR`, `execution_outcomes` |
| Offload ratio | cloud / offered | `summary.offload_ratio` |
| Edge ratio | edge / offered | `summary.edge_ratio` |
| Reject ratio | rejected / offered. Offload + edge + reject = 1 (kiểm tra) | `policy_decisions.reject_ratio_of_offered` |
| Total latency p50, p95 | từ `t0_mono` đến `result_mono`, chỉ trên flow hoàn thành (ghi kèm n) | `summary.total_latency_ms` |
| Pre-decision p50, p95 | trên mọi flow (n = offered), gồm cả thời gian chờ ở M1. Chi phí riêng của quyết định xem `decision_overhead_ms` | `latency_statistics.pre_decision_ms` |
| TAR | số flow attack ∧ on_time ∧ prediction = attack, chia cho số flow attack được offer (mọi flow miss tính là thất bại) | offline |
| Recall_completed | trong flow attack đã hoàn thành (on_time hoặc late), tỉ lệ prediction = attack. Đo chất lượng phát hiện không phụ thuộc deadline | offline |
| F1_completed | F1 trên flow đã hoàn thành | offline |
| F1_ontime | F1 trên flow on_time | offline |
| F1_effective | F1 trên toàn bộ offered; flow miss tính là dự đoán benign (attack → FN, benign → TN) | offline |
| FPR, benign_on_time_rate | trên BEN hoặc flow benign: tỉ lệ dự đoán attack trong số đã hoàn thành; tỉ lệ benign đúng hạn | offline |
| Adaptation time | mục 11.3 | offline |

Ghi chú: `late_completed` hiếm (0 đến vài request mỗi run đã quan sát), hệ thống chủ yếu bỏ request quá hạn thay vì hoàn thành trễ. Vì vậy F1_ontime gần như bằng F1_completed, còn F1_effective và TAR mới phản ánh tác động của deadline. F1 chỉ có nghĩa khi run chứa cả hai lớp (5.3). Mã hoá của cột `prediction` (0/1 hay chuỗi) chưa xác nhận; script chuẩn hoá và P0.2/P0.3 kiểm tra.

### 10.2 Metric phụ và hiệp biến (ghi cho mọi run)

- DMR theo nhóm deadline: ngắn (≤ 60 ms, DNS/NTP/mDNS) và dài (≥ 120 ms, web/other), suy từ `deadline_budget_ms`. Nhóm ngắn chiếm 42–52% flow ở các run đã quan sát.
- `rtt_ms` của M2 (p50, p95 theo phase), tỉ lệ thời gian `cloud_service_ok = false`, `u_e` trung bình.
- `latency_predictor_exceedance` của edge và cloud.
- Tỉ lệ drop pcap, số flow/s đỉnh (bin 1 s theo `t0_mono`), reject theo lý do, `mean_standardization_ms`, loadavg đầu run, `run_index`, K, `label_coverage`, `pairing_coverage`.

---

## 11. Phân tích

### 11.1 Đơn vị và tổng hợp

Mỗi run cho một dòng trong `results_per_run.csv`. Tổng hợp theo cell bằng trung bình qua các rep hợp lệ, ghi kèm `n_rep`. Run không hợp lệ không vào thống kê nhưng vẫn nằm trong bảng với lý do.

### 11.2 So sánh cặp và thống kê

- Cặp so sánh: P với R, P với L. Ghép theo rep (cùng dataset, scenario, rep). Khi NDJSON có khoá flow thì ghép thêm theo flow (src, dst, sport, dport, proto, thời điểm bắt đầu); nếu không thì ghép theo thứ tự dòng và chỉ lấy phần giao. `pairing_coverage` ≥ 0.95, nếu không chỉ báo cáo mức run.
- Chỉ số nhị phân (on_time): McNemar trên flow ghép cặp. Chỉ số liên tục (latency): Wilcoxon signed-rank. CI 95% bằng bootstrap `bootstrap_B` lần, lấy mẫu lại theo rep.
- Với n = 3 rep, CI rộng và p-value không đủ làm bằng chứng đơn lẻ. Báo cáo effect size, hiệu của từng rep, và hướng nhất quán qua các rep.
- Chỉ HY1–HY4 là xác nhận. Mọi so sánh khác gọi là khám phá và không hiệu chỉnh đa so sánh.

### 11.3 Adaptation time (kịch bản G)

Cho mỗi bước chuyển tại `t_s` (đọc từ `netem_timeline.jsonl`, đổi sang `t0_mono − anchor_mono`) và mỗi chỉ số m ∈ {offload_ratio, DMR}:

1. **Loại bỏ requests trong ±`netem_skew_max_ms` quanh `t_s`** (mode `both`: skew giữa hai bên; mode `edge_egress`: vẫn loại bỏ để nhất quán). Đây là requests bị ảnh hưởng bởi trạng thái mạng hỗn hợp trong lúc đổi netem.
2. Dựng chuỗi cửa sổ trượt theo thời điểm đến (`t0_mono`): độ dài `window_s`, bước `hop_s`. Cửa sổ có ít hơn `min_n_per_window` request là NaN.
3. Giá trị tham chiếu `m_ref` = trung bình m trong `ref_window_s` cuối của phase mới (hoặc cuối run).
4. Adaptation time τ = khoảng từ `t_s` tới đầu cửa sổ đầu tiên mở ra một chuỗi `confirm_windows` cửa sổ hợp lệ liên tiếp có `abs(m − m_ref) ≤ δ` (δ = `delta_offload` hoặc `delta_dmr`). Không có chuỗi nào thì báo "không ổn định", kèm độ dài phase là giá trị bị cắt.
5. Báo thêm: `m_ref`, đỉnh DMR trong 30 s đầu sau bước chuyển, và diện tích vượt `∫ max(0, DMR(t) − DMR_ref) dt`.

**Diễn giải.** τ chỉ có nghĩa khi đi kèm mức ổn định. Policy không phản ứng với mạng (R) có `m_ref` chính là trạng thái xấu của nó, nên τ gần 0 dù chất lượng kém. Vì vậy chỉ số chính cho kịch bản động là bảng DMR và offload theo từng phase cùng HY3. τ chỉ là chỉ số phụ.

**G6.** Không dùng τ. Dùng: flip rate của offload (trạng thái cao khi offload_w lớn hơn median cộng nửa `flip_hysteresis`, thấp khi nhỏ hơn median trừ nửa ngưỡng đó, đếm số lần đổi trạng thái mỗi phút), phương sai của DMR theo cửa sổ, và độ trễ tương quan chéo giữa sóng vuông delay và offload_w.

### 11.4 Sự kiện lỗi (H5, H6)

| Đại lượng | Định nghĩa |
| --- | --- |
| detection_time (H5) | từ lúc bật lỗi tới mẫu M2 đầu tiên có `cloud_service_ok = false` |
| cloud_routes_during_fault (H5) | số request chọn route cloud trong lúc cờ trên sai (lý tưởng bằng 0) |
| DMR_fault, DMR_pre | DMR trong khoảng lỗi và trong khoảng trước lỗi |
| offload_shift (H6) | offload(trong lỗi) − offload(trước lỗi) |
| recovery_time | từ lúc gỡ lỗi tới cửa sổ đầu tiên bắt đầu một chuỗi `confirm_windows` có DMR trong `delta_dmr` của DMR_pre; với H5 ghi thêm lúc có request cloud hoàn thành đầu tiên sau khi gỡ |

### 11.5 Bảng và hình báo cáo

- Bảng chính: theo (kịch bản, policy), trung bình ± CI của DMR, TAR, offload, total p95, pre-decision p95. Một bảng riêng cho DMR theo nhóm deadline.
- Bảng giả thuyết: HY1–HY4 với hiệu, CI, và kết luận (giữ nguyên hoặc bác bỏ).
- Hình: cột DMR theo policy cho từng kịch bản; timeline offload và DMR theo cửa sổ kèm đường delay của netem (G3, G5, G6); timeline sự kiện H5/H6 kèm `cloud_service_ok` và `u_e`.
- Khi có baseline (B_EDGE, B_CLOUD) trong phiên bản sau: thêm biểu đồ Pareto TAR theo DMR.

---

## 12. Đầu ra

```
results_suite/<suite_id>/
  experiment.yaml, scenarios.yaml      # bản đóng băng lúc chạy
  env_snapshot.json                    # nproc, RAM, kernel, phiên bản, git hash repo, sha256 pcap/model/config
  phase0/                              # phase0_report.md và dữ liệu
  runs/<run_id>/
    meta.json                          # tham số, mốc mono và epoch, anchor, K, retry, valid, lý do, run_index
    edge/                              # bản copy LOG_DIR: m5_summary.json, m5_requests.csv, m4_decisions.jsonl,
                                       # m2_monitoring.jsonl, cicflowmeter.log, m5.log, flows.ndjson
    netem_timeline.jsonl, fault_timeline.jsonl, netem_verify.json, preflight.json
    ping.log, vmstat.log, softnet_before, softnet_after, replay.log
    teardown.json                      # bao gồm cleanup verification hai bên
    derived/requests_labelled.csv, derived/windows.csv
  aggregate/
    results_per_run.csv, results_per_cell.csv, paired_differences.csv
    dynamic_metrics.csv, event_metrics.csv, tables/*.md, figures/*.png
  logs/driver.log
```

`results_per_run.csv` có các cột: run_id, tier, dataset, scenario, policy, K, rep, run_index, valid, invalid_reasons, warnings, offered, dmr, reject_ratio, drop_ratio, late_ratio, offload_ratio, edge_ratio, tar, recall_completed, f1_completed, f1_ontime, f1_effective, fpr, benign_on_time_rate, total_p50, total_p95, predec_p50, predec_p95, decision_overhead_p50, dmr_short, dmr_long, rtt_p50, rtt_p95, exceedance_edge, exceedance_cloud, pcap_drop, label_coverage, flows_peak_per_s, mean_standardization_ms, loadavg_start, netem_mode.

---

## 13. Chạy thủ công

Chạy trong tmux. `proids-edge-on` cần TTY.

```bash
# IF là interface giữ 10.10.0.1 trên Edge; CIF là interface giữ 10.10.0.2 trên Cloud
IF=$(ip -o -4 addr show | grep 10.10.0.1 | awk '{print $2}')
echo $IF                                # phải ra enp0s9, không phải enp0s8
CLOUD=cuong@192.168.56.2                # SSH qua mạng quản lý, không qua 10.10.0.x
CIF=enp0s9                              # kiểm tra: ssh $CLOUD ip -br addr

# 1) Áp mạng. Ví dụ B5 (D = 200 ms)
#    mode both: mỗi bên D/2 = 100 ms
sudo tc qdisc replace dev $IF root netem delay 100ms
ssh -t $CLOUD sudo tc qdisc replace dev $CIF root netem delay 100ms
#    mode edge_egress: chỉ Edge, D = 200 ms
sudo tc qdisc replace dev $IF root netem delay 200ms
ping -c 20 10.10.0.2                    # RTT ≈ nền + 200 ms (cả hai mode)

# 2) Terminal 1: khởi động Edge với policy cần chạy (auto = P, risk_only = R, latency_only = L)
PROIDS_DECISION_MODE=risk_only PROIDS_FORCE_ROUTE=auto proids-edge-on-tee
#    đợi [M5] READY rồi chờ 60 s

# 3) Terminal 2: replay. K = 1 dùng script có sẵn (tự chờ 150 s rồi tắt Edge)
echo y | proids-replay-auto Uploading_Attack.pcap
#    K khác 1: tự gọi tcpreplay, rồi tự chờ và tắt
sudo ip netns exec gen tcpreplay -i v-gen --multiplier=4 --loop=1 ~/captures/Uploading_Attack.pcap
sleep 150; proids-edge-off

# 4) Kịch bản động: đổi giữa chừng bằng change, không dùng replace. Ví dụ đổi sang D = 50 ms
sudo tc qdisc change dev $IF root netem delay 25ms                  # mode both: D/2 mỗi bên
ssh -t $CLOUD sudo tc qdisc change dev $CIF root netem delay 25ms
#    mode edge_egress: chỉ lệnh Edge, với delay 50ms

# 5) Lỗi
sudo iptables -I OUTPUT 1 -d 10.10.0.2 -p tcp --dport 5050 -j DROP    # H5 bật (mặc định blackhole)
sudo iptables -D OUTPUT -d 10.10.0.2 -p tcp --dport 5050 -j DROP    # H5 gỡ
stress-ng --cpu 0 --cpu-load 80 --timeout 60s                         # H6

# 6) Dọn sau mỗi run (và trước khi đổi mode): gỡ cả hai bên
sudo tc qdisc del dev $IF root
ssh -t $CLOUD sudo tc qdisc del dev $CIF root
sudo iptables -S OUTPUT | grep 5050     # phải rỗng
ssh $CLOUD tc qdisc show dev $CIF       # phải không còn netem
```

Muốn đổi gì thì sửa ở đâu:

| Muốn | Sửa |
| --- | --- |
| tải nặng hơn | `load.K_*`, hoặc `--multiplier` của tcpreplay |
| link đối xứng hay bất đối xứng | `netem.mode` (`both` hoặc `edge_egress`), hoặc `--netem-mode` cho từng run |
| cách tính loss ở mode `both` | `netem.loss_basis`, `netem.jitter_split` |
| phase động dài hơn | `dynamic.phase_len_s`, hoặc `t_s` trong `scenarios.yaml` |
| RTT, loss, băng thông khác | `delay_ms`, `jitter_ms`, `loss_pct`, `rate` trong `scenarios.yaml` |
| thêm kịch bản | thêm một mục (danh sách phase) vào `scenarios.yaml` |
| dataset khác | `datasets.<slot>.pcap`, `slice_s`, `label_mode` |
| thêm baseline | thêm `B_EDGE` hoặc `B_CLOUD` vào `policies` |
| nới hoặc siết điều kiện hợp lệ | `gates.*` |
| cách ép CPU hoặc cách làm mất cloud | `faults.*` |
| ngưỡng adaptation | `analysis.*` |

---

## 14. Hạn chế đã biết

1. Testbed là VM trên máy host hạn chế. Số tuyệt đối (DMR, latency) chỉ có nghĩa trong testbed này. So sánh P/R/L hợp lệ vì mọi run cùng điều kiện. Trên Edge 1 vCPU, harness (tcpreplay, tc, monitor) dùng chung CPU với pipeline. Đã quan sát CPU Edge cạn khi replay nhanh (idle 0%, sys 80–95%, softirq ~60%).
2. Latency predictor là v0 (exceedance edge 46–62%). Kết quả P và L phụ thuộc vào nó.
3. Model train trên CICIDS2017; traffic CICIoT 2023 nằm ngoài phân phối. Chất lượng phát hiện tuyệt đối có thể thấp (P0.7). Xem §5.4.
4. Nhãn mức pcap hoặc IP, không phải nhãn mức flow (5.3).
5. Flow ra theo flow timeout 120 s nên timeline request lệch so với pcap, và đặc trưng phụ thuộc timeout. K > 1 nén Flow Duration và IAT, nên K phải ghi rõ và giữ cố định khi so sánh.
6. `tau_hat_bps` của M2 không đo dung lượng đường truyền: giá trị khớp với (bytes_sent + bytes_received) × 8 / RTT của probe ~380 B, nên là hàm nghịch của RTT. Do đó E1/E3 có thể không được M2 thấy (P0.9, HY6).
7. **Netem:**
    - **Mode `both` (mặc định)**: đối xứng, shape cả hai chiều. Khớp link thật hơn. Nhưng cần `sudo tc` trên Cloud (SSH qua mạng quản lý), và scheduler động phải sync hai bên (skew tolerance `netem_skew_max_ms`).
    - **Mode `edge_egress`**: chỉ shape Edge→Cloud. Không cần quyền Cloud. Nhưng là link bất đối xứng — phù hợp cho ADSL/4G (uplink chậm), không phù hợp cho Ethernet WAN.
    - **Hai mode không so sánh trực tiếp được ở các kịch bản có loss** (`per_direction` vs `round_trip` cho kết quả khứ hồi khác nhau).
    - **Rate ở mode `both` là symmetric** (mỗi chiều cùng rate). ADSL asymmetric (up 1 / down 10) cần `edge_egress` hoặc asymmetric rate (chưa hỗ trợ v1).
    - Alternative nếu không có sudo Cloud: `ifb` module + ingress redirect trên Edge (phức tạp hơn, chưa hỗ trợ v1).
8. Live capture không tất định: tập flow giữa các run có thể khác (drop pcap, flow bị tách hoặc gộp). Vì vậy ghép cặp theo phần giao.
9. Deadline là tổng hợp (service-aware, seed 2026), không phải deadline ứng dụng thật.
10. Hiệu năng VM đã quan sát suy giảm theo thời gian. Xử lý bằng xáo thứ tự, ghi `run_index`, và `reboot_edge_every_n_runs`.
11. M2 lấy mẫu mỗi 500 ms với EMA α = 0.3, nên độ phân giải thời gian của adaptation cỡ vài giây.
12. Kết nối TCP bền vững chịu loss và blackhole theo cách riêng (RTO backoff); H5 bị ảnh hưởng.
13. Hai VM chung một host nên tranh chấp tài nguyên host; không kiểm soát được.
14. Mode `both` cần `sudo` trên Cloud qua SSH. Nếu Cloud sudo có password hoặc SSH key chưa cấu hình, phải chuyển sang `edge_egress` và ghi rõ trong report.

---

## 15. Script cần viết và việc còn mở

### 15.1 Yêu cầu chung cho script

- Python 3.13 trong venv hiện có (pandas, numpy đã có; scipy là tuỳ chọn, thiếu thì tự cài đặt bootstrap).
- Không sửa mã dự án. Chỉ thêm `proids-edge-on-tee` (bản sao) và thư mục `suite/`.
- Chạy trong tmux, không tách session (cần TTY). Không chạy hai run song song.
- Mọi thao tác đổi hệ thống (tc trên cả hai bên, iptables, stress-ng, tiến trình) phải có cleanup trong `finally` hoặc signal handler, an toàn khi Ctrl-C, và preflight lần sau kiểm tra trạng thái sạch.
- `--dry-run` in mọi lệnh sẽ chạy. Mọi tham số và ngưỡng đọc từ `experiment.yaml`, không hard-code.
- Ghi thời gian bằng cả mono và epoch. Ghi JSON nguyên tử (file tạm rồi đổi tên). Hỗ trợ `--resume`.
- Hàm phân tích là hàm thuần, có test bằng dữ liệu giả (adaptation, ghép cặp, nối nhãn, trường hợp CSV rỗng).

### 15.2 Danh sách file

| File | Vai trò |
| --- | --- |
| `experiment.yaml`, `scenarios.yaml` | cấu hình (mục 3 và 6) |
| `proids-edge-on-tee` | bản sao `proids-edge-on` có `tee flows.ndjson`, dịch chỉ số `PIPE_STATUS` |
| `lib/netem.py` | áp, đổi, gỡ, kiểm netem; dispatcher cho 2 mode |
| `lib/faults.py` | H5 (`blackhole`, `cloud_stop`), H6 |
| `lib/scheduler.py` | anchor, lịch phase và lỗi, ghi timeline (cả hai bên khi `both`) |
| `lib/edge.py` | khởi động, chờ READY, tắt Edge, parse `Log`, PASS, `Results` |
| `lib/replay.py` | gọi tcpreplay với K, kiểm tra cô lập mạng |
| `lib/health.py` | preflight, monitor, snapshot (cả Edge và Cloud) |
| `lib/validity.py` | V1–V8 và W1–W5 |
| `run_one.py` | một run (nhận `--netem-mode` optional để override) |
| `run_matrix.py` | chọn tier, xáo khối, resume, **test selection** (xem 15.3) |
| `phase0.py` | các bước P0.x |
| `analysis/join_labels.py` | nối NDJSON với `m5_requests.csv` và nhãn |
| `analysis/aggregate.py`, `dynamic.py`, `stats.py`, `report.py` | mục 10–12 |

**`lib/netem.py` API** (cần implement):

```python
class NetemManager:
    def __init__(self, mode: str, edge_if: str, cloud_if: str | None,
                 ssh_target: str | None, config: dict):
        # mode ∈ {"both", "edge_egress"}
        # cloud_if, ssh_target chỉ cần cho mode="both"
        ...

    def apply(self, phase: dict) -> dict:
        """Áp một phase lên các bên. Trả về dict với:
        - commands_run: list of (host, cmd, exit_code)
        - timings: list of (host, t_mono_before, t_mono_after, t_epoch)
        - skew_ms: float (None nếu edge_egress)
        Quy đổi: delay D → D/2 (both) hoặc D (edge_egress);
                 jitter J → J/sqrt(2) (both, jitter_split=sqrt2) hoặc J;
                 loss p → theo loss_basis (per_direction: p mỗi bên;
                            round_trip: 1-sqrt(1-p) mỗi bên);
                 rate R → R mỗi bên.
        """
        ...

    def change(self, phase: dict) -> dict:
        """Giống apply nhưng dùng `tc qdisc change` thay vì `replace`.
        Không phá qdisc hiện có. Dùng cho dynamic phase transitions."""
        ...

    def reset(self) -> dict:
        """Gỡ netem trên các bên. Trả về dict với cleanup status."""
        ...

    def verify(self, phase: dict, ping_count: int = 100) -> dict:
        """Ping Edge → Cloud, so với kỳ vọng theo 6.5. Kiểm cả qdisc state
        trên Cloud nếu mode both."""
        ...

    def is_clean(self) -> dict:
        """Kiểm tra cả Edge và Cloud không còn netem. Dùng trong preflight."""
        ...

    def ping_baseline(self, ping_count: int = 50) -> float:
        """Đo RTT nền khi netem rỗng. Dùng ở đầu phiên (P0.8)."""
        ...
```

**`lib/scheduler.py`**: khi `mode == both`, mỗi phase transition phải gọi `netem.change(phase)` cho Edge và Cloud **cùng lúc**. Ghi mốc riêng `t_mono_edge`, `t_mono_cloud` vào `netem_timeline.jsonl`. Assert `|t_mono_edge − t_mono_cloud| ≤ netem_skew_max_ms`; nếu vượt, log warning (không fail run, nhưng đánh dấu trong `teardown.json`).

### 15.3 Test selection mode

`run_matrix.py` hỗ trợ chọn subset runs qua CLI. Mục đích: chạy nhanh một ô duy nhất để smoke test, hoặc chạy lại một scenario cụ thể, hoặc debug policy mà không cần chạy cả tier.

| Arg | Ý nghĩa | Ví dụ |
|---|---|---|
| `--tier N` | Chọn theo tier trong §9 | `--tier 1` |
| `--scenarios S1,S2,...` | Chọn theo scenario ID | `--scenarios A,B5,F3` |
| `--policies P1,P2,...` | Chọn theo policy ID | `--policies P,R` |
| `--datasets D1,D2,...` | Chọn theo dataset slot | `--datasets ATK1,BEN` |
| `--reps N,M,...` | Chọn rep cụ thể (1-indexed) | `--reps 1,2` |
| `--cells "D:S:Pol, ..."` | Explicit cells (override tất cả filter khác) | `--cells "ATK1:B5:P,ATK1:B5:R"` |
| `--netem-mode MODE` | Override `netem.mode` cho lần chạy này | `--netem-mode edge_egress` |
| `--dry-run` | In danh sách runs sẽ chạy, không thực thi | `--dry-run` |
| `--resume` | Skip runs đã `valid=true` trong bộ lọc hiện tại | `--resume` |

**Semantics:**

- Kết hợp giữa các filter theo **AND**: `--tier 1 --scenarios B5` = chỉ B5 trong tier 1.
- `--cells` **override tất cả** filter khác (kể cả `--tier`).
- Không có `--tier` và không có `--cells` → search toàn bộ các tier có sẵn (intersection với các filter khác).
- Không có filter nào → hành vi mặc định: cần `--tier` hoặc `--cells`, nếu không thì báo lỗi.
- Validation **fail fast** nếu scenario/policy/dataset không tồn tại trong `scenarios.yaml` / `policies` / `datasets`. Exit code khác 0.
- Nếu intersection rỗng → warn, in "Không có run nào", exit code 0.
- `--netem-mode` override `netem.mode` trong `experiment.yaml` cho phiên chạy này. Ghi vào `meta.json` mỗi run. Không sửa `experiment.yaml` trên đĩa.
- Trước khi chạy, in bảng:

```
Sẽ chạy: 12 runs
  tier:      [1]
  scenarios: [B5, F3]
  policies:  [P, R, L]
  datasets:  [ATK1]
  reps:      [1, 2]
  netem_mode: both

Run list:
  1_ATK1_B5_P_K1_r1
  1_ATK1_B5_R_K1_r1
  1_ATK1_B5_L_K1_r1
  1_ATK1_B5_P_K1_r2
  ...
```

- Với `--resume`: filter thêm `valid=true` từ `results_per_run.csv` của suite hiện tại (hoặc `meta.json` từng run). Chỉ skip run đã `valid=true` trong bộ lọc. Run invalid được chạy lại (đếm vào `max_retries`).
- Filter được log vào `meta.json` từng run dưới khoá `suite_filter`, để biết run được chọn thế nào (hữu ích khi trộn nhiều batch).
- Khi `--cells` có cell không tồn tại trong `scenarios.yaml`/`policies`/`datasets`, fail fast.

**Ví dụ sử dụng thực tế:**

```bash
# Smoke: 1 cell duy nhất
python run_matrix.py --scenarios B5 --policies R --datasets ATK1 --reps 1
# → 1 run, verify pipeline hoạt động

# Debug P vs R trên killer scenario
python run_matrix.py --scenarios B5,F3 --policies P,R --datasets ATK1 --reps 3
# → 2 scenarios × 2 policies × 3 reps = 12 runs

# Quick numbers: chỉ kill scenarios, 1 rep
python run_matrix.py --scenarios A,B5,F3,G3 --policies P,R,L --reps 1
# → 12 runs

# Full Tier 1
python run_matrix.py --tier 1 --resume
# → 45 runs (hoặc ít hơn nếu đã chạy)

# Dry-run để xem có bao nhiêu runs
python run_matrix.py --tier 1 --dry-run

# Explicit cells
python run_matrix.py --cells "ATK1:B5:P,ATK1:B5:R,ATK1:B5:L"

# Thử mode edge_egress trên 1 cell
python run_matrix.py --scenarios B5 --policies P --datasets ATK1 --reps 1 --netem-mode edge_egress
```

**Lưu ý khi test selection:**

- Nếu chạy subset của một tier rồi resume, các run khác trong tier vẫn còn trong bộ lọc ban đầu → cần chạy lại với bộ lọc rộng hơn để hoàn tất.
- Khi chạy `--netem-mode edge_egress` trong khi suite khác đã chạy `both`, các run được lưu trong cùng suite sẽ **trộn hai mode**. Đây là hành vi có chủ ý (ghi `netem_mode` vào `results_per_run.csv` và phân tích tách riêng). Cảnh báo khi in bảng: nếu suite đã có run khác mode, in dòng "CẢNH BÁO: suite hiện có X runs mode=both; lần chạy này mode=edge_egress".
- `--dry-run` không kiểm tra `valid=true` từ `--resume` (vì chưa chạy). Chỉ in run list sau khi áp filter.

### 15.4 Việc còn mở (chưa xác minh)

| # | Cần xác minh | Ở bước |
| --- | --- | --- |
| 1 | NDJSON có những trường nào; `request_id` ↔ dòng NDJSON | P0.3 |
| 2 | Mã hoá của `prediction`; `probability_attack` có đủ cho mọi flow hoàn thành | P0.2, P0.3 |
| 3 | Ở K = 1, flow thực sự bắt đầu ra từ lúc nào (có đúng ~120 s đối với UDP không) | P0.2 |
| 4 | M5 có tự kết nối lại Cloud sau sự cố không | P0.10 |
| 5 | `proids-cloud-on` chạy foreground: tmux phiên `cloud` qua SSH có đủ PATH và venv không | P0.1 |
| 6 | sudo không mật khẩu cho phiên lab; `stress-ng` đã cài; sudo trên Cloud cho `tc` | P0.1 |
| 7 | Dataset BEN và ATK2 chưa chốt; `attacker_ips` nếu dùng `attacker_ip`; slice ATK có đủ hai lớp không | trước P0.3 |
| 8 | Kết quả `tau_hat_bps` theo netem rate | P0.9 |
| 9 | VM còn suy giảm theo thời gian không | P0.6 |
| 10 | Mode `both`: Cloud có cấu hình SSH ControlMaster không, và `sudo -n true` có pass không | P0.1 |
| 11 | `netem_skew_max_ms = 300` có đủ cho dynamic phase transitions không (đo thực tế lần đầu ở P0.8) | P0.8 |

---

**Kết thúc v1.1.** Document này là đặc tả đầy đủ để sinh script tự động (§15.2) và hướng dẫn chạy tay (§13). Mọi tham số đều có mặc định trong §3; mọi quyết định thiết kế đều có lý do; mọi hạn chế đều được ghi rõ ở §14.