
"""
Preprocessing2.py
============================================================
CICIDS2017v2 - Binary classification preprocessing

Input:
    D:/CICIDS2017v2/CICIDS2017v2_merged_cleaned.csv

Output directory:
    D:/CICIDS2017v2/

Processing:
    1. Remove identifier and timestamp columns.
    2. Convert BENIGN -> 0, all attacks -> 1.
    3. Split into train / validation / test = 70 / 15 / 15.
    4. Fit StandardScaler on TRAIN ONLY.
    5. Transform train, validation and test with the same scaler.
    6. Save datasets, scaler and preprocessing report.
============================================================
"""

from pathlib import Path
import json
import warnings

import joblib
import numpy as np
import pandas as pd

from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler


# ============================================================
# 1. CONFIGURATION
# ============================================================

INPUT_FILE = Path(
    r"D:\CICIDS2017v2\CICIDS2017v2_merged_cleaned.csv"
)

OUTPUT_DIR = Path(r"D:\CICIDS2017v2")

TRAIN_OUTPUT = OUTPUT_DIR / "CICIDS2017v2_train.csv"
VAL_OUTPUT = OUTPUT_DIR / "CICIDS2017v2_validation.csv"
TEST_OUTPUT = OUTPUT_DIR / "CICIDS2017v2_test.csv"

SCALER_OUTPUT = OUTPUT_DIR / "CICIDS2017v2_scaler.joblib"
REPORT_OUTPUT = OUTPUT_DIR / "CICIDS2017v2_preprocessing2_report.txt"
SCALER_STATS_OUTPUT = OUTPUT_DIR / "CICIDS2017v2_scaler_stats.csv"

RANDOM_STATE = 42

TRAIN_RATIO = 0.70
VAL_RATIO = 0.15
TEST_RATIO = 0.15

LABEL_COLUMN = "Label"

REMOVE_COLUMNS = [
    "Flow ID",
    "Source IP",
    "Source Port",
    "Destination IP",
    "Destination Port",
    "Timestamp",
]

# Chunk size for reading the input dataset.
CHUNK_SIZE = 200_000


# ============================================================
# 2. LOAD DATASET
# ============================================================

def load_dataset():
    print("=" * 80)
    print("STEP 1 - LOADING DATASET")
    print("=" * 80)

    if not INPUT_FILE.exists():
        raise FileNotFoundError(
            f"Input file not found: {INPUT_FILE}"
        )

    print(f"Input file: {INPUT_FILE}")

    # CICIDS2017v2 contains approximately 3.1 million rows.
    # Load the dataset once because stratified splitting requires
    # access to the complete label vector.
    df = pd.read_csv(
        INPUT_FILE,
        low_memory=False,
        encoding="utf-8-sig",
    )

    # Normalize column names and label whitespace.
    df.columns = [
        str(column).replace("\ufeff", "").strip()
        for column in df.columns
    ]

    print(f"Rows   : {len(df):,}")
    print(f"Columns: {len(df.columns)}")

    if df.columns.duplicated().any():
        duplicates = df.columns[df.columns.duplicated()].tolist()
        raise ValueError(
            f"Duplicate column names remain: {duplicates}"
        )

    if LABEL_COLUMN not in df.columns:
        raise ValueError(
            f"Required label column '{LABEL_COLUMN}' was not found."
        )

    return df


# ============================================================
# 3. CLEAN COLUMNS AND LABELS
# ============================================================

