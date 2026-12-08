# 基于屏摄二维码的离线文件传输

[English](README.md) | 中文

## 背景

如果你拥有一个远程服务器的远程桌面访问权限（通过内部网络），但是这个远程服务器无法连接外部网络、无法插入外部磁盘。你可以对这个服务器显示器进行屏摄，并且这个服务器拥有python3的环境，如何快速的把这个服务器中的内容导出？

## 效果

以一个 1 MB（1,000,000 字节）的日志文件为例，经过这个方法可以把这些信息压缩成一个三秒的GIF，通过屏摄即可导出这些信息。

1. 脚本先把文件打包并压缩为 `.tar.gz`。这个例子的压缩包大小为 152,693 字节，约 153 KB。
2. 每个二维码可承载 1,407 字节的压缩数据。152,693 ÷ 1,407 ≈ 108.52，最后一个码放剩余数据，向上取整得到 109 个数据二维码。
3. 每页放 15 个码。109 ÷ 15 ≈ 7.27，向上取整得到 8 个数据页。前 7 页各放 15 个码，最后一页放剩下的 4 个。
4. 按每个数据页播放 240 毫秒估算，8 个数据页共需 8 × 0.24 = 1.92 秒。START 和 END 标记页各播放 0.60 秒，单轮总时长为 1.92 + 0.60 × 2 = **3.12 秒**；
5. 如果拍摄时录完整两轮，GIF 的播放时间约为 3.12 × 2 = **6.24 秒**。240 毫秒是估算用的拍摄设置，实际速度以录像能收齐数据并通过 SHA-256 校验为准。

## 二维码中保存的数据内容

脚本将输入文件或目录打包成 `.tar.gz`，再把压缩包拆成若干片段。每个数据二维码包含以下信息。

- 整个 `.tar.gz` 的 SHA-256（同一批次的所有片段共用这一值）
- 片段编号
- 片段总数
- 当前片段数据

## SHA-256 验证是什么？

SHA-256相当于文件的指纹，这个“指纹”的长度始终是256位，也就是32字节。

任何一个文件都可以获得一串SHA-256，文件可以是任意的大小、任意的格式。字节发生变化时，SHA-256 几乎总会变化，因此可以用它来检查文件在传输中是否发生变化。

生成二维码时，发送端将压缩包的 SHA-256 写入二维码。接收端按编号拼接片段，对重建的压缩包重新计算 SHA-256，并与二维码中的值比对。校验通过后即可解包，取回按原始字节保存的文本文件。直接对截图做 OCR 时，没有这一步字节级校验。

从文件到SHA-256的过程是一个从可变长度字节串到固定长度256位的二进制串的确定性的、多对一的映射。理论上存在不同的文件经过这个映射产生相同SHA-256的可能性，这个现象叫**哈希碰撞**。因为文件有无限种可能性，而输出只有$2^{256}$种。

## 方法

从内网生成二维码，在可联网的接收端还原文件。

**部署脚本 → 生成 GIF → 拍摄 → 解码与解包**

### 1. 在内网生成二维码

发送端只需要 Python 3 和 `sender` 里的两个 Python 文件。已验证 Python 3.5.4 和 3.6.8。以下命令从下载或解压后的工具包根目录运行。把输入路径换成实际文件或目录，把 `--screen` 换成屏幕实际显示 GIF 的分辨率。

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

生成的 `transfer.gif` 用于循环播放。脚本还会在输出文件同级的 `transfer-pages` 目录下保存本批次的逐帧 PNG，可以用于补拍视频中没有拍清楚的部分。

### 2. 拍摄

全屏播放 GIF，让整页二维码及白边都进入取景框。用手机普通视频模式录完两轮，并保留原始 MOV 或 MP4。若接收端报告缺页，可打开同一批次的对应 PNG 单独补拍。

### 3. 在接收端还原

**用脚本**

在安装了 Node.js 和 FFmpeg 的电脑上，从工具包根目录运行接收脚本。把录像路径替换为实际路径。`received` 由脚本创建，包含校验通过的 `qr-files-*.tar.gz`、选出的页面截图及 `capture.json`。

```bash
node ./receiver/read_qr_video.cjs '/path/to/recording.MOV' ./received
```

```powershell
node .\receiver\read_qr_video.cjs 'C:\Data\recording.MOV' '.\received'
```

在输出目录中找到压缩包，按系统解压。将示例中的文件名替换为实际文件名。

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

也可以用 Chrome 或 Edge 打开 `receive_qr_screen.html`，选择同一批次的静态二维码照片。浏览器会在本地解码，并在校验通过后提供压缩包下载。

**用外网 AI agent**

或者直接交给AI agent。

请它运行 `receiver/read_qr_video.cjs`，按片段编号合并各轮录像里的有效数据，验证整包 SHA-256 后再解包。

## 具体实施建议

脚本接受文件或目录作为输入。目录输入时会递归扫描，保留相对路径和空目录。脚本按内容识别文本，支持 ASCII、UTF-8 和带 BOM 的 UTF-16、UTF-32。非文本文件会在原相对路径下生成同名的 JSON 文本占位，记录文件名、相对路径、字节数和 UTC 修改时间。转换前可以先筛掉不需要的大文件。

拍摄时一定要调整到4k 60fps！

解包最常见的问题是某几个二维码模糊，可以让AI agent指出哪几个二维码需要补拍。
