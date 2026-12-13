
"""
Preprocessing_Requests_INT7.py
============================================================
CICIDS2017v2: Chuyển mỗi bản ghi thành một request mô phỏng.

Input:
    D:\\CICIDS2017v2\\CICIDS2017v2_train.csv
    D:\\CICIDS2017v2\\CICIDS2017v2_validation.csv
    D:\\CICIDS2017v2\\CICIDS2017v2_test.csv

Output:
    D:\\CICIDS2017v2\\CICIDS2017v2_train_requests.csv
    D:\\CICIDS2017v2\\CICIDS2017v2_validation_requests.csv
    D:\\CICIDS2017v2\\CICIDS2017v2_test_requests.csv

Các trường bổ sung:
    request_id
    timestamp
    deadline
    reference_profile
    reference_p99_latency_ms
    deadline_budget_ms

Nguyên tắc:
    1. Mỗi bản ghi tạo thành một request.
    2. Giữ nguyên feature và nhãn gốc.
    3. Timestamp được sinh độc lập với nhãn.
    4. Deadline được xây dựng dựa trên P99 benchmark INT7.
    5. Không ghi đè file đầu vào.
    6. ID có prefix riêng cho train, validation và test.

Lưu ý:
    Timestamp và deadline là dữ liệu mô phỏng.
    P99 benchmark không phải latency end-to-end thực tế.
============================================================
"""

from pathlib import Path

import numpy as np
import pandas as pd


# ============================================================
# 1. CONFIGURATION
# ============================================================

DATA_DIR = Path(r"D:\CICIDS2017v2")

INPUT_FILES = {
    "train": DATA_DIR / "CICIDS2017v2_train.csv",
    "validation": DATA_DIR / "CICIDS2017v2_validation.csv",
    "test": DATA_DIR / "CICIDS2017v2_test.csv",
}

OUTPUT_FILES = {
    "train": DATA_DIR / "CICIDS2017v2_train_requests.csv",
    "validation": DATA_DIR / "CICIDS2017v2_validation_requests.csv",
    "test": DATA_DIR / "CICIDS2017v2_test_requests.csv",
}

# Ngày bắt đầu kịch bản mô phỏng.
SIMULATION_START = pd.Timestamp("2026-01-01 00:00:00")

# Số request mục tiêu mỗi ngày.
# Đây là tham số mô phỏng, không phải tốc độ được đo từ dữ liệu.
TARGET_REQUESTS_PER_DAY = 300_000

# Seed cố định để có thể tái tạo dữ liệu.
RANDOM_SEED = 20261020

# ------------------------------------------------------------
# P99 LATENCY THAM CHIẾU - INT7
# ------------------------------------------------------------
# Giá trị mặc định tham khảo từ trung vị P99 của 15 lần benchmark.
# Hãy thay bằng P99 chính thức sau khi benchmark đã ổn định.
#
# Đơn vị: ms/request.
#
# Các giá trị này là latency inference đo trên máy benchmark,
# không phải latency end-to-end trên thiết bị Edge/Cloud thực.
# ------------------------------------------------------------

EDGE_INT7_P99_MS = 0.026711
CLOUD_INT7_P99_MS = 0.068102

# Chọn nguồn P99 để tính deadline:
#   "edge"   : sử dụng P99 Edge INT7
#   "cloud"  : sử dụng P99 Cloud INT7
#   "random" : chọn Edge hoặc Cloud ngẫu nhiên cho từng request
#
# Mặc định "cloud" để có một nguồn tham chiếu nhất quán
# giữa các request và không gán nhãn theo kết quả offloading.
REFERENCE_PROFILE = "cloud"

# Hệ số slack nhân với P99.
# Ví dụ: P99 * 10 tạo ngân sách suy luận bằng 10 lần P99.
DEADLINE_SLACK_MIN = 5.0
DEADLINE_SLACK_MAX = 20.0

# Ngân sách cộng thêm giả định cho mạng và hàng đợi.
# Chưa phải số đo thực nghiệm.
NETWORK_QUEUE_BUDGET_MIN_MS = 1.0
NETWORK_QUEUE_BUDGET_MAX_MS = 20.0