def clean_columns_and_labels(df):
    print("\n" + "=" * 80)
    print("STEP 2 - CLEANING COLUMNS AND LABELS")
    print("=" * 80)

    # Remove redundant Fwd Header Length column if it still exists.
    duplicate_column_candidates = [
        "Fwd Header Length.1",
    ]

    for column in duplicate_column_candidates:
        if column in df.columns:
            df.drop(columns=column, inplace=True)
            print(f"Removed duplicate column: {column}")

    # Remove identifier / address / timestamp columns.
    removed_columns = []

    for column in REMOVE_COLUMNS:
        if column in df.columns:
            df.drop(columns=column, inplace=True)
            removed_columns.append(column)

    print(f"Removed identifier/time columns: {removed_columns}")

    # Normalize label strings.
    df[LABEL_COLUMN] = (
        df[LABEL_COLUMN]
        .astype("string")
        .str.strip()
        .str.upper()
    )

    # Remove rows with missing labels.
    missing_labels = int(df[LABEL_COLUMN].isna().sum())

    if missing_labels > 0:
        print(f"Dropping rows with missing labels: {missing_labels:,}")
        df.dropna(subset=[LABEL_COLUMN], inplace=True)

    # Empty labels are invalid too.
    empty_mask = df[LABEL_COLUMN].eq("")
    empty_count = int(empty_mask.sum())

    if empty_count > 0:
        print(f"Dropping rows with empty labels: {empty_count:,}")
        df = df.loc[~empty_mask].copy()

    # Map BENIGN -> 0; all remaining labels -> 1.
    df[LABEL_COLUMN] = (
        df[LABEL_COLUMN] != "BENIGN"
    ).astype("int8")

    # Keep the label as the final column.
    feature_columns = [
        column for column in df.columns
        if column != LABEL_COLUMN
    ]

    df = df[feature_columns + [LABEL_COLUMN]]

    print(f"Rows after label cleaning: {len(df):,}")
    print(f"Feature count: {len(feature_columns)}")
    print("\nBinary label distribution:")
    print(df[LABEL_COLUMN].value_counts().sort_index())

    return df, feature_columns, removed_columns


# ============================================================
# 4. CONVERT FEATURES TO NUMERIC
# ============================================================

def convert_features_to_numeric(df, feature_columns):
    print("\n" + "=" * 80)
    print("STEP 3 - NUMERIC FEATURE VALIDATION")
    print("=" * 80)

    # CICIDS flow features should be numeric after removing
    # identifiers, IP addresses and timestamps.
    for column in feature_columns:
        df[column] = pd.to_numeric(
            df[column],
            errors="coerce",
        )

    # Replace positive/negative infinity with NaN.
    df[feature_columns] = df[feature_columns].replace(
        [np.inf, -np.inf],
        np.nan,
    )

    missing_before = int(
        df[feature_columns].isna().sum().sum()
    )

    print(f"Missing/invalid feature values: {missing_before:,}")

    if missing_before > 0:
        print(
            "Removing rows with NaN/Inf feature values "
            "to avoid fitting the scaler on invalid values."
        )

        valid_rows = df[feature_columns].notna().all(axis=1)
        removed_rows = int((~valid_rows).sum())

        df = df.loc[valid_rows].copy()

        print(f"Rows removed: {removed_rows:,}")

    if df.empty:
        raise ValueError(
            "No valid rows remain after numeric validation."
        )

    # StandardScaler does not benefit from constant features.
    constant_columns = [
        column for column in feature_columns
        if df[column].nunique(dropna=False) <= 1
    ]

    if constant_columns:
        print(f"Constant features detected: {constant_columns}")
        print("Keeping them; StandardScaler will handle zero variance.")

    print(f"Rows available for splitting: {len(df):,}")

    return df


# ============================================================
# 5. SPLIT DATASET
# ============================================================

def split_dataset(df, feature_columns):
    print("\n" + "=" * 80)
    print("STEP 4 - TRAIN / VALIDATION / TEST SPLIT")
    print("=" * 80)

    X = df[feature_columns]
    y = df[LABEL_COLUMN]

    # First split: 70% train, 30% temporary.
    X_train, X_temp, y_train, y_temp = train_test_split(
        X,
        y,
        test_size=(VAL_RATIO + TEST_RATIO),
        random_state=RANDOM_STATE,
        stratify=y,
    )

    # Split the temporary set equally into validation and test:
    # 15% / 30% = 50%.
    relative_test_ratio = TEST_RATIO / (VAL_RATIO + TEST_RATIO)

    X_val, X_test, y_val, y_test = train_test_split(
        X_temp,
        y_temp,
        test_size=relative_test_ratio,
        random_state=RANDOM_STATE,
        stratify=y_temp,
    )

    print(f"Train      : {len(X_train):,} rows")
    print(f"Validation : {len(X_val):,} rows")
    print(f"Test       : {len(X_test):,} rows")

    return (
        X_train, X_val, X_test,
        y_train, y_val, y_test,
    )


