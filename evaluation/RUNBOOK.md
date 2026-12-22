# `RUNBOOK.md` — Hướng dẫn chạy PRO-IDS test suite

Lưu file dưới thành `~/proids/2017v2/test_suite/RUNBOOK.md`.

```markdown
# PRO-IDS Test Suite — Runbook v1.1

**Dành cho:** Cường (Edge VM `10.10.0.1`) + Cloud VM (`10.10.0.2`)
**Design ref:** PRO-IDS_Thiet_ke_thu_nghiem_PRL_v1.1.md
**Suite path:** `~/proids/2017v2/test_suite/`

---

## 0. BIG PICTURE — Thứ tự chạy

```
┌─────────────────────────────────────────────────────────────────┐
│ SETUP (làm 1 lần, ~15 min)                                      │
│   SSH key, sudoers, stress-ng, pcap                              │
│   ✔ Verify: phase0.py --step P0.1 → PASS                        │
└─────────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────────┐
│ PHASE 0 (~3-4h)                                                  │
│   P0.1 → P0.11 theo thứ tự                                       │
│   Mục đích: chốt K_low, K_high, label_mode, verify netem        │
│   Đầu ra: phase0_report.md                                       │
└─────────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────────┐
│ SMOKE TEST (~12 min, 1 run)                                      │
│   ATK1 × G3 × P — verify toàn pipeline                          │
│   Nếu fail → KHÔNG chạy Tier 1                                   │
└─────────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────────┐
│ TIER 1 (~9h, 45 runs, qua đêm)                                   │
│   ATK1 × {A,B5,F3,G3,H6} × {P,R,L} × {r1,r2,r3}                 │
│   → core evidence HY1-HY4                                        │
└─────────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────────┐
│ ANALYSIS (~10 min)                                               │
│   aggregate → dynamic → events → report                          │
│   Đầu ra: results_per_run.csv, tables, figures                   │
└─────────────────────────────────────────────────────────────────┘
                            ↓
┌─────────────────────────────────────────────────────────────────┐
│ TIER 2-5 (tuỳ thời gian, ~12h thêm)                              │
│   T2: B3/G5/G6 × ATK1 (12 runs)                                  │
│   T3: C1/C4/D3/E1/E3/F1/F2/H5 × ATK1 (24 runs)                  │
│   T4: ATK2 × 5 scenarios (15 runs)                               │
│   T5: K_high × A,B5 (6 runs)                                     │
└─────────────────────────────────────────────────────────────────┘
```

**Triết lý:** Mọi kết quả đều được báo cáo. **Không fail-fast về P vs R.** Phase 0 chỉ kiểm tra tính hợp lệ, không kiểm hướng kết quả.

---

## 1. SETUP (làm 1 lần)

### 1.1 Kích hoạt venv

```bash
cd ~/proids
source .venv-ad1-py313/bin/activate
cd ~/proids/2017v2/test_suite
```

### 1.2 Cài dependencies

```bash
# matplotlib (cho report.py)
pip install matplotlib

# scipy (optional, dùng cho Wilcoxon/t-CI; nếu thiếu sẽ fallback)
pip install scipy

# scapy (cho pcap slicing, B9)
pip install scapy
```

### 1.3 Install stress-ng (Edge VM, cần cho H6)

```bash
sudo apt-get install -y stress-ng
which stress-ng   # → /usr/bin/stress-ng
```

### 1.4 Cấu hình NOPASSWD sudo

**Trên Edge VM:**
```bash
# Xem path chính xác của tc, ip, iptables
which tc ip iptables java pkill stress-ng
# → vd: /usr/sbin/tc, /usr/sbin/ip, /usr/sbin/iptables, /usr/bin/java, /usr/bin/pkill, /usr/bin/stress-ng

# Ghi sudoers (thay path đúng nếu khác)
sudo tee /etc/sudoers.d/proids > /dev/null << 'EOF'
cuong ALL=(ALL) NOPASSWD: /usr/sbin/tc, /usr/sbin/ip, /usr/sbin/iptables, /usr/bin/stress-ng, /usr/bin/pkill, /usr/bin/java, /usr/bin/env
EOF
sudo chmod 0440 /etc/sudoers.d/proids

# Verify
sudo -n tc -V && echo "sudo tc OK"
sudo -n ip -V && echo "sudo ip OK"
```

**Trên Cloud VM** (nếu `netem.mode=both`):
```bash
ssh cuong@192.168.56.2
sudo tee /etc/sudoers.d/proids > /dev/null << 'EOF'
cuong ALL=(ALL) NOPASSWD: /usr/sbin/tc
EOF
sudo chmod 0440 /etc/sudoers.d/proids
sudo -n tc -V && echo "cloud sudo tc OK"
exit
```

### 1.5 Cấu hình SSH key Edge → Cloud

```bash
# Trên Edge VM
ls ~/.ssh/id_ed25519 2>/dev/null || ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519
ssh-copy-id cuong@192.168.56.2

# Verify không hỏi password
ssh -o BatchMode=yes cuong@192.168.56.2 "echo ok"
# → phải in "ok"
```

### 1.6 Chuẩn bị PCAPs

```bash
ls -la ~/captures/
# Cần ít nhất:
#   Uploading_Attack.pcap   (ATK1)
#   <attack_type2>.pcap     (ATK2, vd Backdoor_Malware.pcap)
```

**Verify pcap hợp lệ** (IPv4 TCP/UDP, ~300s, đủ flows):
```bash
capinfos ~/captures/Uploading_Attack.pcap | head -20
```

**BEN tạm disabled** (bug A5): `Uploading_Attack.pcap` là attack traffic, không thể gán benign. Muốn dùng BEN phải có pcap benign riêng hoặc `label_mode: attacker_ip`.

### 1.7 Verify setup — P0.1

```bash
cd ~/proids/2017v2/test_suite
python3 phase0.py --step P0.1
```

**Kỳ vọng PASS**:
```
[P0.1] Environment check
  nproc=1 load=0.08
  → PASS
