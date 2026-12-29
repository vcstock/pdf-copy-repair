# PDF 中文复制修复

[**直接下载 Windows EXE v9（64 位）**](https://github.com/vcstock/pdf-copy-repair/releases/download/v9/PDF-Copy-Repair-v9.exe)

Windows 离线工具，尝试恢复 PDF 中复制后显示为方格、乱码或错字的中文。程序使用本地 OCR 推断字符，修复支持的字体的 Unicode 映射，并逐页校验修复前后的渲染像素。输出为独立 PDF。

## 用 Python 运行

在 Windows 上使用 Python 3.11（64 位，带 Tkinter）。首次安装依赖需要联网，PDF 修复在本机完成。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe pdf_copy_repair_gui.py
```

选择 PDF 和输出位置，点击「开始修复」。默认处理全部页面。页码可填 `1-2` 或单页页码，指定范围时仅输出这些页。重复处理同一个 PDF 时，默认输出文件会自动加编号。遇到已有映射导致的错字，可以勾选「检查复制出来的错字和乱码」。

Windows EXE 可以接收一个 PDF 文件路径，例如把文件拖到 EXE 图标上。要固定到任务栏，请将 EXE 放在固定位置，打开后右键任务栏图标，选择「固定到任务栏」。

遇到复制后出现私用区方格的 PDF，工具会按行识别。Windows 上会自动匹配本机已安装的字体，包括 TTF 和 TTC 字体。也可将参考字体放入 `%LOCALAPPDATA%/PDFCopyRepair/fonts`，程序会自动读取该目录。修复前会逐字比对轮廓。需要临时使用某个字体时，可以点击「参考字体」选择原始 TTF，或在命令行传入 `--reference-font 字体.ttf`。

也可以通过命令行调用：

```powershell
.\.venv\Scripts\python.exe repair_pdf_copy.py input.pdf fixed.pdf --pages 1-2 --min-score 0.79 --recheck
```

支持使用 Identity-H 编码及恒等字形映射的部分 TrueType 复合字体，也支持缺少 ToUnicode 映射、使用自定义单字节编码的部分 Type 1C（CFF）嵌入字体。复杂映射、扫描件和转曲文字可能无法处理。OCR 推断的文字可能有误，复制重要内容后应核对。

[**经济管理文库-研究报告 · 企业管理 · 论文资料**](https://hy.chnmc.com/)
