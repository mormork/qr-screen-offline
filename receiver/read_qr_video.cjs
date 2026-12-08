#!/usr/bin/env node
"use strict";

const {spawn} = require("node:child_process");
const {createHash} = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const zxing = require("./zxing/reader/index.js");

const ffmpeg = process.env.QR_FFMPEG || "ffmpeg";
const decodeOptions = {formats: ["QRCode"], tryHarder: true, tryInvert: false, maxNumberOfSymbols: 255};
const maxEdge = 2880;

function startFfmpeg(args) {
  const command = spawn(ffmpeg, ["-nostdin", "-hide_banner", "-loglevel", "error", ...args],
    {stdio: ["ignore", "pipe", "pipe"], windowsHide: true});
  let stderr = "";
  command.stderr.setEncoding("utf8");
  command.stderr.on("data", text => { stderr = (stderr + text).slice(-12000); });
  const done = new Promise(resolve => {
    command.once("error", error => resolve({error}));
    command.once("close", code => resolve({code, stderr}));
  });
  return {command, done};
}

function checkFfmpeg(result) {
  if (result.error) {
    if (result.error.code === "ENOENT") throw new Error("FFmpeg was not found. Put it on PATH or set QR_FFMPEG.");
    throw result.error;
  }
  if (result.code !== 0) throw new Error(result.stderr.trim() || "FFmpeg exited with code " + result.code);
}

async function* pgmFrames(stream) {
  let header = "", newlineCount = 0, frame = null, offset = 0, number = 0;
  for await (const chunk of stream) {
    let cursor = 0;
    while (cursor < chunk.length) {
      if (frame === null) {
        const byte = chunk[cursor++];
        header += String.fromCharCode(byte);
        if (header.length > 64) throw new Error("Invalid PGM video frame header.");
        if (byte !== 10 || ++newlineCount < 3) continue;
        const match = /^P5\n(\d+) (\d+)\n255\n$/.exec(header);
        if (!match) throw new Error("Invalid PGM video frame header.");
        const width = Number(match[1]), height = Number(match[2]);
        if (width < 1 || height < 1 || Math.max(width, height) > maxEdge) {
          throw new Error("Invalid video frame dimensions.");
        }
        const pixels = Buffer.allocUnsafe(header.length + width * height);
        pixels.write(header, "ascii");
        frame = {bytes: pixels, width, height, pixelsStart: header.length, number};
        offset = header.length;
        header = "";
        newlineCount = 0;
      }
      const size = Math.min(chunk.length - cursor, frame.bytes.length - offset);
      chunk.copy(frame.bytes, offset, cursor, cursor + size);
      offset += size;
      cursor += size;
      if (offset === frame.bytes.length) {
        yield frame;
        number++;
        frame = null;
      }
    }
  }
  if (frame !== null || header) throw new Error("The video frame stream ended partway through a frame.");
}

function parseResult(barcode) {
  const bytes = Buffer.from(barcode.bytes);
  const magic = bytes.toString("ascii", 0, 4);
  const hash = bytes.subarray(4, 36).toString("hex");
  if (magic === "QRM1" && bytes.length === 45) {
    const kind = bytes[36], pages = bytes.readUInt32BE(37), total = bytes.readUInt32BE(41);
    return (kind === 1 || kind === 2) && pages > 0 && pages <= total
      ? {hash, kind, pages, total}
      : null;
  }

  let index, total, perPage, offset;
  if (magic === "QRF2" && bytes.length > 45) {
    index = bytes.readUInt32BE(36);
    total = bytes.readUInt32BE(40);
    perPage = bytes[44];
    offset = 45;
  } else if (magic === "QRF1" && bytes.length > 38) {
    index = bytes[36];
    total = perPage = bytes[37];
    offset = 38;
  } else {
    return null;
  }
  if (index < 1 || index > total || perPage < 1 || perPage > total) return null;
  const quality = Number(JSON.parse(barcode.extra || "{}").UEC) || 0;
  return {
    hash, index, total, perPage, pages: Math.ceil(total / perPage),
    page: Math.floor((index - 1) / perPage) + 1, payload: bytes.subarray(offset), quality,
  };
}