[phase0] wrote .../phase0/p0_1.json
[phase0] P0.1: PASS
```

**Nếu FAIL**, output sẽ list cụ thể issue nào (thiếu sudo, ssh, pcap, tmux, etc.). Fix từng issue theo gợi ý trong output.

---

## 2. PHASE 0 (~3-4h)

**Nguyên tắc:** Chạy theo thứ tự P0.1 → P0.11. Ghi lại các quyết định vào `phase0_report.md`.

### 2.1 P0.1 — Environment ✅ (đã làm ở §1.7)

**Cost:** ~1 min
**Kết quả:** `phase0/p0_1_env.json`
**Gate:** PASS → tiếp tục

### 2.2 P0.8 — Netem verify (không cần cloud)

```bash
python3 phase0.py --step P0.8
```

**Cost:** ~15-30 min (10 scenarios × 100 ping mỗi cái)
**Kết quả:** `phase0/p0_8_netem.json`

**Test cái gì:** Apply phase 0 của từng scenario (B3, B5, C1, C4, D3, F1, F2, F3), ping 100 gói từ Edge → Cloud, verify RTT ≈ baseline + D ± tol.

**Kỳ vọng**:
```
[P0.8] Netem verify per scenario (ping only)
  Baseline ping (no netem, 50 packets)...
    baseline median=2.3 ms loss=0.0%
  B3: delay=100ms jitter=0ms loss=0% rate=None
    PASS: RTT expected≈102.3ms obs=102.8ms, loss exp=0% obs=0.0%
  B5: delay=200ms ...
    PASS: RTT expected≈202.3ms obs=203.1ms, ...
  ...
  → PASS
```

**Nếu FAIL** — kiểm tra:
- `netem.mode` trong `experiment.yaml`: `edge_egress` (không cần SSH) hoặc `both` (cần SSH)
- Nếu `both`: `ssh -o BatchMode=yes cuong@192.168.56.2 "sudo -n tc -V"` phải pass
- Nếu `edge_egress`: `sudo -n tc -V` trên Edge phải pass

### 2.3 P0.2 — Smoke test (1 run)

```bash
python3 run_one.py --dataset ATK1 --scenario A --policy P \
    --K 1 --rep 1 \
    --suite-dir ~/proids/2017v2/test_suite/results/phase0/p02 \
    --netem-mode edge_egress
```

**Điều kiện:** Cloud VM đang ON (`proids-cloud-on` trên Cloud)
**Cost:** ~10-12 min
**Kết quả:** `results/phase0/p02/runs/0_ATK1_A_P_Kc_r1/`

**Verify:**
```bash
RUN_DIR=~/proids/2017v2/test_suite/results/phase0/p02/runs/0_ATK1_A_P_Kc_r1
ls "$RUN_DIR"                   # → meta.json, validity.json, edge/, derived/
cat "$RUN_DIR/validity.json" | python3 -m json.tool | grep -E "valid|failed"
# → "valid": true, "failed_codes": []
```

**Checklist sau P0.2:**
- [ ] `flows.ndjson` tồn tại trong `edge/`
- [ ] `derived/windows.csv` tồn tại (nếu scenario A không có phase >0, có thể bỏ qua)
- [ ] `derived/requests_labelled.csv` tồn tại
- [ ] `validity.json` có `valid: true`

### 2.4 P0.3 — Label check

```bash
RUN_DIR=~/proids/2017v2/test_suite/results/phase0/p02/runs/0_ATK1_A_P_Kc_r1

# 1. Số dòng NDJSON ≈ offered_requests
wc -l "$RUN_DIR/edge/flows.ndjson"
python3 -c "import json; d=json.load(open('$RUN_DIR/edge/m5/m5_summary.json')); print('offered:', d['offered_requests'])"

# 2. Fields trong NDJSON
head -1 "$RUN_DIR/edge/flows.ndjson" | python3 -m json.tool | head -30
# → tìm keys: src_ip, dst_ip, request_id (tên có thể khác)

# 3. request_id mapping: suffix numeric == NDJSON line index
python3 << 'EOF'
import json, re
from pathlib import Path

run_dir = Path.home() / "proids/2017v2/test_suite/results/phase0/p02/runs/0_ATK1_A_P_Kc_r1"
# Load NDJSON lines
lines = (run_dir / "edge/flows.ndjson").read_text().splitlines()

# Load request_ids from CSV
import csv
with open(run_dir / "edge/m5/m5_requests.csv", encoding="utf-8-sig") as f:
    reader = csv.DictReader(f)
    rids = [r["request_id"] for r in reader][:20]

for rid in rids[:10]:
    m = re.search(r"_req_(\d+)$", rid)
    if not m:
        print(f"❌ {rid}: no numeric suffix"); continue
    idx = int(m.group(1))
    if idx < len(lines):
        rec = json.loads(lines[idx])
        rec_rid = rec.get("request_id", rec.get("id", "?"))
        match = "✓" if rec_rid == rid else "✗"
        print(f"{match} {rid} → NDJSON[{idx}] has request_id={rec_rid}")
EOF
```

**Kỳ vọng:** Tất cả `✓`, tức là `request_id` của `m5_requests.csv` row i có suffix numeric == i, và NDJSON line i có `request_id` khớp.

**Nếu không khớp:** liên hệ design team — có thể CICFlowMeter dùng request_id khác. Xem `source_row_index` trong `m5_requests.csv` (hiện đều = 0, sẽ phải dùng fallback).

**Quan trọng:** `label_coverage` = tỷ lệ rows join được với NDJSON. Check:
```bash
python3 -c "
import json
m = json.load(open('$RUN_DIR/derived/join_labels_meta.json'))
print('label_coverage:', m['label_coverage'])
print('n_matched:', m['n_matched'], '/', m['n_requests'])
"
# → phải ≥ 0.95 (design gate)
```

### 2.5 P0.4 — Policy assert

```bash
for pol in P R L; do
    python3 run_one.py --dataset ATK1 --scenario A --policy $pol \
        --K 1 --rep 1 \
        --suite-dir ~/proids/2017v2/test_suite/results/phase0/p04_$pol \
        --netem-mode edge_egress
done
```

**Cost:** ~36 min (3 runs)
**Mục đích:** Verify `policy_runtime` chính xác cho từng policy.

**Verify:**
```bash
for pol in P R L; do
    RUN_DIR=~/proids/2017v2/test_suite/results/phase0/p04_$pol/runs/0_ATK1_A_${pol}_Kc_r1
    python3 -c "
