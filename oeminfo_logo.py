#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
oeminfo_logo.py —— 直接从华为 oeminfo 分区镜像里列出 / 导出 / 替换开机第一屏 logo

适用：Honor 9 Lite (LLD-AL20 / 荣耀9青春版) 这类 EMUI8 机型。
它们没有独立的 logo 分区，开机第一屏以 oemlogo 容器（BMP 16bpp RGB565）
的形式存放在 oeminfo 分区中，每个 logo 占一个 8 MiB 槽位。

容器结构（偏移相对“容器起点”，容器起点 = "ver 2.01" 的偏移 - 0x15C）：
    0x000  0x150   容器头
    0x150  0x01A   图片条目头（+0 固定 0x1A；+4 = 条目总大小）
    0x16A  0x036   BMP 头（注意：bfSize / biSizeImage 字段不可信，本工具不使用）
    0x1A0  ...     RGB565 像素数据（行从上到下，即 biHeight 为负）

槽位前 0xB0 字节是 OEM_INFO 块头：
    0x00  "OEM_INFO"
    0x0C  u32  条目 ID（本机为 351~356，可用于指定替换哪一个）
    0x14  u32  数据总长度（= 图片条目总大小）

用法：
    python3 oeminfo_logo.py list    oeminfo
    python3 oeminfo_logo.py unpack  oeminfo [-o 输出目录] [--pixel-format rgb565|bgr565]
    python3 oeminfo_logo.py replace oeminfo <编号或ID> 新图.png|bmp -o oeminfo_new.img
                                    [--pixel-format rgb565|bgr565]
    python3 oeminfo_logo.py pack oeminfo ./oeminfo_logos -o oeminfo_new.img

依赖：
    - 列目录 / 解包 / 用 BMP 替换：纯标准库
    - 用 PNG/JPG 替换：需要 Pillow（pip install pillow）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import sys
import zlib
from typing import List, Optional, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

CONTAINER_HEADER_SIZE = 0x150
ENTRY_HEADER_SIZE = 0x1A
BMP_HEADER_SIZE = 0x36
PIXEL_OFFSET = 0x1A0                 # 像素相对容器起点
VERSION_OFFSET = 0x15C               # "ver 2.01"
VERSION_MAGIC = b"ver 2.01"
BLOCK_HEADER_SIZE = 0xB0             # OEM_INFO 块头长度（容器起点 - 块起点）
BLOCK_MAGIC = b"OEM_INFO"
SLOT_SIZE = 0x800000                 # 每个 logo 槽位 8 MiB（仅用于展示）

PIXEL_FORMATS = ("rgb565", "bgr565")


class FormatError(Exception):
    pass


# ---------------------------------------------------------------------------
# 基础读写
# ---------------------------------------------------------------------------

def u16(data: bytes, off: int) -> int:
    return struct.unpack_from("<H", data, off)[0]


def u32(data: bytes, off: int) -> int:
    return struct.unpack_from("<I", data, off)[0]


def s32(data: bytes, off: int) -> int:
    return struct.unpack_from("<i", data, off)[0]


def put_u32(buf: bytearray, off: int, value: int) -> None:
    struct.pack_into("<I", buf, off, value & 0xFFFFFFFF)


# ---------------------------------------------------------------------------
# logo 容器发现
# ---------------------------------------------------------------------------

class LogoBlock:
    __slots__ = (
        "index", "container_offset", "block_offset", "info_id",
        "bmp_offset", "pixel_offset", "width", "height", "bpp",
        "pixel_size", "stride", "entry_total_size", "version",
    )

    def __repr__(self) -> str:
        return (
            "LogoBlock(index=%d, id=%s, off=0x%X, %dx%d, %dbpp)"
            % (self.index, self.info_id, self.container_offset,
               self.width, self.height, self.bpp)
        )


