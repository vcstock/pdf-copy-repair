# PDF 中文复制修复

[**直接下载 Windows EXE v4（64 位）**](https://github.com/vcstock/pdf-copy-repair/releases/download/v4/PDF-Copy-Repair-v4.exe)

Windows 离线工具，尝试恢复 PDF 中复制后显示为方格、乱码或错字的中文。程序使用本地 OCR 推断字符，修复支持的字体的 Unicode 映射，并逐页校验修复前后的渲染像素。输出为独立 PDF。

## 用 Python 运行

在 Windows 上使用 Python 3.11（64 位，带 Tkinter）。首次安装依赖需要联网，PDF 修复在本机完成。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe pdf_copy_repair_gui.py
```

选择 PDF 和输出位置，点击「开始修复」。页码可填 `1-2` 或单页页码，指定范围时仅输出这些页，留空处理整份文件。遇到已有映射导致的错字，可以勾选「检查复制出来的错字和乱码」。

也可以通过命令行调用：

```powershell
.\.venv\Scripts\python.exe repair_pdf_copy.py input.pdf fixed.pdf --pages 1-2 --min-score 0.79 --recheck
```

当前支持使用 Identity-H 编码及恒等字形映射的部分 TrueType 复合字体。复杂映射、扫描件和转曲文字可能无法处理。OCR 推断的文字可能有误，复制重要内容后应核对。

[**经济管理文库-研究报告 · 企业管理 · 论文资料**](https://hy.chnmc.com/)