import json
v = json.load(open('$RUN_DIR/validity.json'))
v5 = v['checks']['V5_policy']
print(f'$pol: V5 passed={v5[\"passed\"]}  {v5[\"detail\"][:80]}')
"
done
# Kỳ vọng:
# P: V5 passed=True  matched X/Y (1.000); expected mode=auto, invoked=['latency', 'risk']
# R: V5 passed=True  matched X/Y (1.000); expected mode=risk_only, invoked=['risk']
# L: V5 passed=True  matched X/Y (1.000); expected mode=latency_only, invoked=['latency']
```

### 2.6 P0.5 — K calibration

**Đây là gate TỐN THỜI GIAN NHẤT** (~1h compute cho 5 runs).

```bash
for K in 1 2 4 8 16; do
    echo "=== K=$K ==="
    python3 run_one.py --dataset ATK1 --scenario A --policy P \
        --K $K --rep 1 \
        --suite-dir ~/proids/2017v2/test_suite/results/phase0/p05_K$K \
        --netem-mode edge_egress
done
```

**Quyết định K_low và K_high:**
```bash
for K in 1 2 4 8 16; do
    RUN_DIR=~/proids/2017v2/test_suite/results/phase0/p05_K$K/runs/0_ATK1_A_P_Kc_r1
    python3 -c "
import json
v = json.load(open('$RUN_DIR/validity.json'))
s = json.load(open('$RUN_DIR/edge/m5/m5_summary.json'))
v4 = v['checks']['V4_pcap_drop']
v7 = v['checks']['V7_requests']
print(f'K=$K: V4={v4[\"passed\"]} ({v4[\"detail\"][:50]}) | V7={v7[\"passed\"]} | offered={s[\"offered_requests\"]}')
"
done
```

**Quy tắc chọn:**
- **K_low** = 1 nếu K=1 pass (V4 ≤ 1% drop, V7 ≥ 300 requests)
- **K_high** = K lớn nhất pass cả V4 và V7 (thường 2-4 cho VM 1 vCPU)

**Ghi vào `experiment.yaml`:**
```bash
# Sửa load.K_high = <K_chosen>  (thay "auto")
nano ~/proids/2017v2/test_suite/experiment.yaml
# → sửa:
#   load:
#     K_low: 1
#     K_high: 4      # ← thay "auto" bằng K đã chọn
```

### 2.7 P0.6 — Repeatability (3 reps)

```bash
for r in 1 2 3; do
    python3 run_one.py --dataset ATK1 --scenario A --policy P \
        --K 1 --rep $r \
        --suite-dir ~/proids/2017v2/test_suite/results/phase0/p06 \
        --netem-mode edge_egress \
        --run-id "0_ATK1_A_P_Kc_r$r"
done

# Compare DMR spread
python3 << 'EOF'
import json
from pathlib import Path
dmrs = []
for r in [1, 2, 3]:
    p = Path.home() / f"proids/2017v2/test_suite/results/phase0/p06/runs/0_ATK1_A_P_Kc_r{r}/edge/m5/m5_summary.json"
    if p.exists():
        d = json.loads(p.read_text())
        dmrs.append(d["DMR"])
        print(f"rep {r}: DMR={d['DMR']*100:.2f}%  offered={d['offered_requests']}")

if dmrs:
    spread = max(dmrs) - min(dmrs)
    print(f"\nSpread: {spread*100:.2f}%  (gate: ≤ 3%)")
    print("PASS" if spread <= 0.03 else "FAIL — investigate VM drift")
EOF
```

**Gate:** DMR (max − min) ≤ 3%. Nếu fail → VM drift → thử `reboot_edge_every_n_runs` hoặc chạy lúc khác.

### 2.8 P0.7 — AUROC class separation

**Cần P0.6 output** (hoặc P0.2 với ATK1 nếu có data labelled).

```bash
python3 << 'EOF'
import json
from pathlib import Path
import pandas as pd
from sklearn.metrics import roc_auc_score

for r in [1, 2, 3]:
    csv_path = Path.home() / f"proids/2017v2/test_suite/results/phase0/p06/runs/0_ATK1_A_P_Kc_r{r}/derived/requests_labelled.csv"
    if not csv_path.exists():
        continue
    df = pd.read_csv(csv_path, encoding="utf-8-sig")
    if "true_label" not in df.columns or "probability_attack" not in df.columns:
        print(f"rep {r}: missing columns"); continue
    sub = df[df["true_label"].notna() & df["probability_attack"].notna()]
    if len(sub) < 100 or sub["true_label"].nunique() < 2:
        print(f"rep {r}: too few labelled or one class only")
        continue
    try:
        auroc = roc_auc_score(sub["true_label"].astype(int),
                              sub["probability_attack"].astype(float))
        print(f"rep {r}: AUROC={auroc:.3f}  (n={len(sub)})")
    except Exception as e:
        print(f"rep {r}: error {e}")
EOF
```

**Quyết định:**
- AUROC ≥ 0.7 → **PASS** → báo cáo F1, on-time F1, TAR
- 0.5 ≤ AUROC < 0.7 → **WARN** → chỉ report system metrics (§5.4)
- AUROC < 0.5 → **FAIL** → xem xét train lại risk predictor

**Ghi vào `phase0_report.md`:**
```bash
cat > ~/proids/2017v2/test_suite/results/phase0/phase0_report.md << 'EOF'
# Phase 0 Report — [DATE]

## Decisions

| Param | Value | Evidence |
|---|---|---|
| `K_low` | 1 | P0.5 pass |
| `K_high` | ? | P0.5 pass (max pass) |
| `netem.mode` | edge_egress | P0.8 pass |
| `label_mode` | file | P0.3 pass |
| AUROC class sep | ? | P0.7 (≥0.7 → report F1, else §5.4) |
| P0.6 spread | ? | (≤3% pass) |

## Notes
- P0.1: PASS
- P0.8: PASS (all 10 scenarios within tol)
- P0.2: flows.ndjson OK, label_coverage=?
- P0.3: request_id mapping ✓
- P0.4: V5 policy assert ✓
- P0.5: K sweep results — see p05_K*/runs/.../validity.json
- P0.6: DMR spread = ?%
- P0.7: AUROC = ?

