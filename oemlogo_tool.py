#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
oemlogo.mbn 解包 / 打包工具（华为开机 logo，BMP + RGB565）

文件结构（本工具针对的格式）:

    偏移        长度    说明
    0x000       0x150   容器头（336 字节，含版本号、尺寸等）
    0x150       0x01A   图片条目头（26 字节）
    0x16A       0x036   BMP 头（BITMAPFILEHEADER + BITMAPINFOHEADER，54 字节）
    0x1A0       ...     RGB565 像素数据（按行从上到下，即 biHeight 为负）

    - 0x050 处的 u32 = 图片段大小 = 文件大小 - 0x150
    - 0x154 处的 u32 = 单条图片大小 = 26 + BMP 大小
    - 0x140 处的 u32 = 图片数量（本格式为 1）
    - 0x144 / 0x15C 处的 12 字节 = "ver 2.01"

用法:
    python oemlogo_tool.py info   oemlogo.mbn
    python oemlogo_tool.py unpack oemlogo.mbn [-o 输出目录] [--format png|bmp]
    python oemlogo_tool.py pack   oemlogo.mbn 新图片.png [-o 新oemlogo.mbn]
                                  [--pixel-format rgb565|bgr565|rgb555|bgr555]
                                  [--allow-resize]

依赖:
    - 纯 BMP 读写不依赖第三方库
    - 读取 PNG/JPG 等格式需要 Pillow（可选：pip install pillow）
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import zlib
from typing import List, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

MAGIC = b"BM"

CONTAINER_HEADER_SIZE = 0x150          # 容器头长度
ENTRY_HEADER_SIZE = 0x1A               # 图片条目头长度
BMP_HEADER_SIZE = 0x36                 # BMP 头长度
PIXEL_OFFSET = 0x1A0                   # 像素数据起始偏移

SECTION_SIZE_FIELD = 0x50              # 容器头中的图片段大小字段
COUNT_FIELD = 0x140                    # 容器头中的图片数量字段
VERSION_1_FIELD = 0x144                # 版本字符串 1
VERSION_2_FIELD = 0x15C                # 版本字符串 2

PIXEL_FORMATS = ("rgb565", "bgr565", "rgb555", "bgr555")


class FormatError(Exception):
    """文件格式不符合预期。"""


# ---------------------------------------------------------------------------
# 基础读写
# ---------------------------------------------------------------------------

def u16(data: bytes, off: int) -> int:
    return struct.unpack_from("<H", data, off)[0]


def u32(data: bytes, off: int) -> int:
    return struct.unpack_from("<I", data, off)[0]


def put_u32(buf: bytearray, off: int, value: int) -> None:
    struct.pack_into("<I", buf, off, value & 0xFFFFFFFF)


def s32(data: bytes, off: int) -> int:
    return struct.unpack_from("<i", data, off)[0]


# ---------------------------------------------------------------------------
# 容器解析
# ---------------------------------------------------------------------------