# Phân bố tải giả định theo giờ trong ngày.
# Chỉ ảnh hưởng timestamp, không phụ thuộc Label.
HOURLY_WEIGHTS = np.array(
    [
        0.20,  # 00:00
        0.15,  # 01:00
        0.12,  # 02:00
        0.10,  # 03:00
        0.10,  # 04:00
        0.15,  # 05:00
        0.35,  # 06:00
        0.65,  # 07:00
        0.85,  # 08:00
        0.95,  # 09:00
        0.80,  # 10:00
        0.55,  # 11:00
        0.45,  # 12:00
        0.50,  # 13:00
        0.65,  # 14:00
        0.80,  # 15:00
        0.95,  # 16:00
        1.05,  # 17:00
        1.20,  # 18:00
        1.30,  # 19:00
        1.25,  # 20:00
        1.00,  # 21:00
        0.65,  # 22:00
        0.35,  # 23:00
    ],
    dtype=np.float64,
)

HOURLY_PROBABILITIES = HOURLY_WEIGHTS / HOURLY_WEIGHTS.sum()

ID_PREFIXES = {
    "train": "TR",
    "validation": "VA",
    "test": "TE",
}


# ============================================================
# 2. VALIDATE CONFIGURATION
# ============================================================

def validate_configuration():
    """Kiểm tra các tham số cấu hình trước khi chạy."""

    if REFERENCE_PROFILE not in {"edge", "cloud", "random"}:
        raise ValueError(
            "REFERENCE_PROFILE phải là 'edge', 'cloud' hoặc 'random'."
        )

    if EDGE_INT7_P99_MS <= 0 or CLOUD_INT7_P99_MS <= 0:
        raise ValueError("Các giá trị P99 phải lớn hơn 0.")

    if DEADLINE_SLACK_MIN <= 0:
        raise ValueError("DEADLINE_SLACK_MIN phải lớn hơn 0.")

    if DEADLINE_SLACK_MAX < DEADLINE_SLACK_MIN:
        raise ValueError(
            "DEADLINE_SLACK_MAX phải >= DEADLINE_SLACK_MIN."
        )

    if NETWORK_QUEUE_BUDGET_MIN_MS < 0:
        raise ValueError(
            "NETWORK_QUEUE_BUDGET_MIN_MS không được âm."
        )

    if NETWORK_QUEUE_BUDGET_MAX_MS < NETWORK_QUEUE_BUDGET_MIN_MS:
        raise ValueError(
            "NETWORK_QUEUE_BUDGET_MAX_MS phải >= "
            "NETWORK_QUEUE_BUDGET_MIN_MS."
        )

    if not np.isclose(HOURLY_PROBABILITIES.sum(), 1.0):
        raise ValueError("Tổng xác suất theo giờ phải bằng 1.")


# ============================================================
# 3. HELPER FUNCTIONS
# ============================================================

def find_label_column(df: pd.DataFrame) -> str:
    """Tìm đúng một cột Label, không phân biệt hoa/thường."""

    candidates = [
        col
        for col in df.columns
        if str(col).strip().lower() == "label"
    ]

    if len(candidates) != 1:
        raise ValueError(
            "Không tìm được duy nhất một cột Label. "
            f"Các cột hiện có: {df.columns.tolist()}"
        )

    return candidates[0]


def generate_timestamps(
    n_samples: int,
    start_date: pd.Timestamp,
    rng: np.random.Generator,
) -> pd.DatetimeIndex:
    """
    Sinh timestamp độc lập với Label.

    Chia số request tương đối đều giữa các ngày.
    Giờ đến được chọn theo phân bố HOURLY_PROBABILITIES.
    Trong từng giờ, thời điểm đến được lấy ngẫu nhiên.
    """

    if n_samples == 0:
        return pd.DatetimeIndex([])

    n_days = max(
        1,
        int(np.ceil(n_samples / TARGET_REQUESTS_PER_DAY)),
    )

    # Chia request vào các ngày rồi xáo trộn thứ tự ngày.
    day_indices = np.arange(n_samples) % n_days
    rng.shuffle(day_indices)

    # Chọn giờ đến độc lập với nhãn.
    hours = rng.choice(
        np.arange(24),
        size=n_samples,
        p=HOURLY_PROBABILITIES,
    )

    # Thời điểm ngẫu nhiên bên trong mỗi giờ.
    ns_within_hour = rng.integers(
        low=0,
        high=3_600_000_000_000,
        size=n_samples,
        dtype=np.int64,
    )

    timestamps = (
        start_date
        + pd.to_timedelta(day_indices, unit="D")
        + pd.to_timedelta(hours, unit="h")
        + pd.to_timedelta(ns_within_hour, unit="ns")
    )

    return pd.DatetimeIndex(timestamps)