## Recommendation
→ Proceed to smoke test if: P0.1, P0.8 PASS; P0.6 spread ≤ 3%; P0.7 documented
EOF
```

### 2.9 P0.9 — Bandwidth + M2 (tuỳ chọn)

Chỉ cần nếu muốn hiểu tại sao `tau_hat_bps` không phản ánh đúng rate limit.

```bash
# Apply rate 1mbit, đọc m2 log
sudo -n tc qdisc replace dev enp0s9 root netem rate 1mbit
sleep 30
# Read M2 log (cần chạy Edge trước — xem P0.2)
# (Chi tiết ở design §8 P0.9)
sudo -n tc qdisc del dev enp0s9 root
```

**Không pass/fail.** Ghi observations.

### 2.10 P0.10 — H5/H6 behavior

```bash
python3 run_one.py --dataset ATK1 --scenario H5 --policy P \
    --K 1 --rep 1 \
    --suite-dir ~/proids/2017v2/test_suite/results/phase0/p10_H5 \
    --netem-mode edge_egress

python3 run_one.py --dataset ATK1 --scenario H6 --policy P \
    --K 1 --rep 1 \
    --suite-dir ~/proids/2017v2/test_suite/results/phase0/p10_H6 \
    --netem-mode edge_egress
```

**Cost:** ~24 min (2 runs)
**Verify:** `fault_timeline.jsonl` có `fault_activate` + `fault_deactivate`. `cloud_service_ok` chuyển false sau ≤ 10s khi bật lỗi.

**Nếu H5 `blackhole` không detect được cloud_service_ok=false** → thử `cloud_stop` (sửa `experiment.yaml` `faults.H5.method: cloud_stop`).

### 2.11 P0.11 — Phase coverage

Từ P0.5 + P0.6 output:
```bash
python3 << 'EOF'
import json
from pathlib import Path
import pandas as pd

run_dir = Path.home() / "proids/2017v2/test_suite/results/phase0/p06/runs/0_ATK1_A_P_Kc_r1"
df = pd.read_csv(run_dir / "edge/m5/m5_requests.csv", encoding="utf-8-sig")
t0 = df["t0_mono"].min()
df["t_rel"] = df["t0_mono"] - t0

# For scenario A, only 1 phase (0s). Kỳ vọng ≥ 60 req trong [0, 300]
n_in_first_phase = len(df[df["t_rel"] < 300])
print(f"Requests in phase 0: {n_in_first_phase}  (min: 60)")
# For dynamic scenarios, count requests per phase_len_s
EOF
```

**Gate:** Mỗi phase ≥ `min_requests_per_phase` (60). Nếu fail → tăng `K_dynamic` hoặc kéo dài slice.

---

## 3. SMOKE TEST (~12 min, 1 run)

**Chạy TRƯỚC Tier 1.** Đây là lần chạy thật đầu tiên đầy đủ với dynamic scenario.

```bash
python3 run_matrix.py --cells ATK1:G3:P \
    --netem-mode edge_egress \
    --suite-dir ~/proids/2017v2/test_suite/results/smoke_g3
