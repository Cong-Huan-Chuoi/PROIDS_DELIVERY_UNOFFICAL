
"""
Preprocessing1.py
==========================================================
CICIDS2017v2 - Merge CSV files and remove duplicate columns

Input:
    D:/CICIDS2017v2/

Output:
    D:/PythonProject/2017v2/
        CICIDS2017v2_merged_raw.csv
        CICIDS2017v2_merged_cleaned.csv
        CICIDS2017v2_column_report.txt

Pipeline:
    1. Find and merge all input files.
    2. Inspect column names after merging.
    3. Detect duplicated columns by their values.
    4. Remove duplicated columns, including the redundant
       Fwd Header Length column if confirmed identical.
    5. Save the cleaned dataset and a column report.
==========================================================
"""

from pathlib import Path
import csv
import gc

import numpy as np
import pandas as pd


# ==========================================================
# 1. CONFIGURATION
# ==========================================================

INPUT_DIR = Path(r"D:\CICIDS2017v2")
OUTPUT_DIR = Path(r"D:\CICIDS2017v2")

RAW_OUTPUT = OUTPUT_DIR / "CICIDS2017v2_merged_raw.csv"
CLEAN_OUTPUT = OUTPUT_DIR / "CICIDS2017v2_merged_cleaned.csv"
REPORT_OUTPUT = OUTPUT_DIR / "CICIDS2017v2_column_report.txt"

CHUNK_SIZE = 100_000

# Read CSV files exported by CICFlowMeter.
# Do not include the generated output files as inputs.
SUPPORTED_SUFFIXES = (".csv", ".pcap_ISCX")


# ==========================================================
# 2. HELPER FUNCTIONS
# ==========================================================

def normalize_column_name(name):
    """Remove BOM and surrounding whitespace from a column name."""
    return str(name).replace("\ufeff", "").strip()


def get_csv_files():
    """Find input data files, excluding generated outputs."""
    excluded = {
        RAW_OUTPUT.resolve(),
        CLEAN_OUTPUT.resolve(),
    }

    files = sorted(
        path for path in INPUT_DIR.iterdir()
        if path.is_file()
        and path.suffix.lower() in SUPPORTED_SUFFIXES
        and path.resolve() not in excluded
    )

    return files


def read_header(file_path):
    """
    Read the CSV header only.
    utf-8-sig handles an optional UTF-8 BOM.
    """
    for encoding in ("utf-8-sig", "cp1252", "latin1"):
        try:
            with open(
                file_path,
                "r",
                encoding=encoding,
                newline="",
            ) as file:
                header = next(csv.reader(file))

            return [normalize_column_name(c) for c in header], encoding

        except UnicodeDecodeError:
            continue

    raise ValueError(f"Cannot decode header: {file_path}")


def inspect_columns(columns):
    """Print column names and identify repeated names."""
    print("\n" + "=" * 80)
    print("COLUMN INSPECTION")
    print("=" * 80)

    print(f"Total columns: {len(columns)}")

    seen = {}
    repeated_names = []

    for index, name in enumerate(columns):
        print(f"{index:03d}: {name}")

        if name in seen:
            repeated_names.append((index, name, seen[name]))
        else:
            seen[name] = index

    if repeated_names:
        print("\nRepeated column names:")
        for index, name, first_index in repeated_names:
            print(
                f"  Column {index}: {name!r} "
                f"(first occurrence at column {first_index})"
            )
    else:
        print("\nNo repeated column names found.")

    return repeated_names


def make_unique_names(columns):
    """
    Pandas may rename repeated CSV headers automatically.
    Assign explicit unique names while retaining the original
    names in the report.
    """
    counts = {}
    result = []

    for name in columns:
        count = counts.get(name, 0)
        counts[name] = count + 1

        if count == 0:
            result.append(name)
        else:
            result.append(f"{name}.{count}")

    return result


# ==========================================================
# 3. MERGE ALL FILES
# ==========================================================


def merge_files(files):
    print("\n" + "=" * 80)
    print("STEP 1 - MERGING INPUT FILES")
    print("=" * 80)

    expected_columns = None
    total_rows = 0

    # Xóa file ghép cũ để tránh dữ liệu bị nối lặp khi chạy lại.
    if RAW_OUTPUT.exists():
        RAW_OUTPUT.unlink()

    for file_index, file_path in enumerate(files, start=1):
        print(f"\n[{file_index}/{len(files)}] {file_path.name}")

        # Đọc header và xác định encoding.
        original_header, encoding = read_header(file_path)
        current_columns = make_unique_names(original_header)

        print(f"Encoding: {encoding}")
        print(f"Columns : {len(original_header)}")

        # Kiểm tra số lượng, tên và thứ tự cột.
        if expected_columns is None:
            expected_columns = current_columns
        elif current_columns != expected_columns:
            raise ValueError(
                f"\nColumn mismatch detected in {file_path.name}\n"
                "Column names or order differ from the first file."
            )

        file_rows = 0

        # Dùng đúng encoding đã xác định từ header.
        for chunk in pd.read_csv(
            file_path,
            encoding=encoding,
            header=0,
            names=current_columns,
            skiprows=1,
            chunksize=CHUNK_SIZE,
            low_memory=False,
            encoding_errors="replace",
        ):
            # Chuẩn hóa nhãn.
            if "Label" in chunk.columns:
                chunk["Label"] = (
                    chunk["Label"]
                    .astype("string")
                    .str.strip()
                )

            # Ghi header chỉ ở lần ghi đầu tiên.
            write_header = not RAW_OUTPUT.exists()

            chunk.to_csv(
                RAW_OUTPUT,
                mode="a",
                index=False,
                header=write_header,
            )

            rows = len(chunk)
            file_rows += rows
            total_rows += rows

        print(f"Rows merged from this file: {file_rows:,}")

    print("\n" + "-" * 80)
    print(f"Total files  : {len(files)}")
    print(f"Total rows   : {total_rows:,}")
    print(f"Total columns: {len(expected_columns)}")
    print(f"Raw dataset  : {RAW_OUTPUT}")

    return expected_columns, total_rows



