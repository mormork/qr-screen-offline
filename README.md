# Offline File Transfer with QR Codes and a Camera

English | [中文](README.zh.md)

## Background

Suppose you can access a server's desktop over an internal network. The server has Python 3, but it cannot reach the internet or accept removable drives. If you can film the remote desktop as it appears on your screen, how quickly can you transfer its files?

## Example

For a 1 MB (1,000,000-byte) log file, this method can turn the file into a roughly three-second GIF that you can record with a phone.

1. The script packs the file into a `.tar.gz` archive. The compressed archive in this example is 152,693 bytes, or about 153 KB.
2. Each QR code holds 1,407 bytes of compressed data. Dividing 152,693 by 1,407 gives about 108.52, so the archive needs 109 data QR codes. The last code carries the remainder.
3. At 15 codes per page, 109 ÷ 15 ≈ 7.27, so the GIF needs eight data pages. The first seven pages contain 15 codes each, and the last contains four.
4. At 240 milliseconds per page, the eight data pages take 8 × 0.24 = 1.92 seconds. The START and END pages each take 0.60 seconds, so one loop takes 1.92 + 0.60 × 2 = **3.12 seconds**.
5. Two complete loops take about 3.12 × 2 = **6.24 seconds**. The 240-millisecond setting is an estimate. A recording is usable when the receiver can recover all fragments and pass the SHA-256 check.

## What each QR code carries

The sender packs the input file or directory into a `.tar.gz` archive and splits the archive into fragments. Each data QR code carries the following information.

- The SHA-256 digest of the complete `.tar.gz` archive, shared by every fragment in the batch
- The fragment number
- The total number of fragments
- The bytes in the current fragment

## How SHA-256 verification works

A SHA-256 digest acts as a fingerprint for a file. It is always 256 bits, or 32 bytes, regardless of the file's size or format. Changing the file's bytes will almost always change the digest, so a digest comparison can check whether a file changed in transit.

The sender writes the archive's SHA-256 digest into the QR codes. The receiver reassembles the fragments in order, computes SHA-256 over the reconstructed archive, and compares its result with the value in the codes. Once the check passes, the receiver can extract the text files with their original bytes. OCR on a screenshot lacks this byte-level verification step.

SHA-256 is a deterministic, many-to-one mapping from variable-length byte strings to 256-bit values. There are infinitely many possible inputs and only $2^{256}$ possible outputs, so different inputs can in theory produce the same digest. This is called a **hash collision**.

## Method

Generate QR codes on the internal network and reconstruct the files on the receiving computer.

**Deploy the scripts → Generate the GIF → Record the screen → Decode and extract**

### 1. Generate QR codes on the internal network

The sender only needs Python 3 and the two Python files in `sender`. Python 3.5.4 and 3.6.8 have been tested. Run these commands from the root of the downloaded or extracted tool package. Replace the input path with your file or directory and set `--screen` to the resolution of the area displaying the GIF.

**Linux Bash**

```bash
cd "$HOME/qr-screen-offline"
python3 ./sender/make_qr_screen.py '/srv/data/export' --screen 2560x1440 --frame-ms 240 -o "$HOME/transfer.gif"
```

**Windows PowerShell**

```powershell
Set-Location -LiteralPath "$env:USERPROFILE\qr-screen-offline"
py -3 .\sender\make_qr_screen.py 'C:\Data\Export Files' --screen 2560x1440 --frame-ms 240 -o "$env:USERPROFILE\transfer.gif"
```

The script generates the looping `transfer.gif` and saves its individual frames as PNGs under the adjacent `transfer-pages` directory. Use those images to recapture pages that were too blurry in the video.

### 2. Record the screen

Play the GIF fullscreen and keep the entire QR page, including the white margins, in the camera frame. Record two complete loops in your phone's regular video mode and keep the original MOV or MP4. If the receiver reports missing pages, display and recapture the corresponding PNGs from the same batch.

### 3. Reconstruct the files on the receiving computer

**Use the script**

Install Node.js and FFmpeg on the receiving computer. Run the receiver from the tool package root and replace the recording path with your own. The script creates `received`, which contains the verified `qr-files-*.tar.gz` archive, selected page images, and `capture.json`.

```bash
node ./receiver/read_qr_video.cjs '/path/to/recording.MOV' ./received
```

```powershell
node .\receiver\read_qr_video.cjs 'C:\Data\recording.MOV' '.\received'
```

Extract the archive from the output directory. Replace the example archive name with the one the receiver created.

**Linux Bash**

```bash
mkdir -p ./received/restored
tar -xzf ./received/qr-files-ARCHIVE.tar.gz -C ./received/restored
```

**Windows PowerShell**

```powershell
New-Item -ItemType Directory -Path '.\received\restored' | Out-Null
tar.exe -xzf '.\received\qr-files-ARCHIVE.tar.gz' -C '.\received\restored'
```

For still photos, open `receive_qr_screen.html` in Chrome or Edge and select the QR page photos from the same batch. The browser decodes them locally and offers the archive for download once verification passes.

**Use an AI agent on the receiving side**

Give the recording to an AI agent on the internet-connected receiving side. Ask it to run `receiver/read_qr_video.cjs`, combine valid fragments found across the loops by fragment number, and extract the archive after the full SHA-256 check passes.

## Practical tips

The sender accepts a file or directory. For directories, it scans recursively and retains relative paths and empty directories. It detects text by content and supports ASCII, UTF-8, and UTF-16 or UTF-32 with a BOM. For each non-text file, it creates a same-name JSON text placeholder at the original relative path that records the filename, relative path, size in bytes, and UTC modification time. Filter out large files you do not need before generating the GIF.

Set the phone to 4K at 60 fps when recording.

Blurred QR codes are a common cause of incomplete recovery. Ask the AI agent to identify the pages you need to recapture.
