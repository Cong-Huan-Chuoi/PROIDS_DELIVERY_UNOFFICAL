"""
PRO-IDS Feature Adapter.

Input:
    CICFlowMeter CSV

Outputs:
    - features77.csv
    - flow_metadata.csv
    - adapter_report.json

No scaling, imputation or feature fitting is performed.
"""

import argparse
import csv
import json
import sys

from collections import Counter
from pathlib import Path

from schema import FEATURE_COLUMNS, METADATA_COLUMNS
from mapping import SOURCE_ALIASES, get_source_column
from validator import validate_numeric


ALLOWED_PROTOCOLS = {"6", "17"}


def validate_header(header):
    header = [name.strip() for name in header]

    if len(header) != len(set(header)):
        raise ValueError("Duplicate input columns detected")

    source_columns = [
        get_source_column(name)
        for name in FEATURE_COLUMNS
    ]

    required = source_columns + list(METADATA_COLUMNS)

    missing = [name for name in required if name not in header]

    if missing:
        raise ValueError(f"Missing input columns: {missing}")

    if len(set(source_columns)) != 77:
        raise ValueError("Duplicate source feature mapping")

    index = {name: i for i, name in enumerate(header)}

    return index, source_columns


def convert_csv(input_file, output_dir):

    input_file = Path(input_file)
    output_dir = Path(output_dir)

    if not input_file.is_file():
        raise FileNotFoundError(input_file)

    output_dir.mkdir(parents=True, exist_ok=True)

    base = input_file.stem

    features_file = output_dir / f"{base}_features77.csv"
    metadata_file = output_dir / f"{base}_flow_metadata.csv"
    report_file = output_dir / f"{base}_adapter_report.json"

    features_tmp = output_dir / f"{base}_features77.tmp"
    metadata_tmp = output_dir / f"{base}_metadata.tmp"
    report_tmp = output_dir / f"{base}_report.tmp"

    total_rows = 0
    protocol_counts = Counter()
    label_counts = Counter()

    try:
        with open(
            input_file, "r", newline="", encoding="utf-8-sig"
        ) as source:

            reader = csv.reader(source)
            header = next(reader, None)

            if not header:
                raise ValueError("Empty input CSV")

            header = [name.strip() for name in header]

            index, source_columns = validate_header(header)

            feature_indices = [
                index[name] for name in source_columns
            ]

            metadata_indices = [
                index[name] for name in METADATA_COLUMNS
            ]

            used_columns = set(
                source_columns + list(METADATA_COLUMNS)
            )

            extra_columns = [
                name for name in header
                if name not in used_columns
            ]

            with open(
                features_tmp, "w", newline="", encoding="utf-8"
            ) as feature_output, open(
                metadata_tmp, "w", newline="", encoding="utf-8"
            ) as metadata_output:

                feature_writer = csv.writer(feature_output)
                metadata_writer = csv.writer(metadata_output)

                feature_writer.writerow(FEATURE_COLUMNS)

                metadata_writer.writerow(
                    ("flow_index",) + METADATA_COLUMNS
                )

                for row_number, row in enumerate(reader, start=2):

                    if not row:
                        continue

                    if len(row) != len(header):
                        raise ValueError(
                            f"Row {row_number}: expected "
                            f"{len(header)} columns, got {len(row)}"
                        )

                    feature_values = []

                    for name, column_index in zip(
                        FEATURE_COLUMNS, feature_indices
                    ):
                        value = validate_numeric(
                            row[column_index],
                            row_number,
                            name
                        )
                        feature_values.append(value)

                    # Only TCP and UDP are supported in this stage.
                    protocol_number = float(feature_values[0])

                    if (
                        not protocol_number.is_integer()
                        or str(int(protocol_number)) not in ALLOWED_PROTOCOLS
                    ):
                        raise ValueError(
                            f"Unsupported Protocol at row {row_number}: "
                            f"{feature_values[0]}"
                        )

                    metadata_values = [
                        row[i].strip() for i in metadata_indices
                    ]

                    # Require flow identity and timestamp.
                    for name, value in zip(
                        METADATA_COLUMNS[:6],
                        metadata_values[:6]
                    ):
                        if not value:
                            raise ValueError(
                                f"Empty metadata '{name}' "
                                f"at row {row_number}"
                            )

                    feature_writer.writerow(feature_values)

                    metadata_writer.writerow(
                        [total_rows + 1] + metadata_values
                    )

                    protocol_counts[str(int(protocol_number))] += 1
                    label_counts[metadata_values[-1]] += 1

                    total_rows += 1

        if total_rows == 0:
            raise ValueError("No flow records found")

        report = {
            "status": "PASS",
            "input_file": str(input_file),
            "total_records": total_rows,
            "input_columns": len(header),
            "feature_count": len(FEATURE_COLUMNS),
            "alias_count": len(SOURCE_ALIASES),
            "extra_input_columns": extra_columns,
            "allowed_protocols": sorted(ALLOWED_PROTOCOLS),
            "protocol_distribution": dict(protocol_counts),
            "label_distribution": dict(label_counts),
            "feature_order": list(FEATURE_COLUMNS),
            "features_file": str(features_file),
            "metadata_file": str(metadata_file)
        }

        with open(report_tmp, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=4, ensure_ascii=False)

        features_tmp.replace(features_file)
        metadata_tmp.replace(metadata_file)
        report_tmp.replace(report_file)

        print("=" * 60)
        print("PRO-IDS FEATURE ADAPTER")
        print("=" * 60)
        print("Status              : PASS")
        print(f"Input records       : {total_rows}")
        print(f"Input columns       : {len(header)}")
        print(f"AD1 features        : {len(FEATURE_COLUMNS)}")
        print(f"Mapped aliases      : {len(SOURCE_ALIASES)}")
        print(f"Extra input columns : {len(extra_columns)}")

        print("\nPROTOCOL DISTRIBUTION")
        for protocol, count in sorted(protocol_counts.items()):
            print(f"  {protocol}: {count}")

        print("\nOUTPUT FILES")
        print(f"  Features : {features_file}")
        print(f"  Metadata : {metadata_file}")
        print(f"  Report   : {report_file}")
        print("=" * 60)

    except Exception:
        for path in (features_tmp, metadata_tmp, report_tmp):
            path.unlink(missing_ok=True)
        raise


def main():

    parser = argparse.ArgumentParser(
        description="Convert CICFlowMeter CSV into AD1 77 features"
    )

    parser.add_argument("--input", required=True)
    parser.add_argument("--output-dir", required=True)

    args = parser.parse_args()

    try:
        convert_csv(args.input, args.output_dir)
    except Exception as error:
        print(
            f"FEATURE ADAPTER ERROR: {error}",
            file=sys.stderr
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
