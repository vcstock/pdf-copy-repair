"""Windows interface for offline PDF text mapping repair."""

import queue
import re
import sys
import threading
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk


AD_TEXT = "经济管理文库-研究报告 · 企业管理 · 论文资料"
AD_URL = "https://hy.chnmc.com/"


def run_repair(source, output, first, last, recheck, notify, expected=(), progress=lambda value, message: None):
    from repair_pdf_copy import repair

    return repair(source, output, first, last, 0.79, re.compile("."), expected,
                  recheck=recheck, notify=notify, progress=progress)


def main():
    root = tk.Tk()
    root.title("PDF 中文复制修复")
    root.minsize(660, 300)
    root.option_add("*Font", ("Microsoft YaHei UI", 10))
    panel = ttk.Frame(root, padding=20)
    panel.pack(fill="both", expand=True)
    panel.columnconfigure(1, weight=1)

    source = tk.StringVar()
    output = tk.StringVar()
    pages = tk.StringVar(value="1-2")
    recheck = tk.BooleanVar(value=True)
    percent = tk.DoubleVar(value=0)
    percent_label = tk.StringVar(value="0%")
    status = tk.StringVar(value="请选择一个 PDF 文件。")
    events = queue.Queue()

    def choose_source():
        path = filedialog.askopenfilename(filetypes=[("PDF 文件", "*.pdf")])
        if path:
            source.set(path)
            original = Path(path)
            output.set(str(original.with_name(f"{original.stem}-复制修复.pdf")))

    def choose_output():
        current = Path(output.get())
        path = filedialog.asksaveasfilename(
            defaultextension=".pdf", filetypes=[("PDF 文件", "*.pdf")],
            initialdir=str(current.parent), initialfile=current.name,
        )
        if path:
            output.set(path)

    for row, label, value, choose in [
        (0, "原始 PDF", source, choose_source), (1, "输出 PDF", output, choose_output),
    ]:
        ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w", pady=5)
        ttk.Entry(panel, textvariable=value).grid(row=row, column=1, sticky="ew", padx=10)
        ttk.Button(panel, text="浏览…", command=choose).grid(row=row, column=2)

    ttk.Label(panel, text="页码范围").grid(row=2, column=0, sticky="w", pady=5)
    page_row = ttk.Frame(panel)
    page_row.grid(row=2, column=1, columnspan=2, sticky="w", padx=10)
    ttk.Entry(page_row, textvariable=pages, width=12).pack(side="left")
    ttk.Label(page_row, text="  留空处理整份，指定页码仅输出所选页").pack(side="left")
    ttk.Checkbutton(panel, text="检查复制出来的错字和乱码", variable=recheck).grid(
        row=3, column=1, columnspan=2, sticky="w", padx=10, pady=5
    )

    def poll():
        while not events.empty():
            kind, data = events.get_nowait()
            if kind == "status":
                status.set(data)
                continue
            if kind == "progress":
                value, message = data
                percent.set(value)
                percent_label.set(f"{int(value)}%")
                status.set(message)
                continue
            start.state(["!disabled"])
            if kind == "error":
                status.set("未生成修复文件。")
                messagebox.showerror("修复未完成", data, parent=root)
            else:
                percent.set(100)
                percent_label.set("100%")
                count, recovered, missing, changed = data
                status.set(f"已输出 {count} 页，逐页像素检查通过。更新 {changed} 个字形映射。"
                           f"缺失映射已恢复 {recovered}/{missing} 处。")
            return
        root.after(120, poll)

    def begin():
        raw_source, raw_output = source.get().strip(), output.get().strip()
        src, dst = Path(raw_source), Path(raw_output)
        page_spec = pages.get().strip()
        match = re.fullmatch(r"([1-9]\d*)(?:\s*-\s*([1-9]\d*))?", page_spec)
        if (not raw_source or not raw_output or not src.is_file()
                or dst.suffix.lower() != ".pdf" or (page_spec and not match)):
            messagebox.showerror("请检查输入", "请选择原始 PDF、输出 PDF，并填写有效页码。", parent=root)
            return
        first, last = (int(match[1]), int(match[2] or match[1])) if match else (1, None)
        inspect_existing = recheck.get()

        def worker():
            try:
                result = run_repair(src, dst, first, last, inspect_existing,
                                    lambda event: events.put(("status", event)),
                                    progress=lambda value, message:
                                    events.put(("progress", (value, message))))
            except Exception as error:
                events.put(("error", str(error)))
            else:
                events.put(("done", result))

        start.state(["disabled"])
        percent.set(0)
        percent_label.set("0%")
        status.set("正在准备…")
        threading.Thread(target=worker, daemon=True).start()
        root.after(120, poll)

    start = ttk.Button(panel, text="开始修复", command=begin)
    start.grid(row=4, column=1, sticky="w", padx=10, pady=(10, 6))
    progress = ttk.Progressbar(panel, mode="determinate", maximum=100, variable=percent)
    progress.grid(row=5, column=0, columnspan=2, sticky="ew", pady=5)
    ttk.Label(panel, textvariable=percent_label, width=5, anchor="e").grid(
        row=5, column=2, sticky="e", pady=5
    )
    ttk.Label(panel, textvariable=status, wraplength=600).grid(
        row=6, column=0, columnspan=3, sticky="w", pady=5
    )
    panel.rowconfigure(7, weight=1)
    ttk.Separator(panel).grid(row=8, column=0, columnspan=3, sticky="ew", pady=(12, 5))
    ad = tk.Button(
        panel, text=AD_TEXT, command=lambda: webbrowser.open(AD_URL),
        relief="flat", borderwidth=0, foreground="#14559a", cursor="hand2",
        takefocus=True,
    )
    ad.grid(row=9, column=0, columnspan=3, sticky="w")
    ad.bind("<Return>", lambda event: ad.invoke())
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--smoke-test":
        source, output, report = map(Path, sys.argv[2:])
        try:
            readings = []
            result = run_repair(source, output, 1, 2, True, lambda event: None,
                                [(1, "中国绿色可持续发展之路"), (2, "特别鸣谢")],
                                progress=lambda value, message: readings.append(value))
            if readings != sorted(readings) or readings[0] != 0 or readings[-1] != 99:
                raise RuntimeError("Progress values must advance from 0 to the save phase.")
            if not any(0 < value < 45 for value in readings) or 92 not in readings:
                raise RuntimeError("Missing OCR and rendering progress events.")
            report.write_text(f"{result}; {len(readings)} progress events", encoding="utf-8")
        except Exception:
            import traceback
            report.write_text(traceback.format_exc(), encoding="utf-8")
            raise SystemExit(1)
    else:
        main()
