#!/usr/bin/env python3
"""Generate a looping reshoot GIF and original static PNGs from selected batch pages."""

# 填写原录像中没拍清楚、需要重拍的原始页码。只要一页中有二维码未能解码，就填这一页的页码。
# 脚本从原批次中选出对应的静态 PNG，生成 reshoot.gif，并复制这些原始 PNG。
# 从仓库根目录运行。输入传原批次目录，或只含一个批次的 transfer-pages 目录。
#
# Windows PowerShell
# py -3 .\sender\join_reshoot_pages.py 'C:\Data\transfer-pages' --pages 7 012-page.png -o '.\reshoot'
#
# Linux Bash
# python3 ./sender/join_reshoot_pages.py '/path/to/transfer-pages' --pages 7 012-page.png -o ./reshoot
#
# 也可以用 --list-file missing-pages.txt 代替 --pages。文件中填页码或 PNG 文件名，
# 可用换行、空格或逗号分隔。比如第一行写 7，第二行写 012-page.png。
#
# 输出目录用一个新名字。静态图保留原文件名，GIF 也保留图里的原批次和页码。
# --frame-ms 800 是 GIF 每个数据页的默认停留时间。只输出逐页 PNG 时加 --individual。

import argparse
import re
import shutil
import struct
import tempfile
import zlib
from pathlib import Path

from make_qr_screen import MARKER_MS, write_gif_frame


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PAGE_NAME = re.compile(r"(\d+)-page\.png$", re.IGNORECASE)
MARKER_NAME = re.compile(r"\d+-(start|end)\.png$", re.IGNORECASE)
PNG_FORMAT = (8, 3, 0, 0, 0)


def read_page(path):
    data = path.read_bytes()
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("{} is not a PNG".format(path.name))
    compressed = []
    palette = None
    width = height = 0
    offset = len(PNG_SIGNATURE)
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        chunk = data[offset + 8:offset + 8 + size]
        offset += size + 12
        if kind == b"IHDR":
            width, height, *format_fields = struct.unpack(">IIBBBBB", chunk)
            if tuple(format_fields) != PNG_FORMAT:
                raise ValueError("{} must be an original PNG from make_qr_screen.py".format(path.name))
        elif kind == b"PLTE":
            palette = chunk
        elif kind == b"IDAT":
            compressed.append(chunk)
        elif kind == b"IEND":
            break
    raster = zlib.decompress(b"".join(compressed))
    stride = width + 1
    if not width or not height or len(raster) != stride * height or any(raster[::stride]):
        raise ValueError("{} must be an original PNG from make_qr_screen.py".format(path.name))
    if not palette or len(palette) != 12 or not palette.startswith(b"\xff\xff\xff"):
        raise ValueError("{} does not have the sender's white-background palette".format(path.name))
    return width, height, palette, raster


def write_reshoot_gif(output, frames):
    width, height, palette, _ = read_page(frames[0][0])
    if max(width, height) > 65535:
        raise ValueError("GIF dimensions must be at most 65535 pixels per side.")
    with output.open("wb") as stream:
        stream.write(b"GIF89a")
        stream.write(struct.pack("<HHBBB", width, height, 0xf1, 0, 0))
        stream.write(palette)
        stream.write(b"\x21\xff\x0bNETSCAPE2.0\x03\x01\0\0\0")
        for path, delay in frames:
            next_width, next_height, next_palette, scanlines = read_page(path)
            if (next_width, next_height, next_palette) != (width, height, palette):
                raise ValueError("Frame dimensions or palette differ: {}".format(path.name))
            stride = width + 1
            raster = b"".join(scanlines[offset + 1:offset + stride] for offset in range(0, len(scanlines), stride))
            write_gif_frame(stream, (width, height), raster, delay)
        stream.write(b"\x3b")


