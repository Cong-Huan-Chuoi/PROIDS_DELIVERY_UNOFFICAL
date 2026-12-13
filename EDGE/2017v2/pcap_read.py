# ============================================================
# pcap_read.py
#
# Mục đích:
#   Đọc và kiểm tra file PCAP/PCAPNG.
#   Hiển thị các packet đầu tiên tương tự head() của pandas.
#
# Chức năng:
#   1. Kiểm tra định dạng file.
#   2. Kiểm tra PCAP global header.
#   3. Đọc N packet đầu tiên.
#   4. Hiển thị timestamp, packet size, protocol, IP, port.
#   5. Hiển thị packet summary.
#   6. Hiển thị chi tiết packet.
#   7. Hiển thị raw hex.
#   8. Có chế độ scan toàn bộ file để thống kê.
#
# Không sửa file PCAP gốc.
# Không load toàn bộ file vào RAM.
# ============================================================

import argparse
import struct
from pathlib import Path
from datetime import datetime, timezone

from scapy.utils import PcapReader
from scapy.layers.l2 import Ether, Dot3, LLC, SNAP
from scapy.layers.inet import IP, TCP, UDP, ICMP
from scapy.layers.inet6 import IPv6
from scapy.contrib.cdp import CDPv2_HDR
from scapy.layers.ldap import LDAP
from scapy.layers.dhcp6 import DHCP6

# ============================================================
# CONSTANTS
# ============================================================

PCAP_GLOBAL_HEADER_SIZE = 24

PCAP_MAGIC = {
    b"\xd4\xc3\xb2\xa1": ("Little-endian", "Microsecond"),
    b"\xa1\xb2\xc3\xd4": ("Big-endian", "Microsecond"),
    b"\x4d\x3c\xb2\xa1": ("Little-endian", "Nanosecond"),
    b"\xa1\xb2\x3c\x4d": ("Big-endian", "Nanosecond"),
}

PCAPNG_MAGIC = b"\x0a\x0d\x0d\x0a"


# ============================================================
# FILE FORMAT DETECTION
# ============================================================

def detect_capture_format(file_path):
    """
    Đọc magic bytes để xác định PCAP hoặc PCAPNG.

    Returns:
        dict thông tin format.
    """

    with open(file_path, "rb") as f:
        magic = f.read(4)

    if magic == PCAPNG_MAGIC:
        return {
            "format": "PCAPNG",
            "magic": magic.hex(),
            "valid": True,
            "details": "PCAP Next Generation",
        }

    if magic in PCAP_MAGIC:
        endian, precision = PCAP_MAGIC[magic]

        return {
            "format": "PCAP",
            "magic": magic.hex(),
            "valid": True,
            "endian": endian,
            "precision": precision,
        }

    return {
        "format": "UNKNOWN",
        "magic": magic.hex(),
        "valid": False,
    }


# ============================================================
# CLASSIC PCAP HEADER
# ============================================================

def read_pcap_global_header(file_path):
    """
    Đọc global header của classic PCAP.

    Global header:
        4 bytes : Magic number
        2 bytes : Major version
        2 bytes : Minor version
        4 bytes : Timezone correction
        4 bytes : Timestamp accuracy
        4 bytes : Snaplen
        4 bytes : Link-layer type

    Tổng cộng: 24 bytes.
    """

    with open(file_path, "rb") as f:
        header = f.read(PCAP_GLOBAL_HEADER_SIZE)

    if len(header) < PCAP_GLOBAL_HEADER_SIZE:
        raise ValueError("File quá nhỏ, không đủ PCAP global header.")

    magic = header[:4]

    if magic not in PCAP_MAGIC:
        raise ValueError(
            "Không phải classic PCAP hoặc PCAP không hợp lệ."
        )

    endian, precision = PCAP_MAGIC[magic]

    byte_order = "<" if endian == "Little-endian" else ">"

    major, minor, timezone_offset, sigfigs, snaplen, network = (
        struct.unpack(byte_order + "HHIIII", header[4:])
    )

    return {
        "magic": magic.hex(),
        "endian": endian,
        "precision": precision,
        "version": f"{major}.{minor}",
        "timezone_offset": timezone_offset,
        "sigfigs": sigfigs,
        "snaplen": snaplen,
        "linktype": network,
    }


# ============================================================
# LINKTYPE INTERPRETATION
# ============================================================

def linktype_name(linktype):
    """
    Một số link-layer type phổ biến.
    """

    mapping = {
        0: "BSD loopback",
        1: "Ethernet",
        6: "IEEE 802.5 Token Ring",
        9: "PPP",
        12: "Raw IP",
        50: "PPP HDLC",
        51: "ATM",
        101: "Raw IP",
        104: "802.11",
        105: "IEEE 802.11",
        113: "Linux cooked capture",
        127: "Radiotap",
        276: "Linux cooked capture v2",
    }

    return mapping.get(linktype, "Unknown/Other")


