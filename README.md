# PRO-IDS
### Adaptive Edge–Cloud Intrusion Detection System

**English** | [Tiếng Việt](README.vi.md)

---

PRO-IDS is an experimental distributed Intrusion Detection System (IDS) designed to investigate adaptive offloading between Edge and Cloud environments.

The system combines quantized neural network inference, risk prediction, latency prediction and cost-aware decision-making under deadline constraints.

This repository contains the deployed implementation, inference models, network testbed components and runtime configurations.

## Table of Contents

- [1. System Architecture](#1-system-architecture)
- [2. Repository Structure](#2-repository-structure)
- [3. System Modules](#3-system-modules)
- [4. Machine Learning Models](#4-machine-learning-models)
- [5. Testbed Environment](#5-testbed-environment)
- [6. Installation](#6-installation)
- [7. Running the System](#7-running-the-system)
- [8. Available Commands](#8-available-commands)
- [9. Dataset](#9-dataset)
- [10. Configuration](#10-configuration)
- [11. Runtime Results](#11-runtime-results)
- [12. Known Limitations](#12-known-limitations)
- [13. Troubleshooting](#13-troubleshooting)

## 1. System Architecture

```mermaid
flowchart TD
    A[PCAP Dataset] --> B[Traffic Generator]
    B --> C[Network Namespace and Veth]
    C --> D[CICFlowMeter LiveCapture]
    D --> E[M1 - Flow Processing]
    E --> F[M3 - Prediction]
    M[M2 - System Monitoring] --> F
    F --> G[M4 - Adaptive Decision]
    G --> H[Edge Execution]
    G --> I[Cloud Offloading]
    G --> J[Reject]
    H --> K[M5 - Edge INT7]
    I --> L[M5 - Cloud Inference]
    K --> N[Execution Results]
    L --> N
```

### Network Topology

```mermaid
flowchart TD
    A[Traffic Generator - gen] --> B[v-gen]
    B --> C[v-ein]
    C --> D[Edge VM - 10.10.0.1]
    D <-->|TCP 5050| E[Cloud VM - 10.10.0.2]
```

Traffic is replayed using tcpreplay inside an isolated Linux network namespace. CICFlowMeter captures packets, extracts flow-level features and streams records to the Python processing pipeline.

## 2. Repository Structure

| Directory | Description |
|---|---|
| EDGE/2017v2 | Edge processing pipeline |
| EDGE/tools/CICFlowMeter | Modified Java flow extraction engine |
| EDGE/FeatureAdapter | Feature mapping and validation |
| EDGE/cloud_stress_test | Cloud communication testing |
| EDGE/diagnostics | Packet capture diagnostics |
| EDGE/scripts | Edge management scripts |
| EDGE/environment | Runtime dependencies |
| CLOUD/2017v2 | Cloud deployment source |
| CLOUD/models | Cloud inference model |
| CLOUD/scripts | Cloud management scripts |
| CLOUD/environment | Cloud dependencies |
| PREPROCESSING | StandardScaler |
| TESTBED | Traffic generator infrastructure |
| DOCUMENTATION | Integrity manifests |

## 3. System Modules

### M1 – Flow Processing

- Live flow ingestion through stdin.
- 77-dimensional feature representation.
- Feature standardization.
- Service-aware deadline assignment.
- Open-loop request generation.
- Ingress queue management.

### M2 – System Monitoring

Collects runtime information from Edge, Cloud and the network.

| Variable | Description |
|---|---|
| q_e | Edge queue length |
| q_c | Cloud queue length |
| u_e | Edge CPU utilization |
| u_c | Cloud CPU utilization |
| lambda_hat | Estimated arrival rate |
| mu_e_hat | Estimated Edge service rate |
| mu_c_hat | Estimated Cloud service rate |
| rtt_ms | Network round-trip time |
| tau_hat_bps | Estimated network throughput |

Network RTT excludes Cloud residence time.

### M3 – Prediction

Predicts classification risk and execution latency for both execution locations.

The latency predictor estimates the 95th percentile of execution latency.

### M4 – Adaptive Offloading

Evaluates three possible actions:

- EDGE
- CLOUD
- REJECT

The decision considers predicted latency, classification risk, communication cost and deadline feasibility.

### M5 – Distributed Execution

Handles local inference, remote inference, execution queues, persistent TCP communication and runtime measurements.

| Parameter | Edge | Cloud |
|---|---|---|
| Workers | 4 | 12 |
| Queue capacity | 200 | 600 |
| Detector | AD1v2 INT7 | AD1v2 |

## 4. Machine Learning Models

| Component | Model |
|---|---|
| Edge Detector | AD1v2 INT7 |
| Cloud Detector | AD1v2 |
| Edge Risk Predictor | GBM_R2 |
| Cloud Risk Predictor | GBM_R2 |
| Edge Latency Predictor | blocked_wide |
| Cloud Latency Predictor | blocked_wide |
| Latency Selection | balanced_no_ui |
| Quantile | 0.95 |
| Preprocessing | StandardScaler |
| Input Features | 77 |

### Risk Configuration

| Parameter | Value |
|---|---:|
| False Negative Cost | 8 |
| False Positive Cost | 1 |
| Maximum Cost | 8 |

### Modified CICFlowMeter

Project-specific Java source files include:

- `LiveCapture.java`
- `FlowGenerator.java`
- `PacketReader.java`

LiveCapture produces NDJSON flow records through standard output.

`PacketReader.java` uses `ThreadLocal` to reuse protocol objects
during packet processing.

In the B4.2 consistency test, the optimized implementation
produced identical values for all 77 features and the same
output feature SHA256 as the baseline.

Recompile CICFlowMeter after updating the Java source files.

## 5. Testbed Environment

| Component | Edge | Cloud |
|---|---|---|
| OS | Ubuntu 24.04 LTS | Ubuntu 24.04 LTS |
| Python | 3.13.15 | 3.13.15 |
| vCPU | 4 | 8 |
| Internal IP | 10.10.0.1 | 10.10.0.2 |
| Interface | enp0s8 | enp0s8 |
| TCP Port | Client | 5050 |

Additional Edge dependencies:

- Java 17
- Apache Maven
- jNetPcap 1.4.r1425
- tcpreplay
- capinfos (wireshark-common)
- tcpdump
- iproute2
- libpcap

## 6. Installation

### 6.1 Clone Repository

Run on both virtual machines.

```bash
git clone https://github.com/Cong-Huan-Chuoi/PROIDS_DELIVERY_UNOFFICAL.git

cd PROIDS_DELIVERY_UNOFFICAL
```

Configure an isolated internal network between the two virtual machines.

Python 3.13 with venv support must be installed separately.

### 6.2 Edge Installation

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

Verify the scaler and replay utilities:

```bash
test -s "$HOME/proids/PREPROCESSING/CICIDS2017v2_scaler.joblib" && echo "Scaler OK"

command -v tcpreplay
command -v capinfos
```

The default configuration uses a relative path:

```yaml
scaler_path: ../PREPROCESSING/CICIDS2017v2_scaler.joblib
```

No username changes or shared folders are required when using
the installation layout above.

Ensure that `~/.local/bin` is available in new terminal sessions.

### 6.3 Cloud Installation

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

Ensure that `~/.local/bin` is available in PATH for new terminal sessions.

Verify the Cloud model:

```bash
test -s "$HOME/proids/models/AD1v2_model.joblib" && echo "Cloud model OK"
```

Default Cloud configuration:

```yaml
model: ../models/AD1v2_model.joblib
```

The `proids-cloud-on` script changes the working directory to
`$HOME/proids/2017v2` before starting the server.

If the model is missing, verify the `CLOUD/models` installation step.

### 6.4 Traffic Generator

Run on Edge from the repository root.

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

Verify network interfaces.

```bash
ip -br addr show v-ein

sudo ip netns exec gen ip -br addr show v-gen
```

### 6.5 Build CICFlowMeter

```bash
cd "$HOME/proids/tools/CICFlowMeter"

mvn -DskipTests compile dependency:build-classpath \
    -Dmdep.outputFile=target/runtime-classpath.txt
```

Verify native dependencies.

```bash
ldd jnetpcap/linux/jnetpcap-1.4.r1425/libjnetpcap.so
```

Additional local Maven configuration may be required for jNetPcap.

## 7. Running the System

### Step 1 – Start Cloud

Cloud terminal:

```bash
proids-cloud-on
```

Check server status from another terminal.

```bash
proids-cloud-status

ss -ltn | grep 5050
```

### Step 2 – Start Edge

Edge terminal 1:

```bash
proids-edge-on
```

Wait for:

```text
[M5] READY
```

### Step 3 – Replay Traffic

Open a second terminal on Edge.

Wait for `[M5] READY` in the first Edge terminal and confirm that
LiveCapture is running before starting replay.

Replace `example.pcap` with an actual capture filename or path.

#### 3.1 Smoke test

```bash
proids-replay-smoke 10 example.pcap
```

Replay up to 5,000 packets at 10 Mbps.

#### 3.2 Fixed-rate replay

```bash
proids-replay 20 example.pcap
```

Replay the entire file at a target rate of 20 Mbps.

Limit the number of packets:

```bash
proids-replay 20 example.pcap 10000
```

Syntax:

```text
proids-replay <Mbps> <pcap_file> [packet_limit]
```

A packet limit of zero selects the entire file.

#### 3.3 Original-timing replay

```bash
proids-replay-auto example.pcapng
```

Optionally limit the number of packets:

```bash
proids-replay-auto example.pcapng 10000
```

This mode uses the original capture timestamps with a 1.0x
multiplier. Actual replay timing depends on system capacity.

The script checks PCAP information using `capinfos`, verifies
LiveCapture and M5, checks interfaces and performs network
isolation checks.

| Mode | Timing | Packet limit |
|---|---|---|
| Smoke | User-defined Mbps | 5,000 |
| Replay | User-defined Mbps | Optional |
| Auto | Original timestamps, 1.0x | Optional |

#### 3.4 After replay

The replay scripts perform the following sequence:

1. Finish packet transmission.
2. Wait 150 seconds to allow active flows to expire naturally.
3. Invoke `proids-edge-off` to stop capture.
4. Allow M5 to process remaining queued requests.

Keep the Edge terminal open and avoid terminating M5 manually.

Check the final results in the `proids-edge-on` terminal.

Restart Edge before each independent replay run.

Replay speed in Mbps controls incoming packet traffic.
The M1 arrival rate in flows per second depends on traffic
characteristics and flow expiration.

### Step 4 – Monitor Cloud

Cloud terminal 2:

```bash
proids-cloud-count
```

The counter measures incoming TCP packets. Multiple packets may belong to a single offloaded request.

### Step 5 – Stop Services

Replay scripts automatically stop capture after the 150-second wait.

To stop capture manually on Edge:

```bash
proids-edge-off
```

Wait for M5 to finish processing before stopping Cloud.

On Cloud:

```bash
proids-cloud-off
```

## 8. Available Commands

| Command | Description |
|---|---|
| proids-edge-on | Start Edge |
| proids-edge-off | Stop Edge |
| proids-edge-status | Check Edge |
| proids-replay | Replay PCAP |
| proids-replay-smoke | Replay up to 5,000 packets |
| proids-replay-auto | Replay using original capture timestamps |
| proids-cloud-on | Start Cloud |
| proids-cloud-off | Stop Cloud |
| proids-cloud-status | Check Cloud |
| proids-cloud-count | Count incoming TCP packets |

## 9. Dataset

The original experiments use CICIDS2017 traffic.

PCAP datasets are excluded from the repository. Users must
provide authorized capture files for isolated experiments.

The replay scripts accept `.pcap` and `.pcapng` extensions.
The capture must be compatible with the installed tcpreplay version.

No specific filename or day of the week is required.

### File lookup order

1. Explicit path or current working directory.
2. `$HOME/captures/`.
3. `/mnt/pcap_split/` when available.

Examples:

```bash
proids-replay 10 Monday.pcap
proids-replay 20 "$HOME/captures/Tuesday.pcap"
proids-replay-auto "/data/captures/example.pcapng"
```

Inspect capture information before replay:

```bash
capinfos "$HOME/captures/Monday.pcap"
```

The supplied models and scaler are based on CICIDS2017 and its
77-feature representation. Other datasets require evaluation of
feature compatibility and model generalization.

## 10. Configuration

Main configuration files:

```text
EDGE/2017v2/config.edge.yaml
CLOUD/2017v2/config.cloud.yaml
```

Review local filesystem paths, network addresses and model paths before deployment.

The default deadline is 50 ms. Service-aware deadline assignment may override this value.

### Relative paths

The startup scripts use `$HOME/proids/2017v2` as the working directory.

| Component | Default path |
|---|---|
| Edge scaler | `../PREPROCESSING/CICIDS2017v2_scaler.joblib` |
| Cloud model | `../models/AD1v2_model.joblib` |
| Edge detector | `models/detector/AD1v2_int7.npz` |
| Optional CSV | `../features/input.csv` |

M1 uses `stdin` by default. A CSV file is required only when
switching to CSV input mode.

Review IP addresses and ports when using a different network layout.

## 11. Runtime Results

Edge runtime logs:

```text
~/proids/2017v2/results/runtime/edge/
```

Runtime outputs support evaluation of:

- End-to-end latency.
- Deadline miss ratio.
- Offloading ratio.
- Rejection ratio.
- Edge and Cloud execution.
- Network performance.

## 12. Known Limitations

- Experimental research prototype.
- Potential scikit-learn model compatibility warnings.
- Platform-specific Java native dependencies.
- Original training datasets are excluded.
- Complete model training pipelines are excluded.
- A fresh deployment from this repository has not yet been independently validated.

## 13. Troubleshooting

| Error | Recommended action |
|---|---|
| Cloud FP32 detector not found | Verify `$HOME/proids/models/AD1v2_model.joblib` |
| Scaler not found | Verify `$HOME/proids/PREPROCESSING/CICIDS2017v2_scaler.joblib` |
| PCAP file not found | Provide an absolute path and check read permissions |
| LiveCapture is not running | Start `proids-edge-on` and inspect Java logs |
| M5 runner is not running | Check the Edge terminal and Cloud status |
| Missing command: capinfos | Install `wireshark-common` |
| Command not found | Check PATH and `$HOME/.local/bin` |
| Port 5050 is already in use | Check `proids-cloud-status` and the listening process |
| Generator has a default route | Review network isolation before replay |

### Edge diagnostics

```bash
proids-edge-status
command -v tcpreplay
command -v capinfos
ls -lh "$HOME/proids/PREPROCESSING/"
```

### Cloud diagnostics

```bash
proids-cloud-status
ls -lh "$HOME/proids/models/"
ss -ltn | grep ':5050'
```


---

This repository is intended for academic research and experimental evaluation in controlled environments.

Review third-party licenses and model provenance before reuse.

**English** | [Tiếng Việt](README.vi.md)

<!-- PROIDS-DELIVERY-REPLAY-V2 -->