def generate_deadline_budget(
    n_samples: int,
    rng: np.random.Generator,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Tạo P99 tham chiếu và deadline budget cho từng request.

    deadline_budget_ms =
        reference_p99_latency_ms * slack_factor
        + network_queue_budget_ms

    Trả về:
        reference_profile
        reference_p99_latency_ms
        deadline_budget_ms
    """

    if REFERENCE_PROFILE == "edge":
        profiles = np.full(n_samples, "edge", dtype=object)

    elif REFERENCE_PROFILE == "cloud":
        profiles = np.full(n_samples, "cloud", dtype=object)

    else:
        # Mỗi request chọn một profile tham chiếu ngẫu nhiên.
        profiles = rng.choice(
            np.array(["edge", "cloud"], dtype=object),
            size=n_samples,
            p=[0.5, 0.5],
        )

    p99_values = np.where(
        profiles == "edge",
        EDGE_INT7_P99_MS,
        CLOUD_INT7_P99_MS,
    ).astype(np.float64)

    slack_factors = rng.uniform(
        low=DEADLINE_SLACK_MIN,
        high=DEADLINE_SLACK_MAX,
        size=n_samples,
    )

    network_queue_budget = rng.uniform(
        low=NETWORK_QUEUE_BUDGET_MIN_MS,
        high=NETWORK_QUEUE_BUDGET_MAX_MS,
        size=n_samples,
    )

    deadline_budget_ms = (
        p99_values * slack_factors
        + network_queue_budget
    )

    return profiles, p99_values, deadline_budget_ms


def print_label_distribution(
    df: pd.DataFrame,
    label_col: str,
    split_name: str,
):
    """In số lượng và tỷ lệ từng nhãn."""

    print(f"\nPhân bố nhãn - {split_name}")
    print("-" * 60)

    counts = df[label_col].value_counts(dropna=False)
    percentages = (
        df[label_col].value_counts(normalize=True, dropna=False) * 100
    )

    for label, count in counts.items():
        pct = percentages[label]
        print(
            f"{str(label):25s}: "
            f"{count:>12,} ({pct:>7.3f}%)"
        )


def print_hourly_distribution(
    df: pd.DataFrame,
    label_col: str,
    split_name: str,
):
    """In số request và số Attack theo giờ."""

    temp = df[[label_col, "timestamp"]].copy()
    temp["_hour"] = pd.to_datetime(temp["timestamp"]).dt.hour

    label_text = temp[label_col].astype(str).str.strip().str.lower()

    benign_mask = label_text.isin(
        ["0", "benign", "normal", "benigntraffic"]
    )

    # Nếu xác định được nhãn benign, coi các nhãn còn lại là Attack.
    # Nếu không, không tự ý suy diễn nhãn Attack.
    if benign_mask.any():
        temp["_is_attack"] = ~benign_mask
    else:
        temp["_is_attack"] = label_text.isin(
            ["1", "attack", "attacks", "malicious"]
        )

    print(f"\nPhân bố request theo giờ - {split_name}")
    print("-" * 65)
    print(f"{'Giờ':<15}{'Requests':>15}{'Attack':>15}{'Attack (%)':>15}")

    grouped = temp.groupby("_hour", sort=True)

    for hour in range(24):
        if hour not in grouped.groups:
            total = 0
            attacks = 0
        else:
            hour_df = grouped.get_group(hour)
            total = len(hour_df)
            attacks = int(hour_df["_is_attack"].sum())

        attack_pct = 100.0 * attacks / total if total else 0.0

        print(
            f"{hour:02d}:00-{hour:02d}:59"
            f"{total:>15,}"
            f"{attacks:>15,}"
            f"{attack_pct:>14.2f}%"
        )


# ============================================================
# 4. PROCESS ONE SPLIT
# ============================================================

def process_split(
    split_name: str,
    input_path: Path,
    output_path: Path,
    start_date: pd.Timestamp,
    seed: int,
) -> tuple[pd.Timestamp, dict]:
    """Đọc một split, tạo request và lưu thành file mới."""

    print("\n" + "=" * 85)
    print(f"PROCESSING: {split_name.upper()}")
    print("=" * 85)
    print(f"Input : {input_path}")
    print(f"Output: {output_path}")

    if not input_path.exists():
        raise FileNotFoundError(
            f"Không tìm thấy file đầu vào: {input_path}"
        )

    df = pd.read_csv(input_path, low_memory=False)

    if df.empty:
        raise ValueError(f"Tập {split_name} không có mẫu nào.")

    print(f"Số mẫu ban đầu: {len(df):,}")
    print(f"Số cột ban đầu: {len(df.columns)}")

    label_col = find_label_column(df)

    generated_columns = [
        "request_id",
        "timestamp",
        "deadline",
        "reference_profile",
        "reference_p99_latency_ms",
        "deadline_budget_ms",
    ]

    existing_columns = [
        col for col in generated_columns if col in df.columns
    ]

    if existing_columns:
        raise ValueError(
            f"File đầu vào đã chứa các cột request: {existing_columns}. "
            "Hãy dùng các file dataset gốc chưa chuyển thành request."
        )

    labels_before = df[label_col].value_counts(dropna=False).sort_index()

    rng = np.random.default_rng(seed)
    n_samples = len(df)

    # Timestamp không phụ thuộc vào Label.
    timestamps = generate_timestamps(
        n_samples=n_samples,
        start_date=start_date,
        rng=rng,
    )

    # Tạo P99 tham chiếu và ngân sách deadline.
    profiles, p99_values, deadline_budget_ms = generate_deadline_budget(
        n_samples=n_samples,
        rng=rng,
    )

    df["timestamp"] = timestamps
    df["reference_profile"] = profiles
    df["reference_p99_latency_ms"] = p99_values
    df["deadline_budget_ms"] = deadline_budget_ms

    # Deadline là thời điểm hết hạn tuyệt đối.
    df["deadline"] = (
        df["timestamp"]
        + pd.to_timedelta(df["deadline_budget_ms"], unit="ms")
    )

    # Sắp xếp theo thời điểm request đến.
    df = df.sort_values(
        "timestamp",
        kind="mergesort",
    ).reset_index(drop=True)

    # ID có prefix riêng cho mỗi split.
    prefix = ID_PREFIXES[split_name]

    df.insert(
        0,
        "request_id",
        [
            f"{prefix}_{i:09d}"
            for i in range(1, len(df) + 1)
        ],
    )

    # Định dạng timestamp và deadline dễ đọc.
    df["timestamp"] = pd.to_datetime(
        df["timestamp"]
    ).dt.strftime("%Y-%m-%d %H:%M:%S.%f")

    df["deadline"] = pd.to_datetime(
        df["deadline"]
    ).dt.strftime("%Y-%m-%d %H:%M:%S.%f")

    # Kiểm tra phân bố nhãn không bị thay đổi.
    labels_after = df[label_col].value_counts(dropna=False).sort_index()

    if not labels_before.equals(labels_after):
        raise RuntimeError(
            f"Phân bố nhãn bị thay đổi trong tập {split_name}."
        )

    if not df["request_id"].is_unique:
        raise RuntimeError("request_id bị trùng.")

    if df["timestamp"].isna().any() or df["deadline"].isna().any():
        raise RuntimeError("Phát hiện timestamp/deadline không hợp lệ.")

    if (df["deadline_budget_ms"] <= 0).any():
        raise RuntimeError("Deadline budget phải lớn hơn 0.")

    # Tạo thư mục nếu cần; không ghi đè file đầu vào.
    output_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(output_path, index=False, encoding="utf-8-sig")

    # Split tiếp theo bắt đầu ở ngày sau khoảng mô phỏng hiện tại.
    n_days = max(
        1,
        int(np.ceil(n_samples / TARGET_REQUESTS_PER_DAY)),
    )
    next_start_date = start_date + pd.Timedelta(days=n_days)

    # --------------------------------------------------------
    # REPORT
    # --------------------------------------------------------

    print("\nKẾT QUẢ")
    print("-" * 65)
    print(f"Số request                  : {len(df):,}")
    print(f"Số feature/cột gốc          : {len(df.columns) - len(generated_columns):,}")
    print(f"Cột nhãn                    : {label_col}")
    print(f"request_id duy nhất         : {df['request_id'].is_unique}")
    print(f"Timestamp đầu tiên          : {df['timestamp'].iloc[0]}")
    print(f"Timestamp cuối cùng         : {df['timestamp'].iloc[-1]}")
    print(f"Profile deadline            : {REFERENCE_PROFILE}")
    print(
        "P99 tham chiếu (ms)         : "
        f"min={df['reference_p99_latency_ms'].min():.6f}, "
        f"max={df['reference_p99_latency_ms'].max():.6f}"
    )
    print(
        "Deadline budget (ms)        : "
        f"min={df['deadline_budget_ms'].min():.6f}, "
        f"mean={df['deadline_budget_ms'].mean():.6f}, "
        f"P50={df['deadline_budget_ms'].quantile(0.50):.6f}, "
        f"P99={df['deadline_budget_ms'].quantile(0.99):.6f}, "
        f"max={df['deadline_budget_ms'].max():.6f}"
    )
    print(f"Đã lưu                      : {output_path}")

    print_label_distribution(df, label_col, split_name)
    print_hourly_distribution(df, label_col, split_name)

    report = {
        "split": split_name,
        "rows": len(df),
        "columns": len(df.columns),
        "label_column": label_col,
        "timestamp_start": df["timestamp"].iloc[0],
        "timestamp_end": df["timestamp"].iloc[-1],
        "deadline_budget_mean_ms": df["deadline_budget_ms"].mean(),
        "deadline_budget_p99_ms": df["deadline_budget_ms"].quantile(0.99),
        "output_path": str(output_path),
    }

    return next_start_date, report


# ============================================================
# 5. MAIN
# ============================================================

def main():
    validate_configuration()

    print("=" * 85)
    print("PREPROCESSING REQUESTS - CICIDS2017v2 INT7")
    print("=" * 85)

    print("\nP99 latency tham chiếu:")
    print(f"Edge INT7 : {EDGE_INT7_P99_MS:.6f} ms")
    print(f"Cloud INT7: {CLOUD_INT7_P99_MS:.6f} ms")

    print("\nCấu hình deadline:")
    print(f"Reference profile : {REFERENCE_PROFILE}")
    print(
        f"Slack factor      : "
        f"{DEADLINE_SLACK_MIN} - {DEADLINE_SLACK_MAX}"
    )
    print(
        f"Network/queue     : "
        f"{NETWORK_QUEUE_BUDGET_MIN_MS} - "
        f"{NETWORK_QUEUE_BUDGET_MAX_MS} ms"
    )
    print(f"Target requests/day: {TARGET_REQUESTS_PER_DAY:,}")

    current_start = SIMULATION_START
    reports = []

    for offset, split_name in enumerate(
        ["train", "validation", "test"]
    ):
        current_start, report = process_split(
            split_name=split_name,
            input_path=INPUT_FILES[split_name],
            output_path=OUTPUT_FILES[split_name],
            start_date=current_start,
            seed=RANDOM_SEED + offset,
        )
        reports.append(report)

    print("\n" + "=" * 85)
    print("HOÀN TẤT CHUYỂN DATASET THÀNH REQUEST")
    print("=" * 85)

    for report in reports:
        print(
            f"{report['split']:12s}: "
            f"{report['rows']:>12,} requests | "
            f"{report['output_path']}"
        )

    print("\nTỔNG KẾT")
    print("-" * 85)
    print(f"Tổng số request: {sum(r['rows'] for r in reports):,}")
    print("Các feature và nhãn gốc được giữ nguyên.")
    print("Mỗi bản ghi tạo thành một request.")
    print("Timestamp được sinh độc lập với nhãn.")
    print("Deadline được tính từ P99 tham chiếu và ngân sách bổ sung.")
    print("Các file đầu vào không bị ghi đè.")

    print("\nLƯU Ý:")
    print(
        "1. P99 inference không phải P99 end-to-end của hệ thống."
    )
    print(
        "2. Ngân sách mạng/hàng đợi hiện là giả định mô phỏng."
    )
    print(
        "3. Timestamp được sinh theo phân bố giờ giả định, "
        "không phải timestamp thu thập thực tế."
    )


if __name__ == "__main__":
    main()