# ============================================================
# PACKET INFORMATION
# ============================================================

def get_packet_protocol(packet):
    """
        Xác định giao thức cụ thể nhất mà Scapy nhận diện được.

        Ưu tiên giao thức tầng ứng dụng trước tầng vận chuyển.
        """

    # Cisco Discovery Protocol
    if packet.haslayer(CDPv2_HDR):
        return "CDP"

    # LDAP / Active Directory
    if packet.haslayer(LDAP):
        return "LDAP"

    # DHCPv6
    if packet.haslayer(DHCP6):
        return "DHCPv6"

    # Tầng vận chuyển
    if packet.haslayer(TCP):
        return "TCP"

    if packet.haslayer(UDP):
        return "UDP"

    if packet.haslayer(ICMP):
        return "ICMP"

    # Tầng mạng
    if packet.haslayer(IP):
        return "IPv4"

    if packet.haslayer(IPv6):
        return "IPv6"

    # Giao thức Layer 2
    if packet.haslayer(SNAP):
        return "SNAP/Other"

    if packet.haslayer(Dot3):
        return "802.3/Other"

    if packet.haslayer(Ether):
        return "Ethernet/Other"

    return "Other"


def get_packet_addresses(packet):
    """
    Trích xuất source/destination.
    """

    src = "-"
    dst = "-"

    if IP in packet:
        src = packet[IP].src
        dst = packet[IP].dst

    elif IPv6 in packet:
        src = packet[IPv6].src
        dst = packet[IPv6].dst

    elif Ether in packet:
        src = packet[Ether].src
        dst = packet[Ether].dst

    return src, dst


def get_packet_ports(packet):
    """
    Trích xuất port nếu là TCP hoặc UDP.
    """

    if TCP in packet:
        return packet[TCP].sport, packet[TCP].dport

    if UDP in packet:
        return packet[UDP].sport, packet[UDP].dport

    return "-", "-"


def get_packet_layers(packet):
    """
    Liệt kê tất cả các layer trong packet.
    """

    layers = []

    current = packet

    while current:
        layers.append(current.__class__.__name__)

        if not hasattr(current, "payload"):
            break

        current = current.payload

        if current.__class__.__name__ == "NoPayload":
            break

    return " / ".join(layers)


# ============================================================
# PACKET DISPLAY
# ============================================================

def print_packet(packet, packet_number, detail=False, show_hex=False):
    """
    In thông tin packet.
    """

    timestamp = float(packet.time)

    timestamp_string = datetime.fromtimestamp(
        timestamp
    ).strftime("%Y-%m-%d %H:%M:%S.%f")

    packet_size = len(packet)

    protocol = get_packet_protocol(packet)

    src, dst = get_packet_addresses(packet)

    sport, dport = get_packet_ports(packet)

    layers = get_packet_layers(packet)

    print("=" * 100)

    print(f"Packet #{packet_number}")

    print(f"Timestamp     : {timestamp_string}")

    print(f"Packet size   : {packet_size} bytes")

    print(f"Protocol      : {protocol}")

    print(f"Source        : {src}")

    print(f"Destination   : {dst}")

    print(f"Source port   : {sport}")

    print(f"Destination   : {dport}")

    print(f"Layers        : {layers}")

    print(f"Summary       : {packet.summary()}")

    # --------------------------------------------------------
    # Chi tiết packet
    # --------------------------------------------------------

    if detail:
        print("\n[PACKET DETAIL]")

        packet.show()

    # --------------------------------------------------------
    # Raw hexadecimal
    # --------------------------------------------------------

    if show_hex:

        raw_data = bytes(packet)

        print("\n[RAW HEX]")

        print(raw_data.hex(" "))

    print()


# ============================================================
# INSPECT PACKET FILE
# ============================================================