# ==========================================================
# 4. INSPECT THE MERGED DATASET
# ==========================================================

def inspect_merged_header():
    """
    Inspect column names from the merged file, rather than
    assuming that all input files have the same schema.
    """
    with open(
        RAW_OUTPUT,
        "r",
        encoding="utf-8-sig",
        newline="",
    ) as file:
        merged_header = next(csv.reader(file))

    merged_header = [normalize_column_name(c) for c in merged_header]

    repeated_names = inspect_columns(merged_header)

    return merged_header, repeated_names


# ==========================================================
# 5. FIND COLUMNS WITH IDENTICAL VALUES
# ==========================================================

def find_duplicate_value_columns(columns):
    """
    Compare column values across the entire merged dataset.

    Two columns are considered duplicates only if every row
    has equal values in both columns.

    NaN/empty values at corresponding positions are treated
    as equal for this comparison.
    """
    print("\n" + "=" * 80)
    print("STEP 2 - CHECKING IDENTICAL COLUMN VALUES")
    print("=" * 80)

    # Remove only exact duplicate-value columns.
    # Compare each candidate against earlier columns.
    duplicate_indices = set()
    representative_indices = []

    for index, column in enumerate(columns):
        if index not in duplicate_indices:
            representative_indices.append(index)

    # Start with no confirmed duplicates.
    confirmed_pairs = []
    candidate_pairs = []

    # Columns with duplicate names are important candidates,
    # including Fwd Header Length and Fwd Header Length.1.
    for index, name in enumerate(columns):
        for earlier_index in range(index):
            earlier_name = columns[earlier_index]

            if name == earlier_name or name.startswith(
                earlier_name + "."
            ):
                candidate_pairs.append((earlier_index, index))

    # Always check Fwd Header Length columns, including
    # variants such as Fwd Header Length.1.
    fwd_indices = [
        i for i, name in enumerate(columns)
        if name == "Fwd Header Length"
        or name.startswith("Fwd Header Length.")
    ]

    for index in fwd_indices:
        for earlier_index in fwd_indices:
            if earlier_index < index:
                pair = (earlier_index, index)
                if pair not in candidate_pairs:
                    candidate_pairs.append(pair)

    # To safely identify duplicates across all rows, maintain
    # a boolean result for each candidate pair.
    equal_so_far = {pair: True for pair in candidate_pairs}

    row_count = 0

    for chunk in pd.read_csv(
        RAW_OUTPUT,
        chunksize=CHUNK_SIZE,
        low_memory=False,
    ):
        row_count += len(chunk)

        for left_index, right_index in candidate_pairs:
            if not equal_so_far[(left_index, right_index)]:
                continue

            left = chunk.iloc[:, left_index]
            right = chunk.iloc[:, right_index]

            # Compare numeric columns numerically where possible.
            left_num = pd.to_numeric(left, errors="coerce")
            right_num = pd.to_numeric(right, errors="coerce")

            both_missing = left.isna() & right.isna()
            numeric_equal = (
                left_num.eq(right_num)
                | (left_num.isna() & right_num.isna())
            )

            equal = (numeric_equal | both_missing).all()

            # If values cannot be parsed as numbers, also compare
            # their stripped textual representations.
            if not equal:
                left_text = left.astype("string").str.strip()
                right_text = right.astype("string").str.strip()

                text_equal = (
                    left_text.eq(right_text)
                    | (left_text.isna() & right_text.isna())
                ).all()

                if not text_equal:
                    equal_so_far[(left_index, right_index)] = False

    # Keep the first column and remove later columns only if
    # they match an earlier column over every row.
    for left_index, right_index in candidate_pairs:
        if equal_so_far[(left_index, right_index)]:
            confirmed_pairs.append((left_index, right_index))
            duplicate_indices.add(right_index)

    # Re-check candidate columns with the same name family.
    print(f"Rows checked: {row_count:,}")

    if confirmed_pairs:
        print("\nConfirmed duplicate columns:")
        for left_index, right_index in confirmed_pairs:
            print(
                f"  Remove index {right_index}: {columns[right_index]!r}; "
                f"identical to index {left_index}: "
                f"{columns[left_index]!r}"
            )
    else:
        print("No identical columns found among the checked candidates.")

    return duplicate_indices, confirmed_pairs


