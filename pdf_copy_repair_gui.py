"""Windows interface for offline PDF text mapping repair."""

import ctypes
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


def run_repair(source, output, first, last, recheck, notify, expected=(),
               progress=lambda value, message: None, reference_fonts=()):
    from repair_pdf_copy import repair

    return repair(source, output, first, last, 0.79, re.compile("."), expected,
                  recheck=recheck, notify=notify, progress=progress, reference_fonts=reference_fonts)


def available_output(source):
    base = source.with_name(f"{source.stem}-复制修复.pdf")
    destination = base
    suffix = 2
    while destination.exists():
        destination = base.with_stem(f"{base.stem}-{suffix}")
        suffix += 1
    return destination


def configure_taskbar(root):
    """Give the Windows shell a stable identity and a persistent relaunch path."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    from ctypes import wintypes
    from uuid import UUID

    class PropertyKey(ctypes.Structure):
        _fields_ = [("format_id", ctypes.c_ubyte * 16), ("property_id", wintypes.DWORD)]

    class StringValue(ctypes.Structure):
        _fields_ = [("type", wintypes.WORD), ("reserved", wintypes.WORD * 3),
                    ("text", wintypes.LPWSTR), ("padding", ctypes.c_void_p)]

    app_id = "VCStock.PdfCopyRepair"
    root.update_idletasks()
    ancestor = ctypes.windll.user32.GetAncestor
    ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
    ancestor.restype = wintypes.HWND
    hwnd = ancestor(root.winfo_id(), 2)
    store = ctypes.c_void_p()
    guid = ctypes.c_ubyte * 16
    interface = guid.from_buffer_copy(UUID("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99").bytes_le)
    get_store = ctypes.windll.shell32.SHGetPropertyStoreForWindow
    get_store.argtypes = [wintypes.HWND, ctypes.POINTER(guid), ctypes.POINTER(ctypes.c_void_p)]
    if get_store(hwnd, ctypes.byref(interface), ctypes.byref(store)) != 0:
        return
    methods = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    set_value = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p,
                                  ctypes.POINTER(PropertyKey), ctypes.POINTER(StringValue))(methods[6])
    release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(methods[2])
    format_id = guid.from_buffer_copy(UUID("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3").bytes_le)
    try:
        for identifier, text in [(2, f'"{sys.executable}"'), (3, f"{sys.executable},0"),
                                 (4, root.title()), (5, app_id)]:
            key = PropertyKey(format_id, identifier)
            value = StringValue(31, (0, 0, 0), text, None)  # VT_LPWSTR
            if set_value(store, ctypes.byref(key), ctypes.byref(value)) != 0:
                break
    finally:
        release(store)


def main(initial_pdf=None):
    root = tk.Tk()
    root.title("PDF 中文复制修复")
    icon = Path(__file__).with_name("pdf_copy_repair.ico")
    if sys.platform == "win32" and icon.is_file():
        root.iconbitmap(default=str(icon))
    root.minsize(660, 300)
    root.option_add("*Font", ("Microsoft YaHei UI", 10))
    panel = ttk.Frame(root, padding=20)
    panel.pack(fill="both", expand=True)
    panel.columnconfigure(1, weight=1)

    source = tk.StringVar()
    output = tk.StringVar()
    pages = tk.StringVar()
    recheck = tk.BooleanVar(value=True)
    percent = tk.DoubleVar(value=0)
    percent_label = tk.StringVar(value="0%")
    status = tk.StringVar(value="请选择一个 PDF 文件。")
    events = queue.Queue()
    automatic_output = None
    reference_fonts = ()

    def load_pdf(path):
        nonlocal automatic_output
        original = Path(path)
        source.set(str(original))
        automatic_output = available_output(original)
        output.set(str(automatic_output))
        status.set("已选择 PDF，可开始修复。")

    def choose_source():
        path = filedialog.askopenfilename(filetypes=[("PDF 文件", "*.pdf")])
        if path:
            load_pdf(path)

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

    def choose_reference_fonts():
        nonlocal reference_fonts
        selected = filedialog.askopenfilenames(
            title="选择与 PDF 内嵌字体对应的 TTF（可选）",
            filetypes=[("TrueType 字体", "*.ttf")], parent=root,
        )
        if selected:
            reference_fonts = tuple(Path(path) for path in selected)
            font_button.configure(text=f"参考字体（{len(reference_fonts)}）")
        elif reference_fonts and messagebox.askyesno(
            "参考字体", "清除已选参考字体？", parent=root
        ):
            reference_fonts = ()
            font_button.configure(text="参考字体…")

    font_button = ttk.Button(panel, text="参考字体…", command=choose_reference_fonts)
    font_button.grid(row=3, column=2, sticky="e", pady=5)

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
        nonlocal automatic_output
        raw_source, raw_output = source.get().strip(), output.get().strip()
        src, dst = Path(raw_source), Path(raw_output)
        page_spec = pages.get().strip()
        match = re.fullmatch(r"([1-9]\d*)(?:\s*-\s*([1-9]\d*))?", page_spec)
        if (not raw_source or not raw_output or not src.is_file()
                or dst.suffix.lower() != ".pdf" or (page_spec and not match)):
            messagebox.showerror("请检查输入", "请选择原始 PDF、输出 PDF，并填写有效页码。", parent=root)
            return
        first, last = (int(match[1]), int(match[2] or match[1])) if match else (1, None)
        if dst == automatic_output and dst.exists():
            dst = available_output(src)
            automatic_output = dst
            output.set(str(dst))
        inspect_existing = recheck.get()
        selected_fonts = reference_fonts

        def worker():
            try:
                result = run_repair(src, dst, first, last, inspect_existing,
                                    lambda event: events.put(("status", event)),
                                    progress=lambda value, message:
                                    events.put(("progress", (value, message))),
                                    reference_fonts=selected_fonts)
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
    if initial_pdf:
        path = Path(initial_pdf)
        if path.is_file() and path.suffix.lower() == ".pdf":
            load_pdf(path)
        else:
            status.set("无法打开传入的文件，请选择一个 PDF。")
    configure_taskbar(root)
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
        main(sys.argv[1] if len(sys.argv) == 2 else None)
