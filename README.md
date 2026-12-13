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

Update `scaler_path` in `~/proids/2017v2/config.edge.yaml` to the absolute local scaler path.

```text
/home/<username>/proids/PREPROCESSING/CICIDS2017v2_scaler.joblib
```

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

Edge terminal 2:

```bash
proids-replay-smoke
```

The smoke test replays up to 5,000 packets at 10 Mbps.

Full replay:

```bash
proids-replay
```

Custom replay:

```bash
proids-replay 20 "$HOME/captures/Friday_part001_clean.pcap"
```

### Step 4 – Monitor Cloud

Cloud terminal 2:

```bash
proids-cloud-count
```

The counter measures incoming TCP packets. Multiple packets may belong to a single offloaded request.

### Step 5 – Stop Services

Edge:

```bash
proids-edge-off
```

Cloud:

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
| proids-cloud-on | Start Cloud |
| proids-cloud-off | Stop Cloud |
| proids-cloud-status | Check Cloud |
| proids-cloud-count | Count incoming TCP packets |

## 9. Dataset

The original experiments use CICIDS2017 traffic.

PCAP datasets are excluded from the repository.

Default replay path:

```text
~/captures/Friday_part001_clean.pcap
```

Users must provide an authorized PCAP file.

## 10. Configuration

Main configuration files:

```text
EDGE/2017v2/config.edge.yaml
CLOUD/2017v2/config.cloud.yaml
```

Review local filesystem paths, network addresses and model paths before deployment.

The default deadline is 50 ms. Service-aware deadline assignment may override this value.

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

---

This repository is intended for academic research and experimental evaluation in controlled environments.

Review third-party licenses and model provenance before reuse.

**English** | [Tiếng Việt](README.vi.md)