```

**Tại sao chọn G3:** Có dynamic phases (anchor, netem changes) → exercise scheduler. Nếu G3 pass, các scenario khác là subset.

**Cost:** ~12 min (slice 300s + wait + teardown)

### 3.1 Verify sau smoke (5 checks)

```bash
SUITE=~/proids/2017v2/test_suite/results/smoke_g3
RUN_DIR=$(ls -d $SUITE/runs/*/ | head -1)
echo "RUN_DIR=$RUN_DIR"

# Check 1: anchor_set present?
echo "=== Check 1: anchor_set ==="
grep anchor_set "$RUN_DIR/netem_timeline.jsonl" | head -1
# → expect: {"event": "anchor_set", "anchor_mono": ...}

# Check 2: 3 netem_change events (G3 has 3 transitions: t=60, 120, 180)
echo "=== Check 2: netem_change count ==="
grep -c '"event": "netem_change"' "$RUN_DIR/netem_timeline.jsonl"
# → expect: 3

# Check 3: flows.ndjson has data
echo "=== Check 3: flows.ndjson ==="
wc -l "$RUN_DIR/edge/flows.ndjson"
# → expect: > 0, ideally ≥ 300

# Check 4: request_id mapping
echo "=== Check 4: request_id mapping ==="
head -3 "$RUN_DIR/edge/m5/m5_requests.csv" | cut -d',' -f1-4,31-33
# → xem: request_id, source_row_index, ... (source_row_index = ?)

# Check 5: validity
echo "=== Check 5: validity ==="
python3 -c "
import json
v = json.load(open('$RUN_DIR/validity.json'))
print('valid:', v['valid'])
print('failed:', v['failed_codes'])
for k, c in v['checks'].items():
    print(f'  {k}: passed={c[\"passed\"]}  {c[\"detail\"][:60]}')
"
# → expect: valid=True, failed=[]
```

**Nếu TẤT CẢ 5 pass** → sẵn sàng Tier 1.

**Nếu FAIL:**
- Check 1 fail (no anchor) → xem `meta.json` `valid=false, error=...`, debug `scheduler._wait_for_anchor`
- Check 5 fail V6 → xem `validity.json` details, debug netem verify
- Check 5 fail V5 → policy_runtime mismatch
- Check 3 fail (no flows.ndjson) → `proids-edge-on-tee` không tạo file — check `edge_output.log`

---

## 4. TIER 1 (~9h, 45 runs)

**Chạy qua đêm.** Đảm bảo:
- Cloud VM ON
- Host không chạy app nặng
- Terminator/screen chạy để không bị kill khi SSH out

```bash
# Tạo tmux session để survive
tmux new -s tier1
cd ~/proids/2017v2/test_suite
source ~/proids/.venv-ad1-py313/bin/activate

# Chạy Tier 1
python3 run_matrix.py --tier 1 \
    --netem-mode edge_egress \
    --suite-dir ~/proids/2017v2/test_suite/results/tier1 \
    2>&1 | tee /tmp/tier1.log
```

**Detach tmux:** `Ctrl+B, D`
**Reattach:** `tmux attach -t tier1`

### 4.1 Resume nếu gián đoạn

Nếu interrupt (Ctrl-C, SSH drop, reboot):

```bash
# Khi reattach
tmux attach -t tier1
# Hoặc tạo session mới
cd ~/proids/2017v2/test_suite
source ~/proids/.venv-ad1-py313/bin/activate

# Resume — bỏ qua runs đã valid=true
python3 run_matrix.py --tier 1 --resume \
    --netem-mode edge_egress \
    --suite-dir ~/proids/2017v2/test_suite/results/tier1
```

**`--resume` bắt buộc có `--suite-dir`** (bug A6a) — nếu không có, script sẽ exit 1.

### 4.2 Monitor progress

```bash
# Đếm số runs đã xong
ls ~/proids/2017v2/test_suite/results/tier1/runs/ | wc -l

# Xem validity của từng run
python3 << 'EOF'
import json
from pathlib import Path
suite = Path.home() / "proids/2017v2/test_suite/results/tier1/runs"
valid = invalid = 0
for d in sorted(suite.iterdir()):
    v_file = d / "validity.json"
    if not v_file.exists():
        print(f"  {d.name}: no validity.json (in progress?)")
        continue
    v = json.loads(v_file.read_text())
    status = "✓" if v["valid"] else f"✗ {v['failed_codes']}"
    print(f"  {d.name}: {status}")
    if v["valid"]: valid += 1
    else: invalid += 1
print(f"\nTổng: {valid} valid, {invalid} invalid")
EOF
```

### 4.3 Tier 1 matrix

| Tier | Dataset | Scenarios | Policies | Reps | Runs |
|---|---|---|---|---|---|
| 1 | ATK1 | A, B5, F3, G3, H6 | P, R, L | 1,2,3 | 5×3×3 = **45** |

**Order:** Block-shuffled (seed 2026) — trộn đều các policy, không chạy hết P rồi R rồi L.

**Thời gian ước:** 45 × 12 min ≈ **9h**.

---

## 5. ANALYSIS (~10 min)

Sau khi Tier 1 xong:

```bash
cd ~/proids/2017v2/test_suite
SUITE=~/proids/2017v2/test_suite/results/tier1

# 1. Aggregate per-run
python3 -m analysis.aggregate --suite $SUITE

# 2. Dynamic metrics (G3)
python3 -m analysis.dynamic --suite $SUITE

# 3. Event metrics (H6)
python3 -m analysis.events --suite $SUITE

# 4. Report (tables + figures)
python3 -m analysis.report --suite-dir $SUITE
```

**Output:**
```
$SUITE/aggregate/
  results_per_run.csv
  results_per_cell.csv
  paired_differences.csv
  dynamic_metrics.csv
  event_metrics.csv
  tables/
    summary_main.md
    summary_deadlines.md
    hypotheses.md
  figures/
    dmr_by_scenario.png
    offload_by_scenario.png
    dynamic_G3.png
    event_H6.png
```

**Xem tables:**
```bash
cat $SUITE/aggregate/tables/summary_main.md
cat $SUITE/aggregate/tables/hypotheses.md
```

**Xem figures:**
```bash
ls $SUITE/aggregate/figures/
# Copy ra ngoài để xem
cp $SUITE/aggregate/figures/*.png ~/Desktop/  # hoặc scp ra host
```

**Đọc `results_per_run.csv` để check nhanh:**
```bash
python3 -c "
import pandas as pd
df = pd.read_csv('$SUITE/aggregate/results_per_run.csv')
print(df[['run_id', 'valid', 'dmr', 'offload_ratio', 'tar', 'f1_completed']].to_string())
"
```

---

## 6. TIER 2-5 (tuỳ thời gian, ~12h thêm)

Nếu Tier 1 cho kết quả tốt và có thời gian:

### 6.1 Tier 2 — B3, G5, G6 (~2.5h, 12 runs)

```bash
python3 run_matrix.py --tier 2 \
    --netem-mode edge_egress \
    --suite-dir ~/proids/2017v2/test_suite/results/tier2
```

**Scenarios:** B3, G5, G6 × ATK1 × P/R/L × 1 rep = **12 runs** (BEN removed vì A5).

### 6.2 Tier 3 — Extended static (~5h, 24 runs)

```bash
python3 run_matrix.py --tier 3 \
    --netem-mode edge_egress \
    --suite-dir ~/proids/2017v2/test_suite/results/tier3
```

**Scenarios:** C1, C4, D3, E1, E3, F1, F2, H5 × ATK1 × P/R/L × 1 rep = **24 runs**.

### 6.3 Tier 4 — ATK2 generality (~3h, 15 runs)

```bash
python3 run_matrix.py --tier 4 \
    --netem-mode edge_egress \
    --suite-dir ~/proids/2017v2/test_suite/results/tier4
```

**Scenarios:** A, B5, F3, G3, H6 × ATK2 × P/R/L × 1 rep = **15 runs**.

**Cần:** `ATK2.pcap` trong `~/captures/` (đã set `Backdoor_Malware.pcap` trong `experiment.yaml`).

### 6.4 Tier 5 — K_high (~1.2h, 6 runs)

**Cần `K_high` đã calibrated từ P0.5.**

```bash
python3 run_matrix.py --tier 5 \
    --netem-mode edge_egress \
    --suite-dir ~/proids/2017v2/test_suite/results/tier5
```

**Scenarios:** A, B5 × ATK1 × P/R/L × 1 rep, ở `K_high` = **6 runs**.

**Mục đích:** Load cao → test L vs P (ở K_low, hàng đợi trống nên L gần như luôn chọn edge; K_high làm L khác đi).

---

## 7. COMMAND CHEAT SHEET

### 7.1 Environment checks

| Lệnh | Mục đích |
|---|---|
| `source ~/proids/.venv-ad1-py313/bin/activate` | Activate venv |
| `cd ~/proids/2017v2/test_suite` | Chuyển vào suite dir |
| `python3 phase0.py --step P0.1` | Check env |
| `python3 phase0.py --step P0.8` | Check netem |
| `ssh -o BatchMode=yes cuong@192.168.56.2 "echo ok"` | Verify SSH |

### 7.2 Run single run

```bash
python3 run_one.py \
    --dataset ATK1 \
    --scenario G3 \
    --policy P \
    --K 1 \
    --rep 1 \
    --suite-dir <path> \
    --netem-mode edge_egress
```

| Arg | Values | Note |
|---|---|---|
| `--dataset` | ATK1, ATK2 | BEN disabled (bug A5) |
| `--scenario` | A, B3, B5, C1, C4, D3, E1, E3, E4, F1, F2, F3, G3, G5, G6, H5, H6 | Từ scenarios.yaml |
| `--policy` | P, R, L | P=both, R=risk_only, L=latency_only |
| `--K` | `1` (numeric), `K_low`, `K_high` | K_high chỉ dùng khi đã calibrate |
| `--rep` | 1, 2, 3... | Repetition number |
| `--suite-dir` | Path | Suite output dir |
| `--netem-mode` | `edge_egress`, `both` | edge_egress=không cần SSH |
| `--run-id` | Override run_id | Optional |
| `--dry-run` | — | In plan, không chạy |

### 7.3 Run matrix

```bash
python3 run_matrix.py <filter> --dry-run
```

| Filter | Value | Note |
|---|---|---|
| `--tier N` | 1-5 | Run tier đầy đủ |
| `--scenarios A,B5,F3` | CSV | Filter scenarios |
| `--policies P,R` | CSV | Filter policies |
| `--datasets ATK1` | CSV | Filter datasets |
| `--reps 1,2` | CSV | Filter reps |
| `--cells "ATK1:G3:P,ATK1:G3:R"` | Explicit cells | **Overrides all filters** |
| `--all-tiers` | — | Search across all tiers |
| `--netem-mode edge_egress` | — | Override netem.mode |
| `--suite-dir <path>` | — | **Required for `--resume`** |
| `--resume` | — | Skip runs already valid |
| `--dry-run` | — | Print plan, no run |
| `--order-seed N` | — | Override block shuffle seed |

**Combination:** AND giữa filters. `--cells` overrides all.

**Examples:**
```bash
# 1 run
python3 run_matrix.py --cells ATK1:G3:P --dry-run

# 6 runs: B5 across P,R,L, rep 1
python3 run_matrix.py --scenarios B5 --policies P,R,L --datasets ATK1 --reps 1 --dry-run

# Full Tier 1
python3 run_matrix.py --tier 1 --resume --suite-dir <path> --netem-mode edge_egress

# Resume Tier 1 sau khi interrupt
python3 run_matrix.py --tier 1 --resume --suite-dir ~/proids/2017v2/test_suite/results/tier1 --netem-mode edge_egress
```

### 7.4 Analysis

```bash
python3 -m analysis.aggregate --suite <suite_dir>          # Per-run, per-cell, paired
python3 -m analysis.dynamic --suite <suite_dir>            # adaptation_time, spearman
python3 -m analysis.events --suite <suite_dir>             # H5/H6
python3 -m analysis.report --suite-dir <suite_dir>         # Tables + figures
```

**Chạy hết:**
```bash
SUITE=~/proids/2017v2/test_suite/results/tier1
python3 -m analysis.aggregate --suite $SUITE && \
python3 -m analysis.dynamic --suite $SUITE && \
python3 -m analysis.events --suite $SUITE && \
python3 -m analysis.report --suite-dir $SUITE
```

### 7.5 Common tasks

**Check latest run's validity:**
```bash
LATEST=$(ls -td ~/proids/2017v2/test_suite/results/tier1/runs/*/ | head -1)
python3 -c "import json; v=json.load(open('$LATEST/validity.json')); print('valid:', v['valid']); print('failed:', v['failed_codes'])"
```

**Check DMR của latest run:**
```bash
LATEST=$(ls -td ~/proids/2017v2/test_suite/results/tier1/runs/*/ | head -1)
python3 -c "import json; d=json.load(open('$LATEST/edge/m5/m5_summary.json')); print(f'DMR={d[\"DMR\"]*100:.2f}%  offload={d[\"offload_ratio\"]*100:.1f}%  offered={d[\"offered_requests\"]}')"
```

**Cleanup netem nếu botched:**
```bash
# Edge
sudo -n tc qdisc del dev enp0s9 root 2>/dev/null || true
# Cloud (nếu mode both)
ssh cuong@192.168.56.2 "sudo -n tc qdisc del dev enp0s9 root 2>/dev/null || true"
# Check
sudo -n tc qdisc show dev enp0s9
ssh cuong@192.168.56.2 "sudo -n tc qdisc show dev enp0s9"
```

**Kill leftover processes:**
```bash
# Edge
sudo -n pkill -f LiveCapture 2>/dev/null || true
sudo -n pkill -f "M5.run_m5" 2>/dev/null || true
sudo -n pkill -f tcpreplay 2>/dev/null || true
sudo -n pkill -f stress-ng 2>/dev/null || true
# Kill leftover tmux sessions
tmux ls | grep proids && tmux kill-session -t <name>
```

**Cleanup iptables H5:**
```bash
sudo -n iptables -S OUTPUT | grep 5050    # xem có rule không
sudo -n iptables -D OUTPUT -d 10.10.0.2 -p tcp --dport 5050 -j DROP  # xoá (chạy lại nếu nhiều rule)
```

---

## 8. TROUBLESHOOTING

### 8.1 "ERROR: M2 log not found but scenario has dynamic phases"

**Nguyên nhân:** Scheduler cần `m2_monitoring.jsonl` để anchor. Nếu không có → exit.

**Fix:**
- Kiểm tra `proids-edge-on-tee` có tạo `m2/` không: `ls $RUN_DIR/edge/m5/m2/`
- Nếu không có → M2 không được enable trong `config.edge.yaml` (nhưng đã verify có `m2.enabled: true`)
- Có thể bị start trước khi M2 tạo xong file → chạy lại

### 8.2 "ERROR: netem verify failed: RTT ..."

**Nguyên nhân:** netem không apply đúng, hoặc ping quá jittery.

**Fix:**
- Xem `netem_verify_phase0.json` → `observed_median_ms` vs `expected_rtt_ms` vs `tolerance_ms`
- Nếu observed ~0 → netem không apply → check `netem_apply_phase0.json` → `records.edge[0].returncode` phải = 0
- Nếu observed >> expected → có leftover qdisc → cleanup netem
- Nếu baseline bị stale → chạy lại `ping_baseline` mỗi run (đã tự động)

### 8.3 "valid: false, failed: [V6_netem] with 'anchor_set missing'"

**Nguyên nhân:** Scheduler không anchor được → dynamic scenario chạy như static.

**Fix:**
- Check `netem_timeline.jsonl` có `anchor_set` event không
- Nếu không có: scheduler failed before anchor. Xem log `edge_output.log` hoặc `netem_timeline.jsonl`
- Kiểm tra anchor requirements: `total_arrivals >= 20` trong M2 log. Nếu offered < 20 → không anchor được
  - Thử giảm `anchor_arrivals` (sửa `experiment.yaml` `timing.anchor_arrivals: 10`)

### 8.4 "valid: false, failed: [V5_policy]"

**Nguyên nhân:** `policy_runtime` trong `m4_decisions.jsonl` không khớp `--policy` argument.

**Fix:**
```bash
# Check first decision
head -1 $RUN_DIR/edge/m5/m4_decisions.jsonl | python3 -c "import json,sys; d=json.load(sys.stdin); print(json.dumps(d.get('decision_context',{}).get('policy_runtime',{}), indent=2))"
# Expected: decision_mode matches --policy; predictors_invoked matches
```

Nếu sai → M4 code không nhận env var. Verify `proids-edge-on-tee` truyền `PROIDS_DECISION_MODE` đúng.

### 8.5 "ERROR: --resume cần --suite-dir"

**Fix:**
```bash
python3 run_matrix.py --tier 1 --resume --suite-dir <path>
# Hoặc dùng path cũ:
python3 run_matrix.py --tier 1 --resume --suite-dir ~/proids/2017v2/test_suite/results/tier1
```

### 8.6 SSH failed to cloud

**Triệu chứng:** `ERROR: could not detect cloud iface on 10.10.0.2` hoặc `SSH control setup failed`

**Fix:**
```bash
# Test
ssh -o BatchMode=yes cuong@192.168.56.2 "echo ok"

# Nếu fail, setup key
ssh-copy-id cuong@192.168.56.2

# Test sudo trên Cloud
ssh cuong@192.168.56.2 "sudo -n tc -V"
```

**Nếu không muốn setup SSH:** dùng `--netem-mode edge_egress` (không cần SSH Cloud).

### 8.7 PCAP drop > 1%

**Triệu chứng:** `V4_pcap_drop failed: drop=X/Y=...>0.01`

**Fix:**
- Giảm `K` (nếu đang dùng K_high)
- Tăng `pcap_drop_max` trong `experiment.yaml` `gates.pcap_drop_max` (từ 0.01 → 0.02)
- Reboot Edge VM để giảm drift

### 8.8 Cloud preflight fails trong mode both

**Triệu chứng:** `ERROR: Cloud preflight (blocking for mode=both): ...`

**Fix:**
- Nếu chỉ là sudo tc: cấu hình sudoers Cloud (xem §1.4)
- Nếu SSH fail: setup SSH key (§1.5)
- Nếu leftover qdisc: cleanup netem (§7.5)
- **Hoặc:** chuyển sang `--netem-mode edge_egress` (blocking chỉ áp dụng cho mode both)

### 8.9 Run takes too long (> 20 min)

**Nguyên nhân:** `slice_s` = 300s (5 phút) + post_wait 150s (2.5 phút) + settle 60s (1 phút) + cooldown 60s (1 phút) + startup/teardown.

**Total lý thuyết:** ~10-12 phút cho 1 run ở K=1.

**Nếu > 15 phút:**
- Check CPU/VM load: `uptime` → load < 1.0
- Check có process nào rò rỉ: `ps aux | grep -E "LiveCapture|M5|tcpreplay"`
- Reboot Edge VM

### 8.10 AUROC < 0.7 (P0.7)

**Nguyên nhân:** Model OOD, CICIoT 2023 vs CICIDS2017.

**Quyết định:** Theo design §5.4:
- AUROC ≥ 0.7 → report F1, on-time F1, TAR
- 0.5 ≤ AUROC < 0.7 → **chỉ report system metrics** (DMR, offload, latency). Ghi rõ "predictor v0 OOD".
- AUROC < 0.5 → consider retrain risk predictor trước.

Không fail-fast. Vẫn chạy Tier 1.

---

## 9. FAQ

**Q: Tôi có cần Cloud VM ON không?**
A: Có, cho mọi run (vì M5 gửi request đến Cloud port 5050). Cloud tắt → tất cả runs fail.

**Q: `netem.mode` nên là `edge_egress` hay `both`?**
A:
- `edge_egress`: **recommended** — không cần SSH Cloud, nhanh, đơn giản
- `both`: link đối xứng, khớp vật lý hơn — nhưng cần SSH + sudo Cloud

**Recommend:** Bắt đầu `edge_egress`, nếu ổn định mới switch `both` (hoặc không cần — paper dùng 1 mode cố định).

**Q: Tại sao BEN disabled?**
A: Bug A5 — `Uploading_Attack.pcap` là attack traffic, gán benign sẽ sai FPR. Cần pcap benign riêng hoặc `label_mode: attacker_ip` với attacker IP list.

**Q: Khi nào chạy `--resume`?**
A: Khi interrupt giữa suite (Ctrl-C, SSH drop, reboot). Resume skips runs đã `valid=true`, retries invalid.

**Q: Tôi có cần chạy đủ Tier 2-5?**
A: Không bắt buộc. Tier 1 (45 runs) là **core evidence** đủ cho paper. Tier 2-5 là extension.

**Q: Làm sao biết Tier 1 pass?**
A: Chạy `python3 -m analysis.aggregate --suite <path>`. Kết quả `results_per_run.csv` có `valid=true` cho tất cả 45 runs. Nếu có invalid → check `invalid_reasons` column, rerun với `--resume`.

**Q: Khi nào dùng `--dry-run`?**
A: **Luôn luôn** trước khi chạy thật. Đặc biệt khi filter phức tạp:
```bash
python3 run_matrix.py --tier 1 --dry-run        # xem 45 runs sẽ chạy
python3 run_matrix.py --cells ATK1:G3:P --dry-run  # xem 1 run
```

**Q: `K_high` = auto nghĩa là gì?**
A: Chưa calibrate. `run_one.py` sẽ **fail** với `ERROR: K_high=auto chưa calibrated`. Chạy P0.5 trước, sửa `experiment.yaml` `load.K_high: <value>`.

**Q: Tại sao scheduler không anchor được?**
A: Debug:
```bash
# 1. Có M2 log không?
ls $RUN_DIR/edge/m5/m2/

# 2. Có anchor_set trong timeline không?
grep anchor_set $RUN_DIR/netem_timeline.jsonl

# 3. M2 log có total_arrivals ≥ 20?
head -20 $RUN_DIR/edge/m5/m2/m2_monitoring.jsonl | grep total_arrivals
```

**Q: `valid: false, status: aborted_early` — run fail sớm. Xem gì?**
A: Xem `meta.json` → `error` field. Các lỗi thường gặp:
- `pcap_missing`: pcap path sai
- `cloud_iface_detect_failed`: SSH Cloud lỗi
- `netem_verify_failed`: netem apply sai
- `ssh_control_failed`: SSH key chưa setup

**Q: Có cần reboot Edge giữa các Tier?**
A: Recommend reboot sau mỗi Tier (đặc biệt Tier 1 = 9h). Tránh VM drift. `reboot_edge_every_n_runs` config hiện không enforced (orchestrator runs on Edge → reboot sẽ kill script).

**Q: `main` trên Edge bị ngắt khi SSH out — làm sao?**
A: Chạy trong `tmux`:
```bash
tmux new -s test
# chạy commands
# Ctrl+B, D để detach
# Reattach: tmux attach -t test
```

**Q: Analysis tables báo "Không có dữ liệu hợp lệ"?**
A: `results_per_run.csv` không có `valid=true` runs. Check:
```bash
python3 -c "import pandas as pd; df=pd.read_csv('<suite>/aggregate/results_per_run.csv'); print(df['valid'].value_counts())"
```

Nếu tất cả valid=false → `aggregate` không filter được → xem `validity.json` từng run.

**Q: Report figures trống?**
A: Có 2 khả năng:
- Không có data (valid=false)
- Timeline format mismatch (bug C2 fixed in Batch 2)
Verify: `grep t_s_relative $RUN_DIR/netem_timeline.jsonl`

---

## 10. QUICK REFERENCE — Copy-paste full flow

```bash
# === SETUP (1 lần) ===
cd ~/proids && source .venv-ad1-py313/bin/activate
cd ~/proids/2017v2/test_suite
pip install matplotlib scipy scapy
sudo apt-get install -y stress-ng
# (setup sudoers + SSH key per §1.4-1.5)
python3 phase0.py --step P0.1

# === PHASE 0 ===
python3 phase0.py --step P0.8
# P0.2
python3 run_one.py --dataset ATK1 --scenario A --policy P \
    --K 1 --rep 1 --suite-dir ~/proids/2017v2/test_suite/results/phase0/p02 \
    --netem-mode edge_egress
# P0.3, P0.4, P0.5, P0.6, P0.7, P0.9, P0.10, P0.11 — see §2.x

# Update experiment.yaml: load.K_high: <chosen>

# === SMOKE ===
python3 run_matrix.py --cells ATK1:G3:P \
    --netem-mode edge_egress \
    --suite-dir ~/proids/2017v2/test_suite/results/smoke_g3
# Verify 5 checks per §3.1

# === TIER 1 ===
tmux new -s tier1
python3 run_matrix.py --tier 1 --resume \
    --netem-mode edge_egress \
    --suite-dir ~/proids/2017v2/test_suite/results/tier1 \
    2>&1 | tee /tmp/tier1.log
# Ctrl+B, D to detach

# === ANALYSIS (after ~9h) ===
SUITE=~/proids/2017v2/test_suite/results/tier1
python3 -m analysis.aggregate --suite $SUITE
python3 -m analysis.dynamic --suite $SUITE
python3 -m analysis.events --suite $SUITE
python3 -m analysis.report --suite-dir $SUITE

# View results
cat $SUITE/aggregate/tables/hypotheses.md
cat $SUITE/aggregate/tables/summary_main.md
ls $SUITE/aggregate/figures/

# === TIER 2-5 (optional) ===
python3 run_matrix.py --tier 2 --resume --netem-mode edge_egress \
    --suite-dir ~/proids/2017v2/test_suite/results/tier2
# etc.
```

---

## 11. TIME BUDGET

| Phase | Time | Notes |
|---|---|---|
| Setup | ~15 min | 1 lần |
| P0.1 | ~1 min | |
| P0.8 | ~15-30 min | |
| P0.2 | ~12 min | |
| P0.3 | ~5 min | analysis |
| P0.4 | ~36 min | 3 runs |
| P0.5 | ~1h | 5 runs, K sweep |
| P0.6 | ~36 min | 3 runs |
| P0.7 | ~5 min | analysis |
| P0.9 | ~10 min | manual |
| P0.10 | ~24 min | 2 runs |
| P0.11 | ~5 min | analysis |
| **Phase 0 total** | **~3-4h** | |
| Smoke G3 | ~12 min | 1 run |
| **Tier 1** | **~9h** | 45 runs, overnight |
| Analysis | ~10 min | |
| **Tier 2** | ~2.5h | 12 runs |
| **Tier 3** | ~5h | 24 runs |
| **Tier 4** | ~3h | 15 runs |
| **Tier 5** | ~1.2h | 6 runs |
| **TOTAL** | **~24-25h** | Phase 0 + Tier 1 only |

---

**Kết thúc RUNBOOK v1.1**

Cập nhật lần cuối: khi Batch 4 done (analysis pipeline).
Nếu gặp issue ngoài §8, paste output + context vào chat để debug.
```

---

## Ghi chú ngắn cho bạn

**File trên** dài ~800 dòng, nhưng:

- **§1 SETUP** — chạy 1 lần, ~15 min
- **§2 PHASE 0** — 11 gates theo thứ tự, ~3-4h
- **§3 SMOKE** — 1 run duy nhất, ~12 min
- **§4 TIER 1** — 45 runs, ~9h (overnight)
- **§5 ANALYSIS** — ~10 min
- **§6 TIER 2-5** — optional

**Command cheat sheet §7** — bookmark để tra khi cần.
**Troubleshooting §8** — paste vào khi stuck.
**Quick reference §10** — copy-paste block cuối cùng cho happy path.

**Bước ngay bây giờ:**

1. **Save file** → `~/proids/2017v2/test_suite/RUNBOOK.md`
2. **Chạy §1 SETUP** (SSH, sudoers, stress-ng, matplotlib, pcap)
3. **Run `python3 phase0.py --step P0.1`** → verify pass
4. Khi cloud bật lại → **§2.3 P0.2** → **§3 SMOKE** → **§4 TIER 1**

**Lưu ý nhỏ**: 1 số command trong P0.4/P0.5/P0.6 dùng `run_one.py` trực tiếp (không qua `run_matrix.py`) — vì đây là calibration, muốn explicit control. Bạn có thể đổi sang `run_matrix.py --cells ATK1:A:P` nếu muốn block-shuffle — nhưng P0.4/P0.6 không cần shuffle.

**Sau khi smoke pass**, có thể gửi tôi output 5 checks (§3.1) để confirm trước khi bắt đầu Tier 1.
