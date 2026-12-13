"""
CICFlowMeter -> AD1 feature name mapping.
"""

from schema import FEATURE_COLUMNS


SOURCE_ALIASES = {
    "Total Fwd Packets": "Total Fwd Packet",
    "Total Backward Packets": "Total Bwd packets",
    "Total Length of Fwd Packets": "Total Length of Fwd Packet",
    "Total Length of Bwd Packets": "Total Length of Bwd Packet",
    "Min Packet Length": "Packet Length Min",
    "Max Packet Length": "Packet Length Max",
    "CWE Flag Count": "CWR Flag Count",
    "Avg Fwd Segment Size": "Fwd Segment Size Avg",
    "Avg Bwd Segment Size": "Bwd Segment Size Avg",
    "Fwd Avg Bytes/Bulk": "Fwd Bytes/Bulk Avg",
    "Fwd Avg Packets/Bulk": "Fwd Packet/Bulk Avg",
    "Fwd Avg Bulk Rate": "Fwd Bulk Rate Avg",
    "Bwd Avg Bytes/Bulk": "Bwd Bytes/Bulk Avg",
    "Bwd Avg Packets/Bulk": "Bwd Packet/Bulk Avg",
    "Bwd Avg Bulk Rate": "Bwd Bulk Rate Avg",
    "Init_Win_bytes_forward": "FWD Init Win Bytes",
    "Init_Win_bytes_backward": "Bwd Init Win Bytes",
    "act_data_pkt_fwd": "Fwd Act Data Pkts",
    "min_seg_size_forward": "Fwd Seg Size Min",
}


def get_source_column(ad1_column):
    if ad1_column not in FEATURE_COLUMNS:
        raise KeyError(f"Unknown AD1 feature: {ad1_column}")

    return SOURCE_ALIASES.get(ad1_column, ad1_column)


if len(SOURCE_ALIASES) != 19:
    raise RuntimeError(
        f"Expected 19 aliases, got {len(SOURCE_ALIASES)}"
    )

if not set(SOURCE_ALIASES).issubset(set(FEATURE_COLUMNS)):
    raise RuntimeError("Mapping contains an unknown AD1 feature")
