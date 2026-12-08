#!/usr/bin/env python3
"""Pack a file or directory of text into a looping QR GIF or SVG grids."""

import argparse
import codecs
import gzip
import hashlib
import io
import json
import math
import os
import re
import struct
import sys
import tarfile
import tempfile
import time
import zlib
from binascii import hexlify
from collections import namedtuple
from datetime import datetime, timedelta
from pathlib import Path

from qrcodegen import QrCode, QrSegment


# Magic, archive SHA-256, global fragment index and count, fragments per page.
FRAGMENT_HEADER = struct.Struct(">4s32sIIB")
MAX_TOTAL_CODES = (1 << 32) - 1
ERROR_LEVELS = {"M": QrCode.Ecc.MEDIUM, "Q": QrCode.Ecc.QUARTILE}
TEXT_CONTROLS = re.compile(r"[\x00-\x08\x0e-\x1f\x7f-\x84\x86-\x9f]")
READ_SIZE = 65536
QUIET_ZONE = 6
SCREEN_MARGIN_PERCENT = 3
MAX_PAGE_CODES = 255
PROGRESS_INTERVAL = 5
DEFAULT_FRAME_MS = 120
MARKER_MS = 600
MARKER_HEADER = struct.Struct(">4s32sBII")
MARKER_LETTERS = {
    "A": (14, 17, 17, 31, 17, 17, 17), "D": (30, 17, 17, 17, 17, 17, 30),
    "E": (31, 16, 16, 30, 16, 16, 31), "N": (17, 25, 25, 21, 19, 19, 17),
    "R": (30, 17, 17, 30, 20, 18, 17), "S": (15, 16, 16, 14, 1, 1, 30),
    "T": (31, 4, 4, 4, 4, 4, 4),
}


class Layout(namedtuple("Layout", "version columns rows pixels chunk_bytes")):
    __slots__ = ()

    @property
    def slots(self):
        return min(self.columns * self.rows, MAX_PAGE_CODES)

    @property
    def capacity(self):
        return self.slots * self.chunk_bytes


class Progress:
    def __init__(self):
        self.last = float("-inf")

    def report(self, message, *values, force=False):
        now = time.monotonic()
        if force or now - self.last >= PROGRESS_INTERVAL:
            print(message.format(*values), file=sys.stderr, flush=True)
            self.last = now


class ProgressReader:
    def __init__(self, stream, size, label, progress):
        self.stream = stream
        self.size = size
        self.label = label
        self.progress = progress
        self.done = 0

    def read(self, size):
        block = self.stream.read(size)
        if block:
            self.done += len(block)
            self.progress.report("{} ({:,}/{:,} bytes).", self.label, self.done, self.size)
        return block


def is_text(stream):
    first = stream.read(READ_SIZE)
    if first.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encoding = "utf-32"
    elif first.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    else:
        encoding = "utf-8-sig"

    decoder = codecs.getincrementaldecoder(encoding)()
    block = first
    try:
        while block:
            if TEXT_CONTROLS.search(decoder.decode(block)):
                return False
            block = stream.read(READ_SIZE)
        return not TEXT_CONTROLS.search(decoder.decode(b"", final=True))
    except UnicodeDecodeError:
        return False


def raise_walk_error(error):
    raise error


def file_signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def placeholder_data(name, relative_path, info):
    seconds, nanoseconds = divmod(info.st_mtime_ns, 1000000000)
    modified = datetime(1970, 1, 1) + timedelta(seconds=seconds)
    metadata = {
        "status": "non_text_placeholder",
        "name": name,
        "relative_path": relative_path,
        "size_bytes": info.st_size,
        "modified_at_utc": "{}.{:09d}Z".format(modified.isoformat(), nanoseconds),
    }
    return (json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8", errors="backslashreplace"
    )