function rememberFrame(batch, number, symbols) {
  const pagesInFrame = new Map();
  for (const symbol of symbols) {
    const chunk = parseResult(symbol);
    if (!chunk) continue;
    if (batch.hash === null) {
      batch.hash = chunk.hash;
      batch.total = chunk.total;
      batch.pages = chunk.pages;
    }
    if (batch.hash !== chunk.hash || batch.total !== chunk.total || batch.pages !== chunk.pages) continue;
    if (chunk.kind) {
      batch.markers.set(number, chunk.kind);
      continue;
    }
    if (batch.perPage !== null && batch.perPage !== chunk.perPage) continue;
    batch.perPage = chunk.perPage;
    const previous = batch.fragments.get(chunk.index);
    if (previous && !previous.equals(chunk.payload)) {
      throw new Error("Conflicting data for QR fragment " + chunk.index + ".");
    }
    batch.fragments.set(chunk.index, chunk.payload);
    if (!pagesInFrame.has(chunk.page)) pagesInFrame.set(chunk.page, new Map());
    pagesInFrame.get(chunk.page).set(chunk.index, chunk.quality);
  }

  for (const [page, codes] of pagesInFrame) {
    const quality = [...codes.values()].reduce((total, value) => total + value, 0);
    const previous = batch.bestFrames.get(page);
    if (!previous || codes.size > previous.count || (codes.size === previous.count && quality > previous.quality)) {
      batch.bestFrames.set(page, {number, count: codes.size, quality});
    }
  }
}

function cropPgm(frame, x, y, width, height) {
  const header = Buffer.from("P5\n" + width + " " + height + "\n255\n", "ascii");
  const result = Buffer.allocUnsafe(header.length + width * height);
  header.copy(result);
  for (let row = 0; row < height; row++) {
    const start = frame.pixelsStart + (y + row) * frame.width + x;
    frame.bytes.copy(result, header.length + row * width, start, start + width);
  }
  return result;
}

async function scan(video, batch, tiled) {
  const scale = "scale=w='min(iw," + maxEdge + ")':h='min(ih," + maxEdge +
    ")':force_original_aspect_ratio=decrease";
  const input = path.extname(video).toLowerCase() === ".gif" ? ["-ignore_loop", "1", "-i", video] : ["-i", video];
  const {command, done} = startFfmpeg([...input, "-map", "0:v:0", "-vf", scale,
    "-vsync", "0", "-pix_fmt", "gray", "-c:v", "pgm", "-f", "image2pipe", "pipe:1"]);
  let frames = 0, lastProgress = Date.now();
  try {
    for await (const frame of pgmFrames(command.stdout)) {
      let symbols;
      if (tiled) {
        const width = Math.ceil(frame.width * .65), height = Math.ceil(frame.height * .65);
        symbols = [];
        for (const x of [0, frame.width - width]) {
          for (const y of [0, frame.height - height]) {
            symbols.push(...await zxing.readBarcodes(cropPgm(frame, x, y, width, height), decodeOptions));
          }
        }
      } else {
        symbols = await zxing.readBarcodes(frame.bytes, decodeOptions);
      }
      rememberFrame(batch, frame.number, symbols);
      frames++;
      const now = Date.now();
      if (now - lastProgress >= 5000) {
        console.error("Read " + frames + " video frames. Recovered " +
          batch.fragments.size + (batch.total ? "/" + batch.total : "") + " QR fragments.");
        lastProgress = now;
      }
    }
  } catch (error) {
    command.kill();
    await done;
    throw error;
  }
  checkFfmpeg(await done);
  return frames;
}

function missingPages(batch) {
  if (!batch.perPage) return "no data pages detected";
  const counts = new Map();
  for (const index of batch.fragments.keys()) {
    const page = Math.floor((index - 1) / batch.perPage) + 1;
    counts.set(page, (counts.get(page) || 0) + 1);
  }
  const gaps = [];
  for (let page = 1; page <= batch.pages && gaps.length < 12; page++) {
    const expected = Math.min(batch.perPage, batch.total - (page - 1) * batch.perPage);
    if (counts.get(page) !== expected) gaps.push(page);
  }
  return gaps.join(", ") + (gaps.length === 12 ? " ..." : "");
}

async function saveFrames(video, batch, folder) {
  const frames = [...new Set([...batch.bestFrames.values()].map(value => value.number))].sort((a, b) => a - b);
  const filter = path.join(folder, "select-frames.txt");
  fs.writeFileSync(filter, "select=" + frames.map(number => "eq(n\\," + number + ")").join("+"));
  const input = path.extname(video).toLowerCase() === ".gif" ? ["-ignore_loop", "1", "-i", video] : ["-i", video];
  const {command, done} = startFfmpeg([...input, "-map", "0:v:0", "-filter_script:v", filter,
    "-vsync", "0", "-q:v", "2", path.join(folder, "frame-%06d.jpg")]);
  command.stdout.resume();
  checkFfmpeg(await done);
  fs.unlinkSync(filter);
  const sourceFrames = new Map(frames.map((frame, index) => [
    frame, path.join(folder, "frame-" + String(index + 1).padStart(6, "0") + ".jpg"),
  ]));
  for (const [page, frame] of batch.bestFrames.entries()) {
    const width = Math.max(3, String(batch.pages).length);
    fs.copyFileSync(sourceFrames.get(frame.number), path.join(folder, "page-" + String(page).padStart(width, "0") + ".jpg"));
  }
  for (const selected of sourceFrames.values()) fs.unlinkSync(selected);
}