# ==========================================================
# 6. SAVE THE CLEANED DATASET
# ==========================================================

def save_cleaned_dataset(columns, duplicate_indices):
    print("\n" + "=" * 80)
    print("STEP 3 - SAVING CLEANED DATASET")
    print("=" * 80)

    keep_indices = [
        index for index in range(len(columns))
        if index not in duplicate_indices
    ]

    keep_columns = [columns[index] for index in keep_indices]

    if CLEAN_OUTPUT.exists():
        CLEAN_OUTPUT.unlink()

    total_rows = 0

    for chunk in pd.read_csv(
        RAW_OUTPUT,
        chunksize=CHUNK_SIZE,
        low_memory=False,
    ):
        # Select by position, not by name, because names can repeat.
        cleaned_chunk = chunk.iloc[:, keep_indices]
        cleaned_chunk.to_csv(
            CLEAN_OUTPUT,
            mode="a",
            index=False,
            header=not CLEAN_OUTPUT.exists() or (
                CLEAN_OUTPUT.stat().st_size == 0
            ),
        )
        total_rows += len(cleaned_chunk)

    print(f"Rows saved   : {total_rows:,}")
    print(f"Columns before: {len(columns)}")
    print(f"Columns after : {len(keep_columns)}")
    print(f"Removed       : {len(duplicate_indices)}")
    print(f"Cleaned file  : {CLEAN_OUTPUT}")

    return keep_columns, total_rows


# ==========================================================
# 7. WRITE REPORT
# ==========================================================

def write_report(
    files,
    original_columns,
    repeated_names,
    duplicate_indices,
    confirmed_pairs,
    final_columns,
    total_rows,
):
    with open(REPORT_OUTPUT, "w", encoding="utf-8") as report:
        report.write("CICIDS2017v2 PREPROCESSING REPORT\n")
        report.write("=" * 80 + "\n\n")

        report.write("INPUT FILES\n")
        for file_path in files:
            report.write(f"- {file_path.name}\n")

        report.write(f"\nTotal rows: {total_rows:,}\n")
        report.write(f"Original columns: {len(original_columns)}\n")
        report.write(f"Final columns: {len(final_columns)}\n")

        report.write("\nORIGINAL COLUMN NAMES\n")
        for index, name in enumerate(original_columns):
            report.write(f"{index:03d}: {name}\n")

        report.write("\nREPEATED COLUMN NAMES\n")
        if repeated_names:
            for index, name, first_index in repeated_names:
                report.write(
                    f"Index {index}: {name}; "
                    f"first occurrence at index {first_index}\n"
                )
        else:
            report.write("None\n")

        report.write("\nREMOVED IDENTICAL COLUMNS\n")
        if confirmed_pairs:
            for left_index, right_index in confirmed_pairs:
                report.write(
                    f"Removed [{right_index}] {original_columns[right_index]} "
                    f"because it matched [{left_index}] "
                    f"{original_columns[left_index]} in every row.\n"
                )
        else:
            report.write("None confirmed\n")

        report.write("\nFINAL COLUMN NAMES\n")
        for index, name in enumerate(final_columns):
            report.write(f"{index:03d}: {name}\n")

    print(f"Report saved: {REPORT_OUTPUT}")


# ==========================================================
# 8. MAIN
# ==========================================================

def main():
    print("=" * 80)
    print("CICIDS2017v2 - PREPROCESSING1")
    print("=" * 80)

    if not INPUT_DIR.exists():
        raise FileNotFoundError(
            f"Input directory does not exist: {INPUT_DIR}"
        )

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    files = get_csv_files()

    if not files:
        raise FileNotFoundError(
            f"No input files found in {INPUT_DIR}"
        )

    print(f"Input directory : {INPUT_DIR}")
    print(f"Output directory: {OUTPUT_DIR}")
    print(f"Files found     : {len(files)}")

    for file_path in files:
        print(f"  - {file_path.name}")

    # First merge all files.
    _, _ = merge_files(files)

    # Then inspect the actual merged header.
    merged_columns, repeated_names = inspect_merged_header()

    # Check candidate columns over all rows.
    duplicate_indices, confirmed_pairs = (
        find_duplicate_value_columns(merged_columns)
    )

    # Save the cleaned dataset.
    final_columns, total_rows = save_cleaned_dataset(
        merged_columns,
        duplicate_indices,
    )

    # Save an audit report.
    write_report(
        files,
        merged_columns,
        repeated_names,
        duplicate_indices,
        confirmed_pairs,
        final_columns,
        total_rows,
    )

    print("\n" + "=" * 80)
    print("PREPROCESSING1 COMPLETED")
    print("=" * 80)
    print(f"Raw data     : {RAW_OUTPUT}")
    print(f"Cleaned data : {CLEAN_OUTPUT}")
    print(f"Column report: {REPORT_OUTPUT}")


if __name__ == "__main__":
    main()