def inspect_pcap(
    file_path,
    count=5,
    detail=False,
    show_hex=False,
    scan=False,
):
    """
    Đọc và kiểm tra file PCAP.

    count:
        Số packet đầu tiên cần hiển thị.

    detail:
        Hiển thị packet.show().

    show_hex:
        Hiển thị raw bytes dạng hex.

    scan:
        Đọc toàn bộ file để thống kê số packet,
        protocol và packet size.
    """

    file_path = Path(file_path)

    if not file_path.exists():
        print(f"[ERROR] Không tìm thấy file: {file_path}")
        return

    if not file_path.is_file():
        print(f"[ERROR] Đường dẫn không phải file: {file_path}")
        return

    file_size = file_path.stat().st_size

    print("=" * 100)
    print("PCAP READ / INSPECTION TOOL")
    print("=" * 100)

    print(f"File          : {file_path}")
    print(f"File size     : {file_size:,} bytes")
    print(f"File size     : {file_size / (1024 ** 2):.2f} MB")
    print()

    # --------------------------------------------------------
    # Kiểm tra định dạng
    # --------------------------------------------------------

    format_info = detect_capture_format(file_path)

    print("[FILE FORMAT]")

    print(f"Format        : {format_info['format']}")

    print(f"Magic bytes   : {format_info['magic']}")

    if not format_info["valid"]:

        print("[ERROR] File format không được nhận diện.")

        return

    # --------------------------------------------------------
    # Classic PCAP header
    # --------------------------------------------------------

    if format_info["format"] == "PCAP":

        header_info = read_pcap_global_header(file_path)

        print("\n[PCAP GLOBAL HEADER]")

        print(f"Byte order    : {header_info['endian']}")

        print(f"Timestamp     : {header_info['precision']}")

        print(f"Version       : {header_info['version']}")

        print(f"Snaplen       : {header_info['snaplen']:,} bytes")

        print(f"Linktype      : {header_info['linktype']}")

        print(f"Linktype name : {linktype_name(header_info['linktype'])}")

    else:

        print("\n[PCAPNG]")

        print("File sử dụng định dạng PCAPNG.")

        print(
            "Linktype có thể thay đổi theo từng Interface Description Block."
        )

        print(
            "Thông tin interface sẽ được kiểm tra thông qua Scapy."
        )

    # --------------------------------------------------------
    # Đọc packet
    # --------------------------------------------------------

    print("\n[PACKET INSPECTION]")

    print(f"Đọc {count} packet đầu tiên...\n")

    packet_count = 0

    protocol_counts = {}

    packet_size_min = None

    packet_size_max = 0

    packet_size_total = 0

    invalid_packets = 0

    try:

        with PcapReader(str(file_path)) as reader:

            # ------------------------------------------------
            # Đọc N packet đầu
            # ------------------------------------------------

            for packet in reader:

                packet_count += 1

                packet_size = len(packet)

                protocol = get_packet_protocol(packet)

                protocol_counts[protocol] = (
                    protocol_counts.get(protocol, 0) + 1
                )

                packet_size_total += packet_size

                if packet_size_min is None:
                    packet_size_min = packet_size

                packet_size_min = min(
                    packet_size_min,
                    packet_size
                )

                packet_size_max = max(
                    packet_size_max,
                    packet_size
                )

                if packet_count <= count:

                    print_packet(
                        packet=packet,
                        packet_number=packet_count,
                        detail=detail,
                        show_hex=show_hex,
                    )

                # --------------------------------------------
                # Nếu chỉ xem N packet thì dừng
                # --------------------------------------------

                if not scan and packet_count >= count:
                    break

    except Exception as e:

        print("\n[ERROR] Lỗi khi đọc PCAP:")

        print(e)

        return

    # --------------------------------------------------------
    # Tổng kết
    # --------------------------------------------------------

    print("=" * 100)

    print("[SUMMARY]")

    print(f"Packets read       : {packet_count:,}")

    if packet_count > 0:

        print(f"Packet size min    : {packet_size_min:,} bytes")

        print(f"Packet size max    : {packet_size_max:,} bytes")

        print(
            f"Packet size average: "
            f"{packet_size_total / packet_count:.2f} bytes"
        )

    print("\n[PROTOCOL COUNTS]")

    for protocol, amount in sorted(
        protocol_counts.items(),
        key=lambda x: x[1],
        reverse=True,
    ):

        print(f"{protocol:15s}: {amount:,}")

    if scan:

        print("\n[SCAN MODE]")

        print("Đã đọc tuần tự toàn bộ file.")

    else:

        print("\n[QUICK MODE]")

        print("Chỉ đọc các packet cần thiết để xem thử.")

        print("Không xác định tổng số packet của file.")

    print("=" * 100)


# ============================================================
# CLI
# ============================================================

def main():

    parser = argparse.ArgumentParser(
        description="Đọc và kiểm tra PCAP/PCAPNG."
    )

    parser.add_argument(
        "file",
        type=str,
        help="Đường dẫn tới file PCAP/PCAPNG.",
    )

    parser.add_argument(
        "--count",
        type=int,
        default=5,
        help="Số packet đầu tiên muốn hiển thị. Default=5.",
    )

    parser.add_argument(
        "--detail",
        action="store_true",
        help="Hiển thị chi tiết cấu trúc packet.",
    )

    parser.add_argument(
        "--hex",
        action="store_true",
        help="Hiển thị raw bytes dạng hexadecimal.",
    )

    parser.add_argument(
        "--scan",
        action="store_true",
        help="Đọc toàn bộ file để thống kê.",
    )

    args = parser.parse_args()

    if args.count <= 0:

        parser.error("--count phải lớn hơn 0")

    inspect_pcap(
        file_path=args.file,
        count=args.count,
        detail=args.detail,
        show_hex=args.hex,
        scan=args.scan,
    )


if __name__ == "__main__":
    main()