def parse_pages(values):
    pages = set()
    for token in re.split(r"[\s,\uFF0C\u3001]+", " ".join(values).strip()):
        matched = PAGE_NAME.fullmatch(token)
        number = matched.group(1) if matched else token
        if not re.fullmatch(r"[0-9]+", number) or int(number) < 1:
            raise ValueError("Invalid page number or PNG filename: {!r}".format(token))
        pages.add(int(number))
    return sorted(pages)


def find_source(source):
    if not source.is_dir():
        raise ValueError("Input directory does not exist: {}".format(source))
    if not any(PAGE_NAME.fullmatch(path.name) and path.is_file() for path in source.iterdir()):
        batches = [path for path in source.glob("batch-*") if path.is_dir()]
        if len(batches) > 1:
            raise ValueError("Multiple batch directories found. Pass the exact batch directory.")
        if batches:
            source = batches[0]
    return source


def select_frames(source, pages):
    available = {}
    markers = {}
    for path in source.iterdir():
        if not path.is_file():
            continue
        page_match = PAGE_NAME.fullmatch(path.name)
        marker_match = MARKER_NAME.fullmatch(path.name)
        if page_match:
            number = int(page_match.group(1))
            if number in available:
                raise ValueError("Multiple PNG files for original page {}".format(number))
            available[number] = path
        elif marker_match:
            kind = marker_match.group(1).lower()
            if kind in markers:
                raise ValueError("Multiple {} marker PNG files".format(kind))
            markers[kind] = path
    missing = [str(page) for page in pages if page not in available]
    if missing:
        raise ValueError("Page PNGs missing in {}: {}".format(source, ", ".join(missing)))
    return [available[page] for page in pages], markers


def copy_static(paths, output):
    output.mkdir(parents=True, exist_ok=True)
    for original in paths:
        target = output / original.name
        if target.is_file() and target.read_bytes() == original.read_bytes():
            continue
        with original.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Original batch directory or its parent")
    choices = parser.add_mutually_exclusive_group(required=True)
    choices.add_argument("--pages", nargs="+", help="Original page numbers or PNG names for pages to reshoot, separated by spaces or commas")
    choices.add_argument("--list-file", type=Path, help="Text file listing original page numbers or PNG names for pages to reshoot")
    parser.add_argument("-o", "--output", type=Path, default=Path("reshoot"), help="New output directory")
    parser.add_argument("--frame-ms", type=int, default=800, help="GIF display time per data page (default: 800 ms)")
    parser.add_argument("--individual", action="store_true", help="Copy the selected static PNGs only")
    args = parser.parse_args()
    try:
        if not 20 <= args.frame_ms <= 655350:
            raise ValueError("--frame-ms must be between 20 and 655350.")
        values = args.pages if args.pages is not None else [args.list_file.read_text(encoding="utf-8-sig")]
        pages = parse_pages(values)
        source = find_source(args.source)
        paths, markers = select_frames(source, pages)
        output = args.output
        if args.individual:
            copy_static(paths, output)
        else:
            if output.exists():
                raise ValueError("Output already exists. Choose a new directory: {}".format(output))
            output.parent.mkdir(parents=True, exist_ok=True)
            frames = [(path, args.frame_ms) for path in paths]
            if "start" in markers:
                frames.insert(0, (markers["start"], MARKER_MS))
            if "end" in markers:
                frames.append((markers["end"], MARKER_MS))
            with tempfile.TemporaryDirectory(prefix=".reshoot-", dir=str(output.parent)) as temp:
                stage = Path(temp) / "result"
                copy_static(paths, stage)
                write_reshoot_gif(stage / "reshoot.gif", frames)
                stage.rename(output)
            print("GIF: {}".format(output / "reshoot.gif"))
        print("Saved {} static PNGs to {}".format(len(paths), output))
        print("Original pages: {}".format(", ".join(map(str, pages))))
    except (OSError, ValueError, zlib.error, struct.error) as error:
        parser.exit(1, "Error: {}\n".format(error))


if __name__ == "__main__":
    main()