# ============================================================
# 6. FIT SCALER ON TRAIN ONLY
# ============================================================

def normalize_data(
    X_train,
    X_val,
    X_test,
    feature_columns,
):
    print("\n" + "=" * 80)
    print("STEP 5 - STANDARD SCALING")
    print("=" * 80)

    scaler = StandardScaler()

    # IMPORTANT:
    # Fit ONLY on the training set to prevent data leakage.
    X_train_scaled = scaler.fit_transform(X_train)

    # Validation/test must use the same training statistics.
    X_val_scaled = scaler.transform(X_val)
    X_test_scaled = scaler.transform(X_test)

    # Convert back to DataFrames for readable CSV outputs.
    X_train_scaled = pd.DataFrame(
        X_train_scaled,
        columns=feature_columns,
        index=X_train.index,
    )

    X_val_scaled = pd.DataFrame(
        X_val_scaled,
        columns=feature_columns,
        index=X_val.index,
    )

    X_test_scaled = pd.DataFrame(
        X_test_scaled,
        columns=feature_columns,
        index=X_test.index,
    )

    print("Scaler fit on TRAIN only.")
    print("Validation and test transformed with the same scaler.")

    print(
        "Training mean after scaling (max absolute): "
        f"{np.abs(X_train_scaled.mean()).max():.8f}"
    )

    print(
        "Training std after scaling (max absolute deviation from 1): "
        f"{np.abs(X_train_scaled.std(ddof=0) - 1).max():.8f}"
    )

    return (
        X_train_scaled,
        X_val_scaled,
        X_test_scaled,
        scaler,
    )


# ============================================================
# 7. SAVE DATASETS AND SCALER
# ============================================================

def save_outputs(
    X_train,
    X_val,
    X_test,
    y_train,
    y_val,
    y_test,
    scaler,
    feature_columns,
):
    print("\n" + "=" * 80)
    print("STEP 6 - SAVING OUTPUTS")
    print("=" * 80)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    train_df = X_train.copy()
    train_df[LABEL_COLUMN] = y_train.reindex(train_df.index)

    val_df = X_val.copy()
    val_df[LABEL_COLUMN] = y_val.reindex(val_df.index)

    test_df = X_test.copy()
    test_df[LABEL_COLUMN] = y_test.reindex(test_df.index)

    # Store label as the final column.
    train_df = train_df[feature_columns + [LABEL_COLUMN]]
    val_df = val_df[feature_columns + [LABEL_COLUMN]]
    test_df = test_df[feature_columns + [LABEL_COLUMN]]

    train_df.to_csv(TRAIN_OUTPUT, index=False)
    val_df.to_csv(VAL_OUTPUT, index=False)
    test_df.to_csv(TEST_OUTPUT, index=False)

    # Persist mean_, var_, scale_, feature_names_in_, etc.
    joblib.dump(scaler, SCALER_OUTPUT)

    # Also save human-readable training statistics.
    scaler_stats = pd.DataFrame({
        "feature": feature_columns,
        "mean": scaler.mean_,
        "variance": scaler.var_,
        "scale": scaler.scale_,
    })

    scaler_stats.to_csv(
        SCALER_STATS_OUTPUT,
        index=False,
    )

    print(f"Train dataset      : {TRAIN_OUTPUT}")
    print(f"Validation dataset : {VAL_OUTPUT}")
    print(f"Test dataset       : {TEST_OUTPUT}")
    print(f"Scaler             : {SCALER_OUTPUT}")
    print(f"Scaler statistics  : {SCALER_STATS_OUTPUT}")

    return train_df, val_df, test_df