def pack_files(source, output, pages_root, archive, progress):
    script = Path(__file__).resolve()
    exclude = {script, script.with_name("qrcodegen.py"), output, pages_root}
    if source.is_file():
        base = source.parent
        tree = [(str(base), [], [source.name])]
    else:
        base = source
        tree = os.walk(str(base), onerror=raise_walk_error)
    included = placeholders = folders = 0
    with gzip.GzipFile(filename="", fileobj=archive, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for current, directories, files in tree:
                parent = Path(current)
                directories[:] = [
                    name for name in sorted(directories)
                    if parent / name not in exclude and not (parent / name).is_symlink()
                ]
                if parent != base:
                    entry = tarfile.TarInfo(parent.relative_to(base).as_posix())
                    entry.type = tarfile.DIRTYPE
                    entry.mode = 0o755
                    tar.addfile(entry)
                    folders += 1
                progress.report(
                    "Scanning input. Packed {:,} text files and {:,} placeholders. Visited {:,} subdirectories.",
                    included, placeholders, folders,
                )
                for name in sorted(files):
                    path = parent / name
                    if path in exclude or path.is_symlink() or not path.is_file():
                        continue
                    with path.open("rb") as stream:
                        info = os.fstat(stream.fileno())
                        original = file_signature(info)
                        text = is_text(ProgressReader(stream, info.st_size, "Checking file", progress))
                        relative_path = path.relative_to(base).as_posix()
                        entry = tarfile.TarInfo(relative_path)
                        entry.mode = 0o644
                        if text:
                            stream.seek(0)
                            entry.size = info.st_size
                            reader = ProgressReader(stream, entry.size, "Compressing file", progress)
                            tar.addfile(entry, reader)
                            included += 1
                        else:
                            payload = placeholder_data(path.name, relative_path, info)
                            entry.size = len(payload)
                            tar.addfile(entry, io.BytesIO(payload))
                            placeholders += 1
                        if file_signature(path.stat()) != original:
                            raise ValueError("Input changed during capture: {}".format(path))
                    progress.report(
                        "Scanning input. Packed {:,} text files and {:,} placeholders. Visited {:,} subdirectories.",
                        included, placeholders, folders,
                    )
    return included, placeholders, folders


def chunk_capacity(version, ecc):
    # Use the pinned encoder's codeword table and its byte-mode length field.
    codewords = QrCode._get_num_data_codewords(version, ecc)
    mode_bits = 4 + QrSegment.Mode.BYTE.num_char_count_bits(version)
    return max(0, codewords - math.ceil(mode_bits / 8) - FRAGMENT_HEADER.size)


def pitch(version):
    return 4 * version + 17 + QUIET_ZONE


def screen_size(text):
    try:
        width, height = map(int, text.lower().split("x"))
        if min(width, height) > 0:
            return width, height
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Use positive WIDTHxHEIGHT, for example 1920x1080.")


def usable_screen(screen):
    # Reserve this frame even when the grid nearly fills the screen.
    return tuple(size - 2 * ((size * SCREEN_MARGIN_PERCENT + 99) // 100) for size in screen)


def possible_layouts(screen, pixels, max_columns, max_rows, max_version, ecc):
    width, height = screen
    for version in range(1, max_version + 1):
        unit = pitch(version)
        columns = min(max_columns, (width // pixels - QUIET_ZONE) // unit)
        rows = min(max_rows, (height // pixels - QUIET_ZONE) // unit)
        capacity = chunk_capacity(version, ecc)
        if columns > 0 and rows > 0 and capacity > 0:
            yield Layout(version, columns, rows, pixels, capacity)


def best_fit(size, screen, layout_limits, *, fixed_count=None):
    width, height = screen
    candidates = []
    for limit in layout_limits:
        count = fixed_count or math.ceil(size / limit.chunk_bytes)
        if count > limit.slots or size > count * limit.chunk_bytes:
            continue
        unit = pitch(limit.version)
        for columns in range(1, min(limit.columns, count) + 1):
            rows = math.ceil(count / columns)
            if rows <= limit.rows:
                pixels = min(
                    width // (columns * unit + QUIET_ZONE),
                    height // (rows * unit + QUIET_ZONE),
                )
                layout = Layout(limit.version, columns, rows, pixels, limit.chunk_bytes)
                # Fewer codes need fewer successful reads. Prefer larger modules
                # and then smaller QR symbols when the number of codes is tied.
                candidates.append((count, -pixels, limit.version, columns * rows, layout))
    return min(candidates)[-1]


def encode_grid(archive, layout, ecc, digest, start, count, per_page, chunk_size, progress):
    end = min(start + per_page, count + 1)
    codes = []
    for index in range(start, end):
        progress.report("Generating QR code {:,}/{:,}.", index, count)
        chunk = archive.read(chunk_size)
        payload = FRAGMENT_HEADER.pack(b"QRF2", digest, index, count, per_page) + chunk
        code = QrCode.encode_segments(
            [QrSegment.make_bytes(payload)], ecc, minversion=layout.version,
            maxversion=layout.version, boostecl=False,
        )
        codes.append(code)
    return codes


def qr_path(code):
    runs = []
    size = code.get_size()
    for y in range(size):
        x = 0
        while x < size:
            if not code.get_module(x, y):
                x += 1
                continue
            start = x
            while x < size and code.get_module(x, y):
                x += 1
            length = x - start
            runs.append("M{} {}h{}v1h-{}z".format(start, y, length, length))
    return "".join(runs)


def grid_positions(codes, screen, layout):
    width, height = screen
    step = pitch(layout.version) * layout.pixels
    margin = QUIET_ZONE * layout.pixels
    top = (height - layout.rows * step - margin) // 2 + margin
    for index, code in enumerate(codes):
        row, column = divmod(index, layout.columns)
        row_count = min(layout.columns, len(codes) - row * layout.columns)
        left = (width - row_count * step - margin) // 2 + margin
        yield code, left + column * step, top + row * step


def svg_grid(codes, screen, layout):
    width, height = screen
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {} {}" '
        'width="100%" height="100%" style="background:#fff" role="img" '
        'aria-label="QR code grid">'.format(width, height),
        '<rect width="100%" height="100%" fill="#fff"/>',
    ]
    for code, x, y in grid_positions(codes, screen, layout):
        svg.append(
            '<path transform="translate({} {}) scale({})" '
            'shape-rendering="crispEdges" d="{}"/>'.format(x, y, layout.pixels, qr_path(code))
        )
    svg.append("</svg>")
    return "\n".join(svg) + "\n"


def raster_code(raster, width, code, left, top, pixels):
    modules = code.get_size()
    colors = (b"\0" * pixels, b"\1" * pixels)
    size = modules * pixels
    for y in range(modules):
        row = b"".join(colors[code.get_module(x, y)] for x in range(modules))
        offset = (top + y * pixels) * width + left
        for _ in range(pixels):
            raster[offset:offset + size] = row
            offset += width


def raster_grid(codes, screen, layout):
    width, height = screen
    raster = bytearray(width * height)
    for code, x, y in grid_positions(codes, screen, layout):
        raster_code(raster, width, code, x, y, layout.pixels)
    return raster


def raster_marker(screen, digest, kind, pages, count):
    width, height = screen
    label = "START" if kind == 1 else "END"
    message = MARKER_HEADER.pack(b"QRM1", digest, kind, pages, count)
    qr = QrCode.encode_binary(message, QrCode.Ecc.QUARTILE)
    modules = qr.get_size()
    text_units = 6 * len(label) - 1
    letter = min(width // (text_units + 4), height // 24)
    qr_top = height * 2 // 5
    pixels = min(width // (modules + 8), (height - qr_top) // (modules + 8))
    if letter < 1 or pixels < 1:
        raise ValueError("The screen is too small to fit a GIF start or end marker.")
    raster = bytearray(width * height)
    left = (width - text_units * letter) // 2
    top = height // 16
    stroke = bytes((2 if kind == 1 else 3,)) * letter
    for offset, char in enumerate(label):
        for y, bits in enumerate(MARKER_LETTERS[char]):
            for x in range(5):
                if bits & (1 << (4 - x)):
                    pos = (top + y * letter) * width + left + (offset * 6 + x) * letter
                    for _ in range(letter):
                        raster[pos:pos + letter] = stroke
                        pos += width
    box = modules * pixels
    raster_code(raster, width, qr, (width - box) // 2, qr_top + (height - qr_top - box) // 2, pixels)
    return raster


def gif_lzw(raster):
    # Four palette entries, with clear and end codes numbered four and five.
    clear, end = 4, 5
    table = {}
    width, next_code = 3, 6
    output = bytearray()
    buffer = used = 0

    def emit(code):
        nonlocal buffer, used
        buffer |= code << used
        used += width
        while used >= 8:
            output.append(buffer & 255)
            buffer >>= 8
            used -= 8

    emit(clear)
    values = iter(raster)
    prefix = next(values)
    for value in values:
        key = (prefix, value)
        match = table.get(key)
        if match is not None:
            prefix = match
            continue
        emit(prefix)
        if next_code < 4096:
            table[key] = next_code
            if next_code == 1 << width:
                width += 1
            next_code += 1
        else:
            emit(clear)
            table.clear()
            width, next_code = 3, 6
        prefix = value
    emit(prefix)
    if next_code == 1 << width and width < 12:
        width += 1
    emit(end)
    if used:
        output.append(buffer)
    return output


def write_gif_frame(stream, screen, raster, milliseconds):
    width, height = screen
    stream.write(b"\x21\xf9\x04\x04")
    stream.write(struct.pack("<H", (milliseconds + 9) // 10))
    stream.write(b"\0\0")
    stream.write(struct.pack("<BHHHHBB", 0x2c, 0, 0, width, height, 0, 2))
    encoded = gif_lzw(raster)
    for offset in range(0, len(encoded), 255):
        block = encoded[offset:offset + 255]
        stream.write(bytes((len(block),)))
        stream.write(block)
    stream.write(b"\0")


FRAME_PALETTE = bytes((255, 255, 255, 0, 0, 0, 0, 102, 61, 155, 25, 35))


def write_png_chunk(stream, kind, data):
    stream.write(struct.pack(">I", len(data)))
    stream.write(kind)
    stream.write(data)
    stream.write(struct.pack(">I", zlib.crc32(data, zlib.crc32(kind)) & 0xffffffff))


def write_png(filename, screen, raster):
    width, height = screen
    stride = width + 1
    rows = bytearray(stride * height)
    # The first byte of each scanline selects PNG's unfiltered row format.
    for y in range(height):
        offset = y * stride + 1
        rows[offset:offset + width] = raster[y * width:(y + 1) * width]
    with filename.open("wb") as stream:
        stream.write(b"\x89PNG\r\n\x1a\n")
        write_png_chunk(stream, b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 3, 0, 0, 0))
        write_png_chunk(stream, b"PLTE", FRAME_PALETTE)
        write_png_chunk(stream, b"IDAT", zlib.compress(rows))
        write_png_chunk(stream, b"IEND", b"")


def write_gif(output, pages_root, screen, page_grids, digest, pages, count, frame_ms, progress):
    if max(screen) > 65535:
        raise ValueError("GIF dimensions must be at most 65535 pixels per side.")
    if pages_root.is_symlink():
        raise ValueError("The page output directory is a symbolic link: {}".format(pages_root))
    pages_root.mkdir(exist_ok=True)
    digits = max(3, len(str(pages + 1)))

    with tempfile.TemporaryDirectory(prefix=".build-", dir=str(pages_root)) as tmp:
        stage = Path(tmp)
        gif = stage / "animation.gif"
        frames = stage / "frames"
        frames.mkdir()
        with gif.open("wb") as stream:
            stream.write(b"GIF89a")
            stream.write(struct.pack("<HHBBB", screen[0], screen[1], 0xf1, 0, 0))
            stream.write(FRAME_PALETTE)
            stream.write(b"\x21\xff\x0bNETSCAPE2.0\x03\x01\0\0\0")

            first = raster_marker(screen, digest, 1, pages, count)
            write_gif_frame(stream, screen, first, MARKER_MS)
            write_png(frames / "{:0{}}-start.png".format(0, digits), screen, first)
            del first

            for page, (codes, layout) in enumerate(page_grids, 1):
                raster = raster_grid(codes, screen, layout)
                write_gif_frame(stream, screen, raster, frame_ms)
                write_png(frames / "{:0{}}-page.png".format(page, digits), screen, raster)
                progress.report("Generated GIF and PNG page {:,}/{:,}.", page, pages,
                                force=(page == 1 or page == pages))

            last = raster_marker(screen, digest, 2, pages, count)
            write_gif_frame(stream, screen, last, MARKER_MS)
            write_png(frames / "{:0{}}-end.png".format(pages + 1, digits), screen, last)
            stream.write(b"\x3b")

        result = pages_root / "batch-{}-{}".format(hexlify(digest[:6]).decode("ascii"), stage.name[7:])
        frames.rename(result)
        try:
            gif.replace(output)
        except OSError:
            result.rename(frames)
            raise
    return result


def write_svg(output, content):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(output.parent), delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        temporary.replace(output)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def archive_digest(archive, size, progress):
    archive.seek(0)
    digest = hashlib.sha256()
    reader = ProgressReader(archive, size, "Calculating checksum", progress)
    for block in iter(lambda: reader.read(READ_SIZE), b""):
        digest.update(block)
    archive.seek(0)
    return digest.digest()


def write_grids(archive, size, output, pages_root, screen, drawable, layouts, peak, ecc, progress,
                frame_ms=DEFAULT_FRAME_MS):
    if size <= peak.capacity:
        single = best_fit(size, drawable, layouts)
        count = math.ceil(size / single.chunk_bytes)
        per_page = count
    else:
        count = (size + peak.chunk_bytes - 1) // peak.chunk_bytes
        per_page = peak.slots

    if count > MAX_TOTAL_CODES:
        raise ValueError("Archive requires more fragments than the transfer format supports.")

    pages = (count + per_page - 1) // per_page
    chunk_size = (size + count - 1) // count
    digest = archive_digest(archive, size, progress)
    def grids():
        for start in range(1, count + 1, per_page):
            if pages == 1:
                layout = single
            else:
                on_page = min(per_page, count - start + 1)
                largest_chunk = min(chunk_size, size - archive.tell())
                layout = best_fit(
                    largest_chunk * on_page, drawable, layouts, fixed_count=on_page
                )
            codes = encode_grid(archive, layout, ecc, digest, start, count, per_page, chunk_size, progress)
            yield codes, layout

    if output.suffix.lower() == ".gif":
        progress.report("Generating a looping GIF with {:,} QR page(s) and {:,} codes.", pages, count, force=True)
        frames = write_gif(output, pages_root, screen, grids(), digest, pages, count, frame_ms, progress)
        print("Wrote {} PNG frames to {}.".format(pages + 2, frames))
        return output, pages, count

    progress.report("Generating {:,} SVG page(s) with {:,} QR code(s).", pages, count, force=True)
    if pages == 1:
        codes, layout = next(grids())
        write_svg(output, svg_grid(codes, screen, layout))
        return output, pages, count

    if pages_root.is_symlink():
        raise ValueError("The page output directory is a symbolic link: {}".format(pages_root))
    pages_root.mkdir(exist_ok=True)
    digits = max(3, len(str(pages)))
    with tempfile.TemporaryDirectory(prefix=".build-", dir=str(pages_root)) as tmp:
        work = Path(tmp) / "images"
        work.mkdir()
        for page, (codes, layout) in enumerate(grids(), 1):
            name = "page-{:0{}}-of-{:0{}}.svg".format(page, digits, pages, digits)
            write_svg(work / name, svg_grid(codes, screen, layout))
            progress.report(
                "Generated SVG page {:,}/{:,}.", page, pages, force=(page == 1 or page == pages)
            )
        result = pages_root / "batch-{}-{}".format(hexlify(digest[:6]).decode("ascii"), Path(tmp).name[7:])
        work.rename(result)
    return result, pages, count


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    # path 是输入文件或目录。目录会递归扫描并保留相对路径。省略时扫描当前目录。
    parser.add_argument("path", nargs="?", type=Path, default=Path("."),
                        help="Input file or directory to scan recursively (default current directory)")

    # -o 指定输出路径。.gif 生成循环动画和逐帧 PNG，.svg 生成静态二维码页。
    parser.add_argument("-o", "--output", type=Path, default=Path("qr-screen.gif"),
                        help="Output path ending in .gif (with per-frame PNGs) or .svg (default %(default)s)")

    # --frame-ms 是 GIF 每个数据页的停留时间，单位毫秒。首尾标记页使用固定时长。
    parser.add_argument("--frame-ms", type=int, default=DEFAULT_FRAME_MS,
                        help="GIF data-page display time in ms, 20 to 655350 (default %(default)s ms)")

    # --screen 是实际用于显示二维码的区域，按宽x高填写像素数，例如 1920x1080。
    parser.add_argument("--screen", type=screen_size, default=(2560, 1440),
                        help="Actual display area in pixels as WIDTHxHEIGHT (default 2560x1440)")

    # --module-pixels 是每个二维码小方格的最小像素边长。例如 4 表示至少 4×4 像素。
    parser.add_argument("--module-pixels", type=int, default=3,
                        help="Minimum side of each QR square in pixels, e.g. 4 for at least 4x4 (default %(default)s)")

    # --columns 限制每页最多多少列，例如 4 列。实际列数还取决于显示面积和码的尺寸。
    parser.add_argument("--columns", type=int, default=MAX_PAGE_CODES,
                        help="Maximum QR columns per page, e.g. 4 (default %(default)s, subject to screen fit)")

    # --rows 限制每页最多多少行，例如 2 行。实际行数还取决于显示面积和码的尺寸。
    parser.add_argument("--rows", type=int, default=MAX_PAGE_CODES,
                        help="Maximum QR rows per page, e.g. 2 (default %(default)s, subject to screen fit)")

    # --ecc 选择纠错等级。Q 的纠错冗余比 M 多，同版本下能装的数据更少。
    parser.add_argument("--ecc", choices=tuple(ERROR_LEVELS), default="M",
                        help="QR error correction level. Q adds redundancy and reduces payload (default %(default)s)")

    # --max-version 限制二维码版本上限，范围 1–40。版本越高，二维码的方格越多。
    parser.add_argument("--max-version", type=int, default=40,
                        help="Maximum QR version from 1 to 40. Higher versions have more squares (default %(default)s)")

    # --capacity 只计算当前参数下的最大单屏有效载荷，不读取输入，也不生成二维码。
    parser.add_argument("--capacity", action="store_true",
                        help="Show maximum payload bytes per screen and the corresponding QR layout, then exit")
    args = parser.parse_args()
    if min(args.columns, args.rows, args.module_pixels) < 1:
        parser.error("Column, row and module pixel limits must be positive.")
    if not 1 <= args.max_version <= 40:
        parser.error("QR version must be between 1 and 40.")

    drawable = usable_screen(args.screen)
    ecc = ERROR_LEVELS[args.ecc]
    layouts = list(possible_layouts(
        drawable, args.module_pixels, args.columns, args.rows, args.max_version, ecc
    ))
    if not layouts:
        parser.error("No QR code with room for file data fits with these settings.")
    peak = max(layouts, key=lambda layout: (layout.capacity, -layout.slots))
    if args.capacity:
        print("One-screen capacity: {} bytes ({} QR codes, version {}, up to {} columns x {} rows)."
              .format(peak.capacity, peak.slots, peak.version, peak.columns, peak.rows))
        return
    if args.output.suffix.lower() not in (".gif", ".svg"):
        parser.error("The output path must end in .gif or .svg.")
    if not 20 <= args.frame_ms <= 655350:
        parser.error("GIF frame duration must be between 20 and 655350 ms.")

    try:
        source = args.path.resolve()
        if not (source.is_file() or source.is_dir()):
            raise ValueError("The input path must be a file or directory.")
        output = args.output.parent.resolve() / args.output.name
        if output == source:
            raise ValueError("Choose an output file different from the input path.")
        pages_root = output.with_name(output.stem + "-pages")
        if pages_root == source or pages_root in source.parents:
            raise ValueError("Choose an output name whose page directory is outside the input path.")
        progress = Progress()
        progress.report("Scanning input and compressing text files.", force=True)
        with tempfile.TemporaryFile() as archive:
            included, placeholders, folders = pack_files(source, output, pages_root, archive, progress)
            size = archive.tell()
            progress.report(
                "Packed {:,} text file(s), {:,} placeholder(s) and {:,} subdirectory(s) into {:,} bytes. "
                "Calculating checksum.",
                included, placeholders, folders, size, force=True,
            )
            result, pages, count = write_grids(
                archive, size, output, pages_root, args.screen, drawable, layouts, peak, ecc, progress, args.frame_ms
            )
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, "Error: {}\n".format(error))

    print("Packed {} text file(s) and {} subdirectory(s). Created {} same-name placeholder(s).".format(
        included, folders, placeholders
    ))
    print("Compressed archive: {} bytes. One-screen limit: {} bytes.".format(size, peak.capacity))
    print("Wrote {} page(s) with {} QR code(s) to {}.".format(pages, count, result))
    if output.suffix.lower() == ".gif":
        loop_ms = 2 * MARKER_MS + pages * ((args.frame_ms + 9) // 10) * 10
        print("GIF loop: {:.2f} seconds, including START and END markers.".format(loop_ms / 1000))


if __name__ == "__main__":
    main()