function markerRuns(batch) {
  const runs = [];
  for (const [number, kind] of [...batch.markers.entries()].sort((a, b) => a[0] - b[0])) {
    const latest = runs[runs.length - 1];
    if (latest && latest.kind === kind && number - latest.last <= 2) {
      latest.last = number;
    } else {
      runs.push({kind, first: number, last: number});
    }
  }
  return runs;
}

async function main() {
  if (process.argv.length < 3 || process.argv.length > 4 || process.argv[2] === "--help") {
    console.log("Usage: node receiver/read_qr_video.cjs recording.MOV [output-directory]");
    process.exitCode = process.argv[2] === "--help" ? 0 : 2;
    return;
  }
  const video = path.resolve(process.argv[2]);
  if (!fs.statSync(video).isFile()) throw new Error("The input must be a video file.");
  const output = path.resolve(process.argv[3] || path.join(path.dirname(video), path.parse(video).name + "-decoded"));
  if (fs.existsSync(output)) throw new Error("Choose a new output directory: " + output);
  const html = fs.readFileSync(path.join(__dirname, "..", "receive_qr_screen.html"), "utf8");
  const binary = /<script id="decoder-wasm" type="application\/octet-stream">([^<]+)<\/script>/.exec(html);
  if (!binary) throw new Error("Cannot find the bundled offline QR decoder.");
  const wasmBinary = Buffer.from(binary[1].trim(), "base64");
  if (createHash("sha256").update(wasmBinary).digest("hex") !== zxing.ZXING_WASM_SHA256) {
    throw new Error("The QR decoder and WebAssembly binary do not match.");
  }
  await zxing.prepareZXingModule({overrides: {wasmBinary}, fireImmediately: true});

  const batch = {hash: null, total: 0, pages: 0, perPage: null,
    fragments: new Map(), bestFrames: new Map(), markers: new Map()};
  console.error("Scanning the decoded video frames.");
  const scannedFrames = await scan(video, batch, false);
  if (!batch.total || batch.fragments.size !== batch.total) {
    console.error("Retrying the video with overlapping crops.");
    await scan(video, batch, true);
  }
  if (!batch.total || batch.fragments.size !== batch.total) {
    throw new Error("Only " + batch.fragments.size + "/" + batch.total + " fragments recovered. Missing pages: " + missingPages(batch) + ".");
  }
  const chunks = [];
  for (let index = 1; index <= batch.total; index++) chunks.push(batch.fragments.get(index));
  const hash = createHash("sha256");
  for (const chunk of chunks) hash.update(chunk);
  if (hash.digest("hex") !== batch.hash) throw new Error("Archive SHA-256 verification failed.");

  const folder = fs.mkdtempSync(path.join(path.dirname(output), ".qr-video-"));
  try {
    const images = path.join(folder, "frames");
    fs.mkdirSync(images);
    const archive = fs.openSync(path.join(folder, "qr-files-" + batch.hash.slice(0, 10) + ".tar.gz"), "wx");
    try {
      for (const chunk of chunks) fs.writeFileSync(archive, chunk);
    } finally {
      fs.closeSync(archive);
    }
    console.error("Saving one original video frame per QR page.");
    await saveFrames(video, batch, images);
    const markers = markerRuns(batch);
    fs.writeFileSync(path.join(folder, "capture.json"), JSON.stringify({
      scannedFrames, pages: batch.pages, fragments: batch.total, sha256: batch.hash,
      markers: markers.map(item => ({
        type: item.kind === 1 ? "START" : "END", firstFrame: item.first + 1, lastFrame: item.last + 1,
      })),
      pageFrames: [...batch.bestFrames.entries()].sort((a, b) => a[0] - b[0]).map(([page, entry]) => ({
        page, frame: entry.number + 1, readableCodes: entry.count,
      })),
    }, null, 2) + "\n");
    if (fs.existsSync(output)) throw new Error("The output directory already exists: " + output);
    fs.renameSync(folder, output);
  } finally {
    if (fs.existsSync(folder)) fs.rmSync(folder, {recursive: true, force: true});
  }

  for (const item of markerRuns(batch)) {
    console.log((item.kind === 1 ? "START" : "END") + " frames " + (item.first + 1) + "-" + (item.last + 1) + ".");
  }
  console.log("Scanned " + scannedFrames + " video frames and verified " + batch.pages + " pages (" +
    batch.total + " QR fragments) with SHA-256.");
  console.log("Archive and selected photos: " + output);
}

main().catch(error => { console.error("Error: " + error.message); process.exitCode = 1; });

