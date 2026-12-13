"""
Validation utilities for AD1 feature values.

Reject:
- Empty values
- Non-numeric values
- NaN
- Positive/negative Infinity

No automatic imputation or value replacement.
"""

import math


def validate_numeric(value, row_number, feature_name):
    """
    Validate one feature value.

    Returns the original numeric string to preserve its value.
    """

    text = value.strip() if value is not None else ""

    if not text:
        raise ValueError(
            f"Empty value at row {row_number}, "
            f"feature '{feature_name}'"
        )

    try:
        number = float(text)
    except (ValueError, TypeError):
        raise ValueError(
            f"Non-numeric value '{text}' at row {row_number}, "
            f"feature '{feature_name}'"
        )

    if not math.isfinite(number):
        raise ValueError(
            f"Non-finite value '{text}' at row {row_number}, "
            f"feature '{feature_name}'"
        )

    return text
