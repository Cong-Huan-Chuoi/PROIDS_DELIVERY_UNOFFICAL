
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
pcap_tool.py

Chia file PCAP / PCAPNG thành các file nhỏ hơn.

Hỗ trợ:
- Classic PCAP: little-endian, big-endian,
  timestamp microsecond và nanosecond.
- PCAPNG: little-endian, big-endian, nhiều section.
- Các packet block PCAPNG: EPB, PB, SPB.
- Giữ nguyên dữ liệu packet, không decode hoặc serialize lại.
- Mỗi chunk có header cần thiết để có thể đọc độc lập.

Ví dụ:
    python pcap_tool.py "E:\\PCAP\\Friday.pcap" --size 250

    python pcap_tool.py "E:\\PCAP" --size 250

    python pcap_tool.py "E:\\PCAP" --size 250 --recursive

Dung lượng --size tính theo MiB.
250 MiB = 250 * 1024 * 1024 bytes.

Lưu ý:
--size là ngưỡng chia file, không phải giới hạn tuyệt đối.
Một chunk có thể lớn hơn một chút do không cắt giữa packet.
"""

import argparse
import struct
import sys

from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterable, Optional


# ============================================================
# CONSTANTS
# ============================================================

PCAPNG_SHB_MAGIC = b"\x0a\x0d\x0d\x0a"

PCAPNG_BOM_LITTLE = b"\x4d\x3c\x2b\x1a"
PCAPNG_BOM_BIG = b"\x1a\x2b\x3c\x4d"

PCAP_MAGICS = {
    b"\xd4\xc3\xb2\xa1": ("<", "microsecond"),
    b"\xa1\xb2\xc3\xd4": (">", "microsecond"),
    b"\x4d\x3c\xb2\xa1": ("<", "nanosecond"),
    b"\xa1\xb2\x3c\x4d": (">", "nanosecond"),
}

PCAPNG_IDB = 0x00000001
PCAPNG_PB = 0x00000002
PCAPNG_SPB = 0x00000003
PCAPNG_NRB = 0x00000004
PCAPNG_EPB = 0x00000006
PCAPNG_DSB = 0x0000000A

SUPPORTED_EXTENSIONS = {
    ".pcap",
    ".pcapng",
    ".cap"
}


# ============================================================
# EXCEPTIONS AND BASIC FUNCTIONS
# ============================================================

class CaptureFormatError(Exception):
    """Lỗi khi file capture bị thiếu dữ liệu hoặc sai định dạng."""


def read_exact(
    stream: BinaryIO,
    size: int,
    description: str
) -> bytes:
    """
    Đọc chính xác size bytes.

    Nếu file không đủ dữ liệu thì báo lỗi thay vì tiếp tục
    tạo ra file capture không hoàn chỉnh.
    """

    data = stream.read(size)

    if len(data) != size:
        raise CaptureFormatError(
            f"File không đầy đủ khi đọc {description}: "
            f"cần {size} bytes, chỉ đọc được {len(data)} bytes."
        )

    return data


def detect_capture_format(path: Path) -> str:
    """
    Nhận diện định dạng thông qua 4 magic bytes đầu tiên.
    Không dựa vào phần mở rộng của file.
    """

    with path.open("rb") as f:
        magic = f.read(4)

    if magic == PCAPNG_SHB_MAGIC:
        return "pcapng"

    if magic in PCAP_MAGICS:
        return "pcap"

    raise CaptureFormatError(
        f"Không nhận diện được định dạng file: {path.name}"
    )


# ============================================================
# CHUNK INFORMATION
# ============================================================

@dataclass
class ChunkInfo:
    path: Path
    size_bytes: int
    packet_count: int


# ============================================================
# CHUNK WRITER
# ============================================================

class ChunkWriter:
    """
    Quản lý việc tạo các file chunk.

    Mỗi chunk:
    - Có tên dạng filename_part001.pcapng.
    - Được ghi qua file tạm trước.
    - Chỉ đổi sang tên chính thức sau khi ghi hoàn tất.
    """

    def __init__(
        self,
        output_dir: Path,
        stem: str,
        extension: str,
        target_size: int,
        overwrite: bool
    ):

        self.output_dir = output_dir
        self.stem = stem
        self.extension = extension
        self.target_size = target_size
        self.overwrite = overwrite

        self.index = 0

        self.file = None
        self.temp_path = None
        self.final_path = None

        self.current_size = 0
        self.current_packets = 0

        self.results = []

        self.output_dir.mkdir(
            parents=True,
            exist_ok=True
        )

    def _write(self, data: bytes):
        if self.file is None:
            raise RuntimeError(
                "Chưa mở file chunk để ghi."
            )

        self.file.write(data)
        self.current_size += len(data)

    def start_chunk(self, prefix_blocks: Iterable[bytes]):
        """
        Đóng chunk trước đó và mở chunk mới.

        prefix_blocks chứa header và metadata cần thiết
        để chunk mới có thể được đọc độc lập.
        """

        self.finish_chunk()

        self.index += 1

        filename = (
            f"{self.stem}_part{self.index:03d}"
            f"{self.extension}"
        )

        self.final_path = self.output_dir / filename

        self.temp_path = self.output_dir / (
            filename + ".tmp"
        )

        if self.final_path.exists():

            if not self.overwrite:
                raise FileExistsError(
                    f"File đã tồn tại: {self.final_path}. "
                    "Dùng --overwrite nếu muốn ghi đè."
                )

            self.final_path.unlink()

        if self.temp_path.exists():

            if not self.overwrite:
                raise FileExistsError(
                    f"File tạm đã tồn tại: {self.temp_path}."
                )

            self.temp_path.unlink()

        self.file = self.temp_path.open("wb")

        self.current_size = 0
        self.current_packets = 0

        for block in prefix_blocks:
            self._write(block)

    def should_split_before(self, next_packet_size: int) -> bool:
        """
        Kiểm tra có nên tạo chunk mới trước packet tiếp theo không.

        Không chia một packet thành hai phần.
        """

        return (
            self.file is not None
            and self.current_packets > 0
            and self.current_size + next_packet_size
            > self.target_size
        )

    def write_non_packet_block(self, block: bytes):
        self._write(block)

    def write_packet_block(self, block: bytes):
        self._write(block)
        self.current_packets += 1

    def finish_chunk(self):
        """Hoàn tất chunk hiện tại và đổi tên file tạm."""

        if self.file is None:
            return

        self.file.flush()
        self.file.close()

        self.file = None

        assert self.temp_path is not None
        assert self.final_path is not None

        self.temp_path.replace(self.final_path)

        self.results.append(
            ChunkInfo(
                path=self.final_path,
                size_bytes=self.current_size,
                packet_count=self.current_packets
            )
        )

        self.temp_path = None
        self.final_path = None

    def abort_current_chunk(self):
        """
        Xóa file tạm chưa hoàn thành nếu xảy ra lỗi.

        Các chunk đã hoàn tất trước đó vẫn được giữ lại.
        """

        if self.file is not None:

            try:
                self.file.close()

            finally:
                self.file = None

        if (
            self.temp_path is not None
            and self.temp_path.exists()
        ):

            try:
                self.temp_path.unlink()

            except OSError:
                pass

        self.temp_path = None
        self.final_path = None


# ============================================================
# CLASSIC PCAP
# ============================================================

def split_classic_pcap(
    source: Path,
    writer: ChunkWriter
) -> int:

    """
    Cấu trúc classic PCAP:

    Global Header: 24 bytes

    Mỗi packet record:
        Packet Header: 16 bytes
        Packet Data : captured_len bytes

    Khi tạo chunk mới, cần lặp lại Global Header.
    """

    total_packets = 0

    with source.open("rb") as f:

        global_header = read_exact(
            f,
            24,
            "PCAP global header"
        )

        magic = global_header[:4]

        if magic not in PCAP_MAGICS:
            raise CaptureFormatError(
                "Magic bytes PCAP không hợp lệ."
            )

        endian, precision = PCAP_MAGICS[magic]

        major, minor, _, _, snaplen, network = (
            struct.unpack(
                endian + "HHIIII",
                global_header[4:24]
            )
        )

        if major != 2:
            raise CaptureFormatError(
                f"Không hỗ trợ PCAP version {major}.{minor}"
            )

        print(
            f"  Version: {major}.{minor}"
        )

        print(
            f"  Timestamp: {precision}"
        )

        print(
            f"  Snaplen: {snaplen}"
        )

        print(
            f"  Linktype: {network}"
        )

        # Chunk đầu tiên bắt đầu bằng Global Header.
        writer.start_chunk([global_header])

        while True:

            record_header = f.read(16)

            if record_header == b"":
                break

            if len(record_header) != 16:
                raise CaptureFormatError(
                    "PCAP packet record header bị thiếu."
                )

            (
                ts_sec,
                ts_fraction,
                captured_len,
                original_len
            ) = struct.unpack(
                endian + "IIII",
                record_header
            )

            packet_data = read_exact(
                f,
                captured_len,
                "PCAP packet payload"
            )

            # Giữ nguyên packet header và packet payload.
            complete_record = (
                record_header + packet_data
            )

            # Chỉ chia trước khi ghi một packet mới.
            if writer.should_split_before(
                len(complete_record)
            ):

                writer.start_chunk(
                    [global_header]
                )

            writer.write_packet_block(
                complete_record
            )

            total_packets += 1

    writer.finish_chunk()

    return total_packets


# ============================================================
# PCAPNG BLOCK READER
# ============================================================

def read_pcapng_block(
    stream: BinaryIO,
    current_endian: Optional[str]
):
    """
    Đọc một PCAPNG block hoàn chỉnh.

    PCAPNG block có cấu trúc:

        Block Type       : 4 bytes
        Block Total Len  : 4 bytes
        Block Body       : variable
        Block Total Len  : 4 bytes

    Riêng Section Header Block chứa Byte-Order Magic,
    dùng để xác định endian của section.
    """

    header = stream.read(8)

    if header == b"":
        return None, current_endian

    if len(header) != 8:
        raise CaptureFormatError(
            "PCAPNG block header cuối file bị thiếu."
        )

    block_type_raw = header[:4]

    # --------------------------------------------------------
    # SECTION HEADER BLOCK
    # --------------------------------------------------------

    if block_type_raw == PCAPNG_SHB_MAGIC:

        bom = read_exact(
            stream,
            4,
            "PCAPNG byte-order magic"
        )

        if bom == PCAPNG_BOM_LITTLE:
            endian = "<"

        elif bom == PCAPNG_BOM_BIG:
            endian = ">"

        else:
            raise CaptureFormatError(
                f"Byte-order magic không hợp lệ: {bom.hex(' ')}"
            )

        block_total_length = struct.unpack(
            endian + "I",
            header[4:8]
        )[0]

        if (
            block_total_length < 28
            or block_total_length % 4 != 0
        ):

            raise CaptureFormatError(
                "Section Header Block có độ dài không hợp lệ: "
                f"{block_total_length} bytes."
            )

        rest = read_exact(
            stream,
            block_total_length - 12,
            "phần còn lại của Section Header Block"
        )

        block = header + bom + rest

        current_endian = endian

    # --------------------------------------------------------
    # OTHER BLOCKS
    # --------------------------------------------------------

    else:

        if current_endian is None:
            raise CaptureFormatError(
                "PCAPNG phải bắt đầu bằng Section Header Block."
            )

        block_total_length = struct.unpack(
            current_endian + "I",
            header[4:8]
        )[0]

        if (
            block_total_length < 12
            or block_total_length % 4 != 0
        ):

            raise CaptureFormatError(
                "PCAPNG block có độ dài không hợp lệ: "
                f"{block_total_length} bytes."
            )

        rest = read_exact(
            stream,
            block_total_length - 8,
            "PCAPNG block body"
        )

        block = header + rest

    # --------------------------------------------------------
    # VERIFY TRAILING BLOCK LENGTH
    # --------------------------------------------------------

    trailing_length = struct.unpack(
        current_endian + "I",
        block[-4:]
    )[0]

    if trailing_length != len(block):

        raise CaptureFormatError(
            "Block Total Length không khớp: "
            f"đầu={len(block)}, cuối={trailing_length}."
        )

    return block, current_endian


# ============================================================
# PCAPNG HELPERS
# ============================================================

def patch_section_header_for_chunk(
    block: bytes,
    endian: str
) -> bytes:

    """
    Chỉnh Section Length thành -1 (unknown).

    Vì mỗi chunk là một phần riêng của section gốc,
    không thể giữ nguyên độ dài section của file ban đầu.
    """

    if len(block) < 28:
        raise CaptureFormatError(
            "Section Header Block quá ngắn."
        )

    patched = bytearray(block)

    # Offset 16-23: Section Length.
    patched[16:24] = struct.pack(
        endian + "q",
        -1
    )

    return bytes(patched)


def get_pcapng_block_type(
    block: bytes,
    endian: str
) -> int:

    return struct.unpack(
        endian + "I",
        block[:4]
    )[0]


def is_pcapng_packet_block(
    block_type: int
) -> bool:

    return block_type in {
        PCAPNG_PB,
        PCAPNG_SPB,
        PCAPNG_EPB
    }


def validate_pcapng_packet_interface(
    block: bytes,
    block_type: int,
    endian: str,
    interface_count: int
):
    """
    Kiểm tra packet block tham chiếu tới interface đã khai báo.

    EPB: Interface ID là 32-bit.
    PB : Interface ID là 16-bit.
    SPB: mặc định sử dụng interface 0.
    """

    if block_type == PCAPNG_EPB:

        if len(block) < 32:
            raise CaptureFormatError(
                "Enhanced Packet Block quá ngắn."
            )

        interface_id = struct.unpack(
            endian + "I",
            block[8:12]
        )[0]

    elif block_type == PCAPNG_PB:

        if len(block) < 32:
            raise CaptureFormatError(
                "Packet Block quá ngắn."
            )

        interface_id = struct.unpack(
            endian + "H",
            block[8:10]
        )[0]

    else:

        if len(block) < 16:
            raise CaptureFormatError(
                "Simple Packet Block quá ngắn."
            )

        interface_id = 0

    if interface_id >= interface_count:

        raise CaptureFormatError(
            f"Packet block tham chiếu interface ID "
            f"{interface_id}, nhưng mới có "
            f"{interface_count} interface."
        )


# ============================================================
# PCAPNG SPLITTER
# ============================================================

def split_pcapng(
    source: Path,
    writer: ChunkWriter
) -> int:

    """
    Chia PCAPNG tại ranh giới packet block.

    Các block quan trọng:

        SHB: Section Header Block
        IDB: Interface Description Block
        EPB: Enhanced Packet Block
        PB : Packet Block
        SPB: Simple Packet Block

    Khi mở chunk mới:
        1. Lặp lại SHB.
        2. Lặp lại các IDB cần thiết.
        3. Lặp lại một số metadata toàn section.
        4. Ghi packet tiếp theo.

    Điều này giúp chunk mới vẫn có thể được đọc độc lập.
    """

    total_packets = 0

    endian = None

    section_prefix = []
    later_replay_blocks = []

    interface_count = 0

    first_packet_seen = False
    section_seen = False

    with source.open("rb") as f:

        while True:

            block, endian = read_pcapng_block(
                f,
                endian
            )

            if block is None:
                break

            assert endian is not None

            # ------------------------------------------------
            # NEW SECTION
            # ------------------------------------------------

            if block[:4] == PCAPNG_SHB_MAGIC:

                # Kết thúc section trước đó.
                writer.finish_chunk()

                # Tạo SHB phù hợp với chunk mới.
                shb_for_output = (
                    patch_section_header_for_chunk(
                        block,
                        endian
                    )
                )

                section_prefix = [
                    shb_for_output
                ]

                later_replay_blocks = []

                interface_count = 0
                first_packet_seen = False
                section_seen = True

                writer.start_chunk(
                    section_prefix
                )

                continue

            if not section_seen:
                raise CaptureFormatError(
                    "File PCAPNG không bắt đầu bằng SHB."
                )

            block_type = get_pcapng_block_type(
                block,
                endian
            )

            # ------------------------------------------------
            # INTERFACE DESCRIPTION BLOCK
            # ------------------------------------------------

            if block_type == PCAPNG_IDB:

                interface_count += 1

                if first_packet_seen:

                    later_replay_blocks.append(
                        block
                    )

                else:

                    section_prefix.append(
                        block
                    )

                writer.write_non_packet_block(
                    block
                )

                continue

            # ------------------------------------------------
            # PACKET BLOCK
            # ------------------------------------------------

            if is_pcapng_packet_block(block_type):

                validate_pcapng_packet_interface(
                    block=block,
                    block_type=block_type,
                    endian=endian,
                    interface_count=interface_count
                )

                if writer.should_split_before(
                    len(block)
                ):

                    writer.start_chunk(
                        section_prefix
                        + later_replay_blocks
                    )

                writer.write_packet_block(
                    block
                )

                total_packets += 1
                first_packet_seen = True

                continue

            # ------------------------------------------------
            # OTHER NON-PACKET BLOCKS
            # ------------------------------------------------

            if not first_packet_seen:

                section_prefix.append(
                    block
                )

            elif block_type in {
                PCAPNG_NRB,
                PCAPNG_DSB
            }:

                # Name Resolution Block và Decryption Secrets
                # Block là metadata có ích ở các chunk tiếp theo.
                later_replay_blocks.append(
                    block
                )

            # Các block khác vẫn được giữ nguyên trong chunk
            # tại vị trí ban đầu của chúng.
            writer.write_non_packet_block(
                block
            )

    writer.finish_chunk()

    if not section_seen:
        raise CaptureFormatError(
            "Không tìm thấy Section Header Block."
        )

    return total_packets


# ============================================================
# SPLIT ONE FILE
# ============================================================

def split_capture_file(
    source: Path,
    output_dir: Path,
    target_size: int,
    overwrite: bool = False
):

    capture_format = detect_capture_format(
        source
    )

    # Chọn extension theo định dạng thực tế.
    # Ví dụ Friday.pcap nhưng nội dung PCAPNG:
    # output sẽ có đuôi .pcapng.
    extension = (
        ".pcapng"
        if capture_format == "pcapng"
        else ".pcap"
    )

    writer = ChunkWriter(
        output_dir=output_dir,
        stem=source.stem,
        extension=extension,
        target_size=target_size,
        overwrite=overwrite
    )

    print()
    print(f"[FILE] {source}")
    print(f"  Format: {capture_format.upper()}")

    try:

        if capture_format == "pcapng":

            total_packets = split_pcapng(
                source,
                writer
            )

        else:

            total_packets = split_classic_pcap(
                source,
                writer
            )

    except Exception:

        writer.abort_current_chunk()
        raise

    print(
        f"  Tổng packet: {total_packets:,}"
    )

    print(
        f"  Số chunk: {len(writer.results)}"
    )

    for info in writer.results:

        size_mib = (
            info.size_bytes / (1024 * 1024)
        )

        print(
            f"    {info.path.name}: "
            f"{size_mib:,.2f} MiB, "
            f"{info.packet_count:,} packets"
        )

    return writer.results


# ============================================================
# DIRECTORY INPUT
# ============================================================

def collect_input_files(
    input_path: Path,
    recursive: bool,
    output_dir: Path
):

    """
    Lấy danh sách file capture trong thư mục.

    Mặc định chỉ tìm trong thư mục được chỉ định.
    --recursive cho phép tìm cả thư mục con.

    Không xử lý lại các file nằm trong thư mục output.
    """

    iterator = (
        input_path.rglob("*")
        if recursive
        else input_path.iterdir()
    )

    files = []

    output_resolved = output_dir.resolve()

    for path in iterator:

        if not path.is_file():
            continue

        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue

        try:

            if path.resolve().is_relative_to(
                output_resolved
            ):
                continue

        except OSError:
            pass

        files.append(path)

    return sorted(files)


# ============================================================
# ARGUMENT PARSER
# ============================================================

def build_argument_parser():

    parser = argparse.ArgumentParser(
        description=(
            "Chia file PCAP/PCAPNG thành các phần nhỏ."
        )
    )

    parser.add_argument(
        "input",
        type=Path,
        help=(
            "File PCAP/PCAPNG hoặc thư mục chứa capture."
        )
    )

    parser.add_argument(
        "--size",
        type=float,
        default=250.0,
        help=(
            "Dung lượng mục tiêu mỗi chunk, MiB. "
            "Mặc định: 250."
        )
    )

    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=(
            "Thư mục lưu chunk. "
            "Mặc định: thư mục input/split."
        )
    )

    parser.add_argument(
        "--recursive",
        action="store_true",
        help=(
            "Tìm file capture trong cả thư mục con."
        )
    )

    parser.add_argument(
        "--overwrite",
        action="store_true",
        help=(
            "Ghi đè file đầu ra đã tồn tại."
        )
    )

    return parser


# ============================================================
# MAIN
# ============================================================

def main():

    parser = build_argument_parser()

    args = parser.parse_args()

    if args.size <= 0:
        parser.error(
            "--size phải lớn hơn 0."
        )

    input_path = args.input

    if not input_path.exists():
        parser.error(
            f"Không tìm thấy: {input_path}"
        )

    target_size = int(
        args.size * 1024 * 1024
    )

    # --------------------------------------------------------
    # OUTPUT DIRECTORY
    # --------------------------------------------------------

    if args.output is not None:

        output_dir = args.output

    elif input_path.is_dir():

        output_dir = input_path / "split"

    else:

        output_dir = input_path.parent / "split"

    # --------------------------------------------------------
    # INPUT FILES
    # --------------------------------------------------------

    if input_path.is_file():

        input_files = [
            input_path
        ]

    elif input_path.is_dir():

        input_files = collect_input_files(
            input_path,
            args.recursive,
            output_dir
        )

    else:

        parser.error(
            "Input phải là file hoặc thư mục."
        )

    if not input_files:

        print(
            "Không tìm thấy file .pcap, .pcapng hoặc .cap."
        )

        return 0

    # --------------------------------------------------------
    # INFORMATION
    # --------------------------------------------------------

    print("=" * 72)
    print("PCAP / PCAPNG SPLITTER")
    print("=" * 72)

    print(
        f"Input files : {len(input_files)}"
    )

    print(
        f"Output dir  : {output_dir}"
    )

    print(
        f"Target size : {args.size:g} MiB "
        f"({target_size:,} bytes)"
    )

    print("=" * 72)

    # --------------------------------------------------------
    # PROCESS FILES
    # --------------------------------------------------------

    failed = 0

    for source in input_files:

        try:

            split_capture_file(
                source=source,
                output_dir=output_dir,
                target_size=target_size,
                overwrite=args.overwrite
            )

        except Exception as exc:

            failed += 1

            print(
                f"\n[ERROR] Không xử lý được {source}: {exc}",
                file=sys.stderr
            )

    # --------------------------------------------------------
    # SUMMARY
    # --------------------------------------------------------

    print()
    print("=" * 72)

    if failed == 0:

        print(
            "Hoàn tất: tất cả file đã được xử lý."
        )

        return 0

    print(
        f"Có {failed}/{len(input_files)} file xử lý thất bại."
    )

    print(
        "Các chunk đã hoàn tất trước lỗi vẫn được giữ lại."
    )

    return 1


if __name__ == "__main__":

    raise SystemExit(
        main()
    )