def _find_block_header(data: bytes, container_offset: int) -> Tuple[Optional[int], Optional[int]]:
    """返回 (块起点, 条目 ID)；找不到返回 (None, None)。"""
    block_offset = container_offset - BLOCK_HEADER_SIZE
    if block_offset >= 0 and data[block_offset:block_offset + 8] == BLOCK_MAGIC:
        return block_offset, u32(data, block_offset + 0x0C)
    # 兜底：向上找最近的 OEM_INFO 块头（4KB 对齐）
    aligned = (container_offset // 0x1000) * 0x1000
    while aligned >= 0:
        if data[aligned:aligned + 8] == BLOCK_MAGIC:
            return aligned, u32(data, aligned + 0x0C)
        aligned -= 0x1000
    return None, None


def iter_logos(data: bytes) -> List[LogoBlock]:
    blocks: List[LogoBlock] = []
    pos = 0
    while True:
        p = data.find(VERSION_MAGIC, pos)
        if p < 0:
            break
        pos = p + 1
        cs = p - VERSION_OFFSET
        if cs < 0 or cs + PIXEL_OFFSET > len(data) - 4:
            continue
        # 条目头第一个 u32 必须是 0x1A
        if u32(data, cs + CONTAINER_HEADER_SIZE) != ENTRY_HEADER_SIZE:
            continue
        bmp = cs + CONTAINER_HEADER_SIZE + ENTRY_HEADER_SIZE
        if data[bmp:bmp + 2] != b"BM":
            continue

        width = s32(data, bmp + 18)
        height_signed = s32(data, bmp + 22)
        bpp = u16(data, bmp + 28)
        compression = u32(data, bmp + 30)
        if width <= 0 or height_signed == 0:
            continue
        if bpp not in (16, 24, 32) or compression != 0:
            continue

        height = abs(height_signed)
        bytes_pp = bpp // 8
        stride = ((width * bytes_pp + 3) // 4) * 4
        computed = stride * height

        entry_total = u32(data, cs + CONTAINER_HEADER_SIZE + 4)
        pixel_size = entry_total - ENTRY_HEADER_SIZE - BMP_HEADER_SIZE
        if pixel_size <= 0 or cs + PIXEL_OFFSET + BMP_HEADER_SIZE + pixel_size > len(data):
            pixel_size = computed
        # 条目大小必须能容纳像素，否则按计算值
        if pixel_size < computed:
            pixel_size = computed

        blk = LogoBlock()
        blk.index = len(blocks)
        blk.container_offset = cs
        blk.block_offset, blk.info_id = _find_block_header(data, cs)
        blk.bmp_offset = bmp
        blk.pixel_offset = bmp + BMP_HEADER_SIZE
        blk.width = width
        blk.height = height
        blk.bpp = bpp
        blk.stride = stride
        blk.pixel_size = pixel_size
        blk.entry_total_size = entry_total
        blk.version = data[cs + VERSION_OFFSET:cs + VERSION_OFFSET + 12].split(b"\x00", 1)[0].decode("ascii", "replace")
        blocks.append(blk)

        # 跳过已识别的像素区，避免把像素里的 "ver 2.01" 当成新容器
        pos = blk.pixel_offset + blk.pixel_size

    return blocks


# ---------------------------------------------------------------------------
# RGB565 编解码
# ---------------------------------------------------------------------------

def _expand5(v: int) -> int:
    return (v << 3) | (v >> 2)


def _expand6(v: int) -> int:
    return (v << 2) | (v >> 4)


def _quant5(v: int) -> int:
    return (v * 31 + 127) // 255


def _quant6(v: int) -> int:
    return (v * 63 + 127) // 255


def decode_pixels(raw: bytes, width: int, height: int, stride: int,
                  bpp: int, fmt: str) -> List[bytes]:
    """解码为从上到下的 RGB 行（每行 width*3 字节）。"""
    rows: List[bytes] = []
    if bpp == 16:
        swap = fmt == "bgr565"
        for y in range(height):
            row = raw[y * stride:y * stride + width * 2]
            out = bytearray(width * 3)
            for x in range(width):
                v = row[x * 2] | (row[x * 2 + 1] << 8)
                r = _expand5((v >> 11) & 0x1F)
                g = _expand6((v >> 5) & 0x3F)
                b = _expand5(v & 0x1F)
                if swap:
                    r, b = b, r
                out[x * 3] = r
                out[x * 3 + 1] = g
                out[x * 3 + 2] = b
            rows.append(bytes(out))
    elif bpp == 24:
        for y in range(height):
            row = raw[y * stride:y * stride + width * 3]
            out = bytearray(width * 3)
            for x in range(width):
                b, g, r = row[x * 3], row[x * 3 + 1], row[x * 3 + 2]
                out[x * 3] = r
                out[x * 3 + 1] = g
                out[x * 3 + 2] = b
            rows.append(bytes(out))
    elif bpp == 32:
        for y in range(height):
            row = raw[y * stride:y * stride + width * 4]
            out = bytearray(width * 3)
            for x in range(width):
                b, g, r = row[x * 4], row[x * 4 + 1], row[x * 4 + 2]
                out[x * 3] = r
                out[x * 3 + 1] = g
                out[x * 3 + 2] = b
            rows.append(bytes(out))
    else:
        raise FormatError("不支持的位深: %d" % bpp)
    return rows


def encode_pixels(rows: List[bytes], width: int, height: int,
                  bpp: int, fmt: str) -> bytes:
    if bpp == 16:
        stride = ((width * 2 + 3) // 4) * 4
        out = bytearray(stride * height)
        swap = fmt == "bgr565"
        for y in range(height):
            row = rows[y]
            base = y * stride
            for x in range(width):
                r = row[x * 3]
                g = row[x * 3 + 1]
                b = row[x * 3 + 2]
                if swap:
                    r, b = b, r
                v = (_quant5(r) << 11) | (_quant6(g) << 5) | _quant5(b)
                out[base + x * 2] = v & 0xFF
                out[base + x * 2 + 1] = (v >> 8) & 0xFF
        return bytes(out)
    if bpp == 24:
        stride = ((width * 3 + 3) // 4) * 4
        out = bytearray(stride * height)
        for y in range(height):
            row = rows[y]
            base = y * stride
            for x in range(width):
                r = row[x * 3]
                g = row[x * 3 + 1]
                b = row[x * 3 + 2]
                out[base + x * 3] = b
                out[base + x * 3 + 1] = g
                out[base + x * 3 + 2] = r
        return bytes(out)
    raise FormatError("打包只支持 16/24bpp，当前 %dbpp" % bpp)


# ---------------------------------------------------------------------------
# PNG / BMP 读写
# ---------------------------------------------------------------------------

def write_png(path: str, width: int, height: int, rows: List[bytes]) -> None:
    raw = bytearray()
    for row in rows:
        raw.append(0)
        raw.extend(row)

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)


def write_bmp24(path: str, width: int, height: int, rows: List[bytes]) -> None:
    row_stride = ((width * 3 + 3) // 4) * 4
    image_size = row_stride * height
    header = struct.pack("<2sIHHI", b"BM", BMP_HEADER_SIZE + image_size, 0, 0, BMP_HEADER_SIZE)
    header += struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0,
                          image_size, 2834, 2834, 0, 0)
    with open(path, "wb") as f:
        f.write(header)
        for y in range(height - 1, -1, -1):
            row = rows[y]
            out = bytearray(row_stride)
            for x in range(width):
                out[x * 3] = row[x * 3 + 2]
                out[x * 3 + 1] = row[x * 3 + 1]
                out[x * 3 + 2] = row[x * 3]
            f.write(out)


def _load_with_pillow(path: str) -> Tuple[int, int, List[bytes]]:
    try:
        from PIL import Image
    except ImportError:
        raise FormatError("读取 PNG/JPG 需要 Pillow，请先执行: pip install pillow")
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
    return width, height, [data[y * width * 3:(y + 1) * width * 3] for y in range(height)]


def read_bmp(path: str, fmt: str) -> Tuple[int, int, List[bytes]]:
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < BMP_HEADER_SIZE or data[:2] != b"BM":
        raise FormatError("不是有效的 BMP 文件")
    off_bits = u32(data, 10)
    width = s32(data, 18)
    height_signed = s32(data, 22)
    bpp = u16(data, 28)
    compression = u32(data, 30)
    if width <= 0 or height_signed == 0:
        raise FormatError("BMP 尺寸无效")
    height = abs(height_signed)
    top_down = height_signed < 0

    if bpp == 16 and compression == 0:
        stride = ((width * 2 + 3) // 4) * 4
        rows = decode_pixels(data[off_bits:off_bits + stride * height], width, height, stride, 16, fmt)
    elif bpp == 24 and compression == 0:
        stride = ((width * 3 + 3) // 4) * 4
        rows = decode_pixels(data[off_bits:off_bits + stride * height], width, height, stride, 24, fmt)
    elif bpp == 32 and compression == 0:
        rows = decode_pixels(data[off_bits:off_bits + width * 4 * height], width, height, width * 4, 32, fmt)
    else:
        return _load_with_pillow(path)
    if not top_down:
        rows.reverse()
    return width, height, rows


def load_image(path: str, fmt: str) -> Tuple[int, int, List[bytes]]:
    if os.path.splitext(path)[1].lower() == ".bmp":
        return read_bmp(path, fmt)
    return _load_with_pillow(path)


# ---------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------

def _read(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _fmt_id(blk: LogoBlock) -> str:
    return str(blk.info_id) if blk.info_id is not None else "-"


def cmd_list(args: argparse.Namespace) -> int:
    data = _read(args.image)
    blocks = iter_logos(data)
    if not blocks:
        print("没有在 %s 中找到 oemlogo 容器" % args.image)
        return 1
    print("在 %s 中找到 %d 个 logo：\n" % (args.image, len(blocks)))
    print("%-4s %-5s %-12s %-12s %-6s %-12s %s"
          % ("#", "ID", "容器偏移", "分辨率", "位深", "像素字节", "像素SHA1(前12)"))
    print("-" * 82)
    for blk in blocks:
        pix = data[blk.pixel_offset:blk.pixel_offset + blk.pixel_size]
        digest = hashlib.sha1(pix).hexdigest()[:12]
        print("%-4d %-5s 0x%-10X %-12s %-6d %-12d %s"
              % (blk.index, _fmt_id(blk), blk.container_offset,
                 "%dx%d" % (blk.width, blk.height), blk.bpp, blk.pixel_size, digest))
    print("\n提示：相同 SHA1 表示像素完全相同（重复槽位）。")
    return 0


def cmd_unpack(args: argparse.Namespace) -> int:
    data = _read(args.image)
    blocks = iter_logos(data)
    if not blocks:
        print("没有找到 oemlogo 容器", file=sys.stderr)
        return 1
    outdir = args.out or (os.path.splitext(os.path.basename(args.image))[0] + "_logos")
    os.makedirs(outdir, exist_ok=True)

    manifest = {"source": os.path.abspath(args.image), "pixel_format": args.pixel_format, "logos": []}
    for blk in blocks:
        raw = data[blk.pixel_offset:blk.pixel_offset + blk.pixel_size]
        rows = decode_pixels(raw, blk.width, blk.height, blk.stride, blk.bpp, args.pixel_format)
        name = "logo_%d_%s_%dx%d" % (blk.index, _fmt_id(blk), blk.width, blk.height)
        write_png(os.path.join(outdir, name + ".png"), blk.width, blk.height, rows)
        # 同时导出该容器原始切片，便于备份
        end = blk.pixel_offset + blk.pixel_size
        with open(os.path.join(outdir, name + ".mbn"), "wb") as f:
            f.write(data[blk.container_offset:end])
        manifest["logos"].append({
            "index": blk.index,
            "info_id": blk.info_id,
            "container_offset": "0x%X" % blk.container_offset,
            "block_offset": ("0x%X" % blk.block_offset) if blk.block_offset is not None else None,
            "bmp_offset": "0x%X" % blk.bmp_offset,
            "pixel_offset": "0x%X" % blk.pixel_offset,
            "width": blk.width,
            "height": blk.height,
            "bpp": blk.bpp,
            "pixel_size": blk.pixel_size,
            "png": name + ".png",
            "mbn": name + ".mbn",
        })
        print("导出: %s.png (%dx%d)  ID=%s  偏移=0x%X"
              % (name, blk.width, blk.height, _fmt_id(blk), blk.container_offset))

    with open(os.path.join(outdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    print("\n完成，输出目录: %s" % outdir)
    print("manifest: %s" % os.path.join(outdir, "manifest.json"))
    return 0


def _select_block(blocks: List[LogoBlock], target: str) -> LogoBlock:
    # 编号是唯一可靠的定位方式（同 ID 会有多个槽位）
    if target.lower().startswith("id:"):
        want = target[3:]
        for blk in blocks:
            if blk.info_id is not None and str(blk.info_id) == want:
                return blk
        raise FormatError("找不到 ID=%s 的槽位" % want)
    if target.isdigit() and 0 <= int(target) < len(blocks):
        return blocks[int(target)]
    raise FormatError("目标请填列表里的编号（0~%d）或 id:351 形式"
                      % (len(blocks) - 1))


def cmd_replace(args: argparse.Namespace) -> int:
    data = _read(args.image)
    blocks = iter_logos(data)
    if not blocks:
        print("没有找到 oemlogo 容器", file=sys.stderr)
        return 1
    blk = _select_block(blocks, args.target)

    width, height, rows = load_image(args.new_image, args.pixel_format)
    if (width, height) != (blk.width, blk.height):
        raise FormatError(
            "新图片尺寸 %dx%d 与目标槽位 %dx%d 不一致。\n"
            "设备只接受原始分辨率，请先用图像工具把图片调整为 %dx%d 再来替换。"
            % (width, height, blk.width, blk.height, blk.width, blk.height)
        )

    pixel_data = encode_pixels(rows, width, height, blk.bpp, args.pixel_format)
    if len(pixel_data) != blk.pixel_size:
        raise FormatError("编码后像素长度 %d 与槽位 %d 不一致"
                          % (len(pixel_data), blk.pixel_size))

    out = bytearray(data)
    out[blk.pixel_offset:blk.pixel_offset + blk.pixel_size] = pixel_data
    # 像素长度不变，所有头部字段（含条目大小）保持原样，避免破坏槽位布局。

    out_path = args.out or (os.path.splitext(args.image)[0] + "_new.img")
    with open(out_path, "wb") as f:
        f.write(out)
    print("已替换 ID=%s（编号 %d）" % (_fmt_id(blk), blk.index))
    print("  槽位偏移 : 0x%X" % blk.container_offset)
    print("  分辨率   : %dx%d  位深 %d  像素 %d 字节"
          % (blk.width, blk.height, blk.bpp, blk.pixel_size))
    print("  输出镜像 : %s" % out_path)
    print("\n刷回示意（务必先备份原 oeminfo）：")
    print("  adb push %s /sdcard/oeminfo_new.img" % out_path)
    print("  adb shell su -c 'dd if=/sdcard/oeminfo_new.img of=/dev/block/by-name/oeminfo && sync'")
    return 0


def cmd_pack(args: argparse.Namespace) -> int:
    """把 unpack 输出目录（可能已被修改过的 PNG）整体打包回 oeminfo。"""
    data = _read(args.image)
    blocks = iter_logos(data)
    if not blocks:
        print("没有找到 oemlogo 容器", file=sys.stderr)
        return 1

    folder = args.folder
    if not os.path.isdir(folder):
        raise FormatError("目录不存在: %s" % folder)

    # index -> png 路径：优先用 manifest.json，其次按文件名 logo_<index>_* 匹配
    png_by_index = {}
    manifest_path = os.path.join(folder, "manifest.json")
    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        for item in manifest.get("logos", []):
            png = item.get("png")
            if png and os.path.exists(os.path.join(folder, png)):
                png_by_index[int(item["index"])] = os.path.join(folder, png)
    if not png_by_index:
        for name in os.listdir(folder):
            m = re.match(r"logo_(\d+)_.*\.png$", name)
            if m:
                png_by_index[int(m.group(1))] = os.path.join(folder, name)
    if not png_by_index:
        raise FormatError("目录里没有找到 logo_<编号>_*.png")

    out = bytearray(data)
    replaced = 0
    for blk in blocks:
        png = png_by_index.get(blk.index)
        if not png:
            print("跳过 #%d（目录里没有对应 PNG）" % blk.index)
            continue
        width, height, rows = load_image(png, args.pixel_format)
        if (width, height) != (blk.width, blk.height):
            raise FormatError(
                "#%d 的图片 %s 尺寸为 %dx%d，与槽位 %dx%d 不一致。"
                % (blk.index, os.path.basename(png), width, height, blk.width, blk.height)
            )
        pixel_data = encode_pixels(rows, width, height, blk.bpp, args.pixel_format)
        if len(pixel_data) != blk.pixel_size:
            raise FormatError("#%d 编码后像素长度异常" % blk.index)
        out[blk.pixel_offset:blk.pixel_offset + blk.pixel_size] = pixel_data
        print("打包 #%d ID=%s %dx%d <- %s"
              % (blk.index, _fmt_id(blk), blk.width, blk.height, os.path.basename(png)))
        replaced += 1

    out_path = args.out or (os.path.splitext(args.image)[0] + "_new.img")
    with open(out_path, "wb") as f:
        f.write(out)
    print("\n共打包 %d 个 logo，输出镜像: %s" % (replaced, out_path))
    return 0


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="直接解析华为 oeminfo 分区里的开机第一屏 logo",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python3 oeminfo_logo.py list oeminfo\n"
            "  python3 oeminfo_logo.py unpack oeminfo -o logos\n"
            "  python3 oeminfo_logo.py replace oeminfo 3 new.png -o oeminfo_new.img\n"
            "  python3 oeminfo_logo.py pack    oeminfo logos -o oeminfo_new.img\n"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="列出 oeminfo 内的所有 logo")
    p_list.add_argument("image", help="oeminfo 分区镜像")
    p_list.set_defaults(func=cmd_list)

    p_unpack = sub.add_parser("unpack", help="导出所有 logo 为 PNG")
    p_unpack.add_argument("image", help="oeminfo 分区镜像")
    p_unpack.add_argument("-o", "--out", help="输出目录（默认 <镜像名>_logos）")
    p_unpack.add_argument("--pixel-format", choices=PIXEL_FORMATS, default="rgb565",
                          help="16bpp 像素格式（默认 rgb565）")
    p_unpack.set_defaults(func=cmd_unpack)

    p_replace = sub.add_parser("replace", help="替换某个 logo 的像素")
    p_replace.add_argument("image", help="oeminfo 分区镜像")
    p_replace.add_argument("target", help="list 里的编号（#，如 3），或用 id:351 指定 ID")
    p_replace.add_argument("new_image", help="新图片（分辨率必须与目标槽位一致）")
    p_replace.add_argument("-o", "--out", help="输出镜像（默认 <镜像名>_new.img）")
    p_replace.add_argument("--pixel-format", choices=PIXEL_FORMATS, default="rgb565",
                           help="16bpp 像素格式（默认 rgb565）")
    p_replace.set_defaults(func=cmd_replace)

    p_pack = sub.add_parser("pack", help="把解包目录里的 PNG 整体打包回 oeminfo")
    p_pack.add_argument("image", help="oeminfo 分区镜像")
    p_pack.add_argument("folder", help="unpack 的输出目录（含 manifest.json / logo_*.png）")
    p_pack.add_argument("-o", "--out", help="输出镜像（默认 <镜像名>_new.img）")
    p_pack.add_argument("--pixel-format", choices=PIXEL_FORMATS, default="rgb565",
                        help="16bpp 像素格式（默认 rgb565）")
    p_pack.set_defaults(func=cmd_pack)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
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