# ============================================================
# 8. WRITE REPORT
# ============================================================

def write_report(
    original_rows,
    final_rows,
    original_columns,
    final_feature_columns,
    removed_columns,
    train_df,
    val_df,
    test_df,
    scaler,
):
    with open(REPORT_OUTPUT, "w", encoding="utf-8") as file:
        file.write("CICIDS2017v2 - PREPROCESSING2 REPORT\n")
        file.write("=" * 80 + "\n\n")

        file.write(f"Input file: {INPUT_FILE}\n")
        file.write(f"Output directory: {OUTPUT_DIR}\n\n")

        file.write(f"Original rows: {original_rows:,}\n")
        file.write(f"Rows after cleaning: {final_rows:,}\n")
        file.write(f"Original columns: {original_columns}\n")
        file.write(f"Final feature count: {len(final_feature_columns)}\n\n")

        file.write("Removed identifier/time columns:\n")
        for column in removed_columns:
            file.write(f"  - {column}\n")

        file.write("\nLabel mapping:\n")
        file.write("  BENIGN -> 0\n")
        file.write("  All other labels -> 1\n")

        file.write("\nDataset split:\n")
        file.write(f"  Train: {len(train_df):,} ({len(train_df) / final_rows:.2%})\n")
        file.write(f"  Validation: {len(val_df):,} ({len(val_df) / final_rows:.2%})\n")
        file.write(f"  Test: {len(test_df):,} ({len(test_df) / final_rows:.2%})\n")

        file.write("\nLabel distributions:\n")
        for name, dataset in [
            ("Train", train_df),
            ("Validation", val_df),
            ("Test", test_df),
        ]:
            file.write(f"\n{name}:\n")
            for label, count in dataset[LABEL_COLUMN].value_counts().sort_index().items():
                file.write(f"  Label {label}: {count:,}\n")

        file.write("\nStandardScaler:\n")
        file.write("  Fitted on training data only.\n")
        file.write("  Validation/test transformed using training statistics.\n")
        file.write(f"  Scaler file: {SCALER_OUTPUT}\n")
        file.write(f"  Statistics: {SCALER_STATS_OUTPUT}\n")

    print(f"Report: {REPORT_OUTPUT}")


# ============================================================
# 9. MAIN
# ============================================================

def main():
    print("=" * 80)
    print("CICIDS2017v2 - PREPROCESSING2")
    print("=" * 80)

    df = load_dataset()
    original_rows = len(df)
    original_columns = len(df.columns)

    df, feature_columns, removed_columns = clean_columns_and_labels(df)

    df = convert_features_to_numeric(df, feature_columns)

    # Numeric validation may have removed rows.
    final_rows = len(df)

    (
        X_train, X_val, X_test,
        y_train, y_val, y_test,
    ) = split_dataset(df, feature_columns)

    (
        X_train_scaled,
        X_val_scaled,
        X_test_scaled,
        scaler,
    ) = normalize_data(
        X_train,
        X_val,
        X_test,
        feature_columns,
    )

    train_df, val_df, test_df = save_outputs(
        X_train_scaled,
        X_val_scaled,
        X_test_scaled,
        y_train,
        y_val,
        y_test,
        scaler,
        feature_columns,
    )

    write_report(
        original_rows,
        final_rows,
        original_columns,
        feature_columns,
        removed_columns,
        train_df,
        val_df,
        test_df,
        scaler,
    )

    print("\n" + "=" * 80)
    print("PREPROCESSING2 COMPLETED SUCCESSFULLY")
    print("=" * 80)
    print(f"Train      : {len(train_df):,}")
    print(f"Validation : {len(val_df):,}")
    print(f"Test       : {len(test_df):,}")
    print(f"Features   : {len(feature_columns)}")
    print(f"Output dir : {OUTPUT_DIR}")


if __name__ == "__main__":
    main()