class ContainerInfo:
    def __init__(self, data: bytes):
        self.data = data
        self.file_size = len(data)
        self.bmp_offset = self._find_bmp()
        self.entry_offset = self.bmp_offset - ENTRY_HEADER_SIZE
        if self.entry_offset < 0:
            raise FormatError("BMP 偏移异常，无法定位图片条目头")

        self.entry_header_size = u32(data, self.entry_offset)
        self.entry_total_size = u32(data, self.entry_offset + 4)
        self.count = u32(data, COUNT_FIELD) if len(data) >= COUNT_FIELD + 4 else 1
        self.version = self._read_version()

        bmp = data[self.bmp_offset:]
        if len(bmp) < BMP_HEADER_SIZE:
            raise FormatError("BMP 头不完整")

        self.bf_size = u32(bmp, 2)
        self.bf_off_bits = u32(bmp, 10)
        self.bi_size = u32(bmp, 14)
        self.width = s32(bmp, 18)
        self.height = s32(bmp, 22)
        self.planes = u16(bmp, 26)
        self.bpp = u16(bmp, 28)
        self.compression = u32(bmp, 30)
        self.image_size = u32(bmp, 34)

        if self.width <= 0:
            raise FormatError("BMP 宽度无效: %d" % self.width)
        if self.height == 0:
            raise FormatError("BMP 高度无效")
        if self.bpp != 16:
            raise FormatError("只支持 16bpp 的 oemlogo 图片，当前为 %dbpp" % self.bpp)
        if self.compression != 0:
            raise FormatError("只支持 BI_RGB（compression=0），当前为 %d" % self.compression)

        self.pixel_width = self.width
        self.pixel_height = abs(self.height)
        self.row_stride = ((self.pixel_width * 2 + 3) // 4) * 4
        self.pixel_size = self.row_stride * self.pixel_height
        self.pixel_offset = self.bmp_offset + BMP_HEADER_SIZE

        if self.pixel_offset + self.pixel_size > len(data):
            raise FormatError(
                "像素数据不足: 需要 %d 字节，实际只有 %d 字节"
                % (self.pixel_size, len(data) - self.pixel_offset)
            )

        # 条目大小校验（容忍少量差异，仅提示）
        expected_entry = ENTRY_HEADER_SIZE + BMP_HEADER_SIZE + self.pixel_size
        if self.entry_total_size != expected_entry:
            print(
                "警告: 条目大小字段为 %d，按像素计算应为 %d"
                % (self.entry_total_size, expected_entry),
                file=sys.stderr,
            )

    def _find_bmp(self) -> int:
        start = CONTAINER_HEADER_SIZE
        pos = self.data.find(MAGIC, start)
        while pos != -1:
            if self._valid_bmp(pos):
                return pos
            pos = self.data.find(MAGIC, pos + 1)
        raise FormatError("未找到有效的 BMP 数据")

    def _valid_bmp(self, off: int) -> bool:
        if off + BMP_HEADER_SIZE > len(self.data):
            return False
        bmp = self.data[off:]
        try:
            bf_size = u32(bmp, 2)
            off_bits = u32(bmp, 10)
            width = s32(bmp, 18)
            height = s32(bmp, 22)
            bpp = u16(bmp, 28)
        except struct.error:
            return False
        if off_bits != BMP_HEADER_SIZE or bpp != 16:
            return False
        if width <= 0 or height == 0:
            return False
        row = ((width * 2 + 3) // 4) * 4
        pixel_size = row * abs(height)
        # bfSize 应等于 BMP 部分长度（允许 bfSize 为 0 的情况）
        if bf_size not in (0, len(bmp)):
            return False
        if off + BMP_HEADER_SIZE + pixel_size > len(self.data):
            return False
        return True

    def _read_version(self) -> str:
        raw = self.data[VERSION_1_FIELD:VERSION_1_FIELD + 12]
        return raw.split(b"\x00", 1)[0].decode("ascii", "replace")

    def describe(self) -> str:
        lines = [
            "文件大小      : %d (0x%X)" % (self.file_size, self.file_size),
            "容器头        : 0x000 - 0x%03X (%d 字节)" % (CONTAINER_HEADER_SIZE, CONTAINER_HEADER_SIZE),
            "图片条目头    : 0x%03X 起，头长度 %d" % (self.entry_offset, self.entry_header_size),
            "BMP 头偏移    : 0x%03X" % self.bmp_offset,
            "像素数据偏移  : 0x%03X" % self.pixel_offset,
            "图片数量      : %d" % self.count,
            "版本          : %s" % self.version,
            "分辨率        : %d x %d" % (self.pixel_width, self.pixel_height),
            "行跨度        : %d 字节" % self.row_stride,
            "位深          : %d bpp" % self.bpp,
            "压缩方式      : %d (BI_RGB)" % self.compression,
            "像素数据大小  : %d (0x%X)" % (self.pixel_size, self.pixel_size),
            "条目总大小    : %d" % self.entry_total_size,
            "行方向        : %s" % ("从上到下" if self.height < 0 else "从下到上"),
        ]
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# RGB565 / RGB555 编解码
# ---------------------------------------------------------------------------

def _expand5(v: int) -> int:
    return (v << 3) | (v >> 2)


def _expand6(v: int) -> int:
    return (v << 2) | (v >> 4)


def _quant5(v: int) -> int:
    return (v * 31 + 127) // 255


def _quant6(v: int) -> int:
    return (v * 63 + 127) // 255


def decode_16bpp_to_rows(raw: bytes, width: int, height: int, stride: int,
                         fmt: str) -> List[bytes]:
    """把 16bpp 像素数据解码为 RGB 行列表（从上到下，每行 width*3 字节）。"""
    rows_top_down: List[bytes] = []
    for y in range(height):
        row = raw[y * stride:y * stride + width * 2]
        out = bytearray(width * 3)
        if fmt in ("rgb565", "bgr565"):
            for x in range(width):
                v = row[x * 2] | (row[x * 2 + 1] << 8)
                r5 = (v >> 11) & 0x1F
                g6 = (v >> 5) & 0x3F
                b5 = v & 0x1F
                r = _expand5(r5)
                g = _expand6(g6)
                b = _expand5(b5)
                if fmt == "bgr565":
                    r, b = b, r
                out[x * 3] = r
                out[x * 3 + 1] = g
                out[x * 3 + 2] = b
        else:  # rgb555 / bgr555
            for x in range(width):
                v = row[x * 2] | (row[x * 2 + 1] << 8)
                r5 = (v >> 10) & 0x1F
                g5 = (v >> 5) & 0x1F
                b5 = v & 0x1F
                r = _expand5(r5)
                g = _expand5(g5)
                b = _expand5(b5)
                if fmt == "bgr555":
                    r, b = b, r
                out[x * 3] = r
                out[x * 3 + 1] = g
                out[x * 3 + 2] = b
        rows_top_down.append(bytes(out))
    return rows_top_down


def encode_rows_to_16bpp(rows: List[bytes], width: int, height: int,
                         fmt: str) -> bytes:
    """把 RGB 行列表（从上到下）编码为 16bpp 像素数据（含行填充）。"""
    stride = ((width * 2 + 3) // 4) * 4
    pad = stride - width * 2
    out = bytearray(stride * height)
    for y in range(height):
        row = rows[y]
        base = y * stride
        if fmt in ("rgb565", "bgr565"):
            for x in range(width):
                r = row[x * 3]
                g = row[x * 3 + 1]
                b = row[x * 3 + 2]
                if fmt == "bgr565":
                    r, b = b, r
                v = ((_quant5(r) << 11) | (_quant6(g) << 5) | _quant5(b))
                out[base + x * 2] = v & 0xFF
                out[base + x * 2 + 1] = (v >> 8) & 0xFF
        else:  # rgb555 / bgr555
            for x in range(width):
                r = row[x * 3]
                g = row[x * 3 + 1]
                b = row[x * 3 + 2]
                if fmt == "bgr555":
                    r, b = b, r
                v = ((_quant5(r) << 10) | (_quant5(g) << 5) | _quant5(b))
                out[base + x * 2] = v & 0xFF
                out[base + x * 2 + 1] = (v >> 8) & 0xFF
        # 行填充保持 0
    return bytes(out)


# ---------------------------------------------------------------------------
# PNG / BMP 输出
# ---------------------------------------------------------------------------

def write_png(path: str, width: int, height: int, rows: List[bytes]) -> None:
    raw = bytearray()
    for row in rows:
        raw.append(0)  # filter type 0
        raw.extend(row)

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )
    with open(path, "wb") as f:
        f.write(png)


def write_bmp24(path: str, width: int, height: int, rows: List[bytes]) -> None:
    row_stride = ((width * 3 + 3) // 4) * 4
    image_size = row_stride * height
    file_size = BMP_HEADER_SIZE + image_size
    header = struct.pack(
        "<2sIHHI",
        b"BM",
        file_size,
        0,
        0,
        BMP_HEADER_SIZE,
    ) + struct.pack(
        "<IiiHHIIiiII",
        40,           # biSize
        width,        # biWidth
        height,       # biHeight（正数 = 从下到上）
        1,            # biPlanes
        24,           # biBitCount
        0,            # biCompression
        image_size,   # biSizeImage
        2834,         # biXPelsPerMeter
        2834,         # biYPelsPerMeter
        0,            # biClrUsed
        0,            # biClrImportant
    )
    assert len(header) == BMP_HEADER_SIZE
    with open(path, "wb") as f:
        f.write(header)
        for y in range(height - 1, -1, -1):  # BMP 24bpp 默认从下到上
            row = rows[y]
            out = bytearray(row_stride)
            for x in range(width):
                r = row[x * 3]
                g = row[x * 3 + 1]
                b = row[x * 3 + 2]
                out[x * 3] = b
                out[x * 3 + 1] = g
                out[x * 3 + 2] = r
            f.write(out)


# ---------------------------------------------------------------------------
# 图片读取（用于打包）
# ---------------------------------------------------------------------------

def _load_with_pillow(path: str) -> Tuple[int, int, List[bytes]]:
    try:
        from PIL import Image
    except ImportError:
        raise FormatError(
            "读取该格式需要 Pillow，请先执行: pip install pillow"
        )
    im = Image.open(path)
    im.load()
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        im = Image.alpha_composite(bg, im).convert("RGB")
    else:
        im = im.convert("RGB")
    width, height = im.size
    data = im.tobytes()
    rows = [data[y * width * 3:(y + 1) * width * 3] for y in range(height)]
    return width, height, rows


def read_bmp(path: str, fmt: str) -> Tuple[int, int, List[bytes]]:
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < BMP_HEADER_SIZE or data[:2] != b"BM":
        raise FormatError("不是有效的 BMP 文件")
    off_bits = u32(data, 10)
    bi_size = u32(data, 14)
    width = s32(data, 18)
    height_signed = s32(data, 22)
    bpp = u16(data, 28)
    compression = u32(data, 30)
    if bi_size < 40:
        raise FormatError("不支持的 BMP DIB 头: %d" % bi_size)
    if width <= 0 or height_signed == 0:
        raise FormatError("BMP 尺寸无效")
    height = abs(height_signed)
    top_down = height_signed < 0

    if bpp == 16 and compression == 0:
        stride = ((width * 2 + 3) // 4) * 4
        raw = data[off_bits:off_bits + stride * height]
        rows = decode_16bpp_to_rows(raw, width, height, stride, fmt)
        if not top_down:
            rows.reverse()
        return width, height, rows

    if bpp == 24 and compression == 0:
        stride = ((width * 3 + 3) // 4) * 4
        rows = []
        for y in range(height):
            off = off_bits + y * stride
            row = data[off:off + width * 3]
            out = bytearray(width * 3)
            for x in range(width):
                b, g, r = row[x * 3], row[x * 3 + 1], row[x * 3 + 2]
                out[x * 3] = r
                out[x * 3 + 1] = g
                out[x * 3 + 2] = b
            rows.append(bytes(out))
        if not top_down:
            rows.reverse()
        return width, height, rows

    if bpp == 32 and compression == 0:
        stride = width * 4
        rows = []
        for y in range(height):
            off = off_bits + y * stride
            row = data[off:off + width * 4]
            out = bytearray(width * 3)
            for x in range(width):
                b, g, r = row[x * 4], row[x * 4 + 1], row[x * 4 + 2]
                out[x * 3] = r
                out[x * 3 + 1] = g
                out[x * 3 + 2] = b
            rows.append(bytes(out))
        if not top_down:
            rows.reverse()
        return width, height, rows

    # 其它 BMP（8bpp 调色板等）交给 Pillow
    return _load_with_pillow(path)


def load_image(path: str, fmt: str) -> Tuple[int, int, List[bytes]]:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".bmp":
        try:
            return read_bmp(path, fmt)
        except FormatError:
            raise
        except Exception:
            return _load_with_pillow(path)
    return _load_with_pillow(path)


# ---------------------------------------------------------------------------
# 命令实现
# ---------------------------------------------------------------------------

def cmd_info(args: argparse.Namespace) -> int:
    with open(args.file, "rb") as f:
        data = f.read()
    info = ContainerInfo(data)
    print(info.describe())
    return 0


def cmd_unpack(args: argparse.Namespace) -> int:
    with open(args.file, "rb") as f:
        data = f.read()
    info = ContainerInfo(data)

    outdir = args.out or (os.path.splitext(args.file)[0] + "_unpacked")
    os.makedirs(outdir, exist_ok=True)

    raw_pixels = data[info.pixel_offset:info.pixel_offset + info.pixel_size]
    rows = decode_16bpp_to_rows(
        raw_pixels, info.pixel_width, info.pixel_height, info.row_stride,
        args.pixel_format,
    )
    if info.height > 0:  # 原文件为从下到上存储
        rows.reverse()

    if args.format == "png":
        out_image = os.path.join(outdir, "oemlogo.png")
        write_png(out_image, info.pixel_width, info.pixel_height, rows)
    else:
        out_image = os.path.join(outdir, "oemlogo.bmp")
        write_bmp24(out_image, info.pixel_width, info.pixel_height, rows)

    meta = {
        "source": os.path.abspath(args.file),
        "file_size": info.file_size,
        "bmp_offset": info.bmp_offset,
        "pixel_offset": info.pixel_offset,
        "width": info.pixel_width,
        "height": info.pixel_height,
        "bpp": info.bpp,
        "pixel_format": args.pixel_format,
        "version": info.version,
        "entry_total_size": info.entry_total_size,
    }
    with open(os.path.join(outdir, "info.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    print("解包完成:")
    print("  图片: %s (%dx%d)" % (out_image, info.pixel_width, info.pixel_height))
    print("  信息: %s" % os.path.join(outdir, "info.json"))
    return 0


def cmd_pack(args: argparse.Namespace) -> int:
    with open(args.template, "rb") as f:
        template = bytearray(f.read())
    info = ContainerInfo(bytes(template))

    width, height, rows = load_image(args.image, args.pixel_format)

    if (width, height) != (info.pixel_width, info.pixel_height):
        if not args.allow_resize:
            raise FormatError(
                "新图片尺寸 %dx%d 与原图 %dx%d 不一致；如确认要替换，请加 --allow-resize"
                % (width, height, info.pixel_width, info.pixel_height)
            )
        print(
            "提示: 尺寸由 %dx%d 改为 %dx%d（设备可能只接受原始分辨率）"
            % (info.pixel_width, info.pixel_height, width, height),
            file=sys.stderr,
        )

    store_rows = list(reversed(rows)) if info.height > 0 else rows
    pixel_data = encode_rows_to_16bpp(store_rows, width, height, args.pixel_format)
    stride = ((width * 2 + 3) // 4) * 4
    pixel_size = stride * height

    # 基于原 BMP 头做最小修改，保留其余字段（xppm/yppm 等）
    bmp_header = bytearray(template[info.bmp_offset:info.bmp_offset + BMP_HEADER_SIZE])
    bmp_size = BMP_HEADER_SIZE + pixel_size
    put_u32(bmp_header, 2, bmp_size)                 # bfSize
    struct.pack_into("<i", bmp_header, 18, width)    # biWidth
    struct.pack_into("<i", bmp_header, 22, -height if info.height < 0 else height)
    put_u32(bmp_header, 34, pixel_size)              # biSizeImage

    # 容器头 + 条目头保持不变，仅替换 BMP 头与像素数据
    new_data = bytearray(template[:info.bmp_offset])
    new_data.extend(bmp_header)
    new_data.extend(pixel_data)

    # 更新容器内的两个尺寸字段
    section_size = len(new_data) - CONTAINER_HEADER_SIZE
    entry_size = ENTRY_HEADER_SIZE + len(bmp_header) + len(pixel_data)
    put_u32(new_data, SECTION_SIZE_FIELD, section_size)
    put_u32(new_data, info.entry_offset + 4, entry_size)

    out = args.out or "oemlogo_new.mbn"
    with open(out, "wb") as f:
        f.write(new_data)

    print("打包完成:")
    print("  输入图片: %s (%dx%d)" % (args.image, width, height))
    print("  输出文件: %s" % out)
    print("  文件大小: %d (0x%X)" % (len(new_data), len(new_data)))
    print("  像素格式: %s" % args.pixel_format)
    return 0


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="华为 oemlogo.mbn 解包 / 打包工具（BMP + RGB565）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python oemlogo_tool.py info oemlogo.mbn\n"
            "  python oemlogo_tool.py unpack oemlogo.mbn -o out\n"
            "  python oemlogo_tool.py pack oemlogo.mbn out/oemlogo.png -o new.mbn\n"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_info = sub.add_parser("info", help="查看文件信息")
    p_info.add_argument("file", help="oemlogo.mbn 文件")
    p_info.set_defaults(func=cmd_info)

    p_unpack = sub.add_parser("unpack", help="解包出图片")
    p_unpack.add_argument("file", help="oemlogo.mbn 文件")
    p_unpack.add_argument("-o", "--out", help="输出目录（默认 <文件名>_unpacked）")
    p_unpack.add_argument(
        "--format", choices=("png", "bmp"), default="png",
        help="输出图片格式（默认 png）",
    )
    p_unpack.add_argument(
        "--pixel-format", choices=PIXEL_FORMATS, default="rgb565",
        help="像素格式（默认 rgb565）",
    )
    p_unpack.set_defaults(func=cmd_unpack)

    p_pack = sub.add_parser("pack", help="把新图片打包成 oemlogo.mbn")
    p_pack.add_argument("template", help="原 oemlogo.mbn（作为容器模板）")
    p_pack.add_argument("image", help="新图片（PNG/JPG/BMP）")
    p_pack.add_argument("-o", "--out", default="oemlogo_new.mbn", help="输出文件名")
    p_pack.add_argument(
        "--pixel-format", choices=PIXEL_FORMATS, default="rgb565",
        help="像素格式（默认 rgb565）",
    )
    p_pack.add_argument(
        "--allow-resize", action="store_true",
        help="允许新图片尺寸与原图不同（默认必须一致）",
    )
    p_pack.set_defaults(func=cmd_pack)

    return parser


def main(argv: List[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except FormatError as e:
        print("错误: %s" % e, file=sys.stderr)
        return 2
    except FileNotFoundError as e:
        print("错误: 文件不存在: %s" % e.filename, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
