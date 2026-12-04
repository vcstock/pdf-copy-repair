"""Repair Identity-H TrueType text mappings with local OCR.

Install with: python -m pip install "PyMuPDF>=1.23.16" pikepdf rapidocr_onnxruntime
Example: python scripts/repair_pdf_copy.py input.pdf sample.pdf --pages 1-2 --expect 1:可持续
"""

import argparse
from collections import defaultdict
from io import BytesIO
from math import ceil, isfinite
from pathlib import Path
import re

import fitz
import pikepdf
from PIL import Image, ImageOps
from rapidocr_onnxruntime import RapidOCR


def reference(value):
    match = re.fullmatch(r"(\d+) \d+ R", value.strip())
    return int(match[1]) if match else None


def existing_map(doc, xref):
    kind, value = doc.xref_get_key(xref, "ToUnicode")
    if kind == "null":
        return {}
    if kind != "xref":
        return None
    data = doc.xref_stream(reference(value))
    if re.search(rb"\b(?:beginbfrange|usecmap)\b", data):
        return None
    mapping = {}
    for block in re.findall(rb"beginbfchar(.*?)endbfchar", data, re.S):
        block = re.sub(rb"%[^\r\n]*", b"", block)
        pairs = re.findall(rb"<([0-9a-fA-F]{4})>\s*<([0-9a-fA-F]+)>", block)
        if re.sub(rb"<[0-9a-fA-F]{4}>\s*<[0-9a-fA-F]+>", b"", block).strip():
            return None
        for code, chars in pairs:
            mapping[int(code, 16)] = bytes.fromhex(chars.decode()).decode("utf-16-be")
    return mapping or None


def identity_font(doc, xref):
    if doc.xref_get_key(xref, "Encoding")[1] != "/Identity-H":
        return False
    kind, value = doc.xref_get_key(xref, "DescendantFonts")
    if kind == "xref":
        value = doc.xref_object(reference(value))
    match = re.fullmatch(r"\[\s*(\d+) \d+ R\s*\]", value.strip())
    if not match:
        return False
    descendant = int(match[1])
    return (
        doc.xref_get_key(descendant, "Subtype")[1] == "/CIDFontType2"
        and doc.xref_get_key(descendant, "CIDToGIDMap")[1] in ("/Identity", "null")
    )


def cmap(mapping):
    lines = [
        "/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /Adobe-Identity-UCS def", "/CMapType 2 def",
        "1 begincodespacerange", "<0000> <FFFF>", "endcodespacerange",
    ]
    pairs = sorted(mapping.items())
    for start in range(0, len(pairs), 100):
        batch = pairs[start:start + 100]
        lines.append(f"{len(batch)} beginbfchar")
        for code, chars in batch:
            lines.append(f"<{code:04X}> <{chars.encode('utf-16-be').hex().upper()}>")
        lines.append("endbfchar")
    lines.extend(["endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"])
    return ("\n".join(lines) + "\n").encode("ascii")


def recognize_crop(ocr, pixmap):
    # PP-OCR's convolution needs a minimum width after height normalization.
    model_height = ocr.text_rec.rec_image_shape[1]
    minimum_width = ceil(8 * pixmap.height / model_height)
    if pixmap.width < minimum_width:
        padding = minimum_width - pixmap.width
        image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
        image = ImageOps.expand(image, (padding // 2, 0, padding - padding // 2, 0),
                                fill="white")
        with BytesIO() as buffer:
            image.save(buffer, format="PNG")
            return ocr(buffer.getvalue(), use_det=False, use_cls=False)
    return ocr(pixmap.tobytes("png"), use_det=False, use_cls=False)


def collect_evidence(doc, ocr, minimum, font_pattern, recheck, first, progress):
    maps = {}
    evidence = defaultdict(lambda: defaultdict(set))
    occurrences = defaultdict(list)
    for page in doc:
        label = f"识别原文第 {first + page.number} 页（{page.number + 1}/{len(doc)}）"
        progress(90 * page.number / len(doc), label)
        if page.rotation:
            continue
        fonts = defaultdict(set)
        for xref, _, _, base, *_ in page.get_fonts(full=True):
            fonts[re.sub(r"^[A-Z]{6}\+", "", base)].add(xref)

        spans = page.get_texttrace()
        for index, span in enumerate(spans):
            if index % 5 == 0:
                progress(90 * (page.number + index / len(spans)) / len(doc),
                         f"{label} · 已检查 {index}/{len(spans)} 个文字片段")
            name = span["font"]
            refs = fonts[name]
            if len(refs) != 1 or not font_pattern.search(name):
                continue
            xref = next(iter(refs))
            if xref not in maps:
                maps[xref] = existing_map(doc, xref) if identity_font(doc, xref) else None
            mapping = maps[xref]
            if mapping is None or span["type"] != 0 or span["dir"][0] < 0.999:
                continue
            glyphs = [glyph for _, glyph, _, _ in span["chars"]]
            if not glyphs or any(not 0 < glyph <= 65535 for glyph in glyphs):
                continue
            missing = [glyph for glyph in glyphs if mapping.get(glyph, "\ufffd") == "\ufffd"]
            occurrences[page.number].extend((xref, glyph) for glyph in missing)
            if not missing and not recheck:
                continue

            rect = fitz.Rect(span["bbox"])
            size = span["size"]
            if not isfinite(size) or size <= 0 or not all(map(isfinite, rect)):
                continue
            pad = size * 0.12
            rect += (-pad, -pad, pad, pad)
            scale = min(8, max(2, 56 / size))
            pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect, annots=False)
            if not pixmap.width or not pixmap.height:
                continue
            result, _ = recognize_crop(ocr, pixmap)
            if not result or len(result) != 1:
                continue
            recognized, score = result[0]
            chars = list(recognized.replace(" ", ""))
            if score < minimum or len(chars) != len(glyphs):
                continue
            # Existing Unicode values anchor alignment where they are available.
            if not recheck and any(mapping.get(glyph, "\ufffd") not in ("\ufffd", char)
                   for glyph, char in zip(glyphs, chars)):
                continue
            for glyph, char in zip(glyphs, chars):
                if mapping.get(glyph, "\ufffd") == "\ufffd" or score >= 0.88:
                    evidence[xref, glyph][char].add(tuple(glyphs))
    return maps, evidence, occurrences


def repair(source, output, first, last, minimum, font_pattern, expected,
           recheck=False, notify=lambda message: None, progress=lambda value, message: None):
    if output.exists() or source.resolve() == output.resolve():
        raise ValueError("Choose a new output PDF path.")
    with fitz.open(source) as original, fitz.open(source) as sample:
        last = len(original) if last is None else last
        if not 1 <= first <= last <= len(original):
            raise ValueError("Page range is outside the source PDF.")
        sample.select(list(range(first - 1, last)))
        notify("正在加载本地 OCR 模型…")
        ocr = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=2, print_verbose=False)
        maps, evidence, occurrences = collect_evidence(
            sample, ocr, minimum, font_pattern, recheck, first, progress
        )
        fixed = set()
        updates = {}
        for xref, mapping in maps.items():
            if mapping is None:
                continue
            additions = {}
            for (font, glyph), readings in evidence.items():
                if font != xref or len(readings) != 1:
                    continue
                char, contexts = next(iter(readings.items()))
                old = mapping.get(glyph, "\ufffd")
                if old == "\ufffd" or (recheck and old != char and len(contexts) >= 2):
                    additions[glyph] = char
            if not additions:
                continue
            updates[xref] = cmap(mapping | additions)
            fixed.update((xref, glyph) for glyph in additions)
        if not fixed:
            raise ValueError("No unambiguous mappings recovered for the supported fonts.")

        output.parent.mkdir(parents=True, exist_ok=True)
        progress(90, "正在生成 PDF…")
        buffer = BytesIO()
        with pikepdf.open(source) as pdf:
            for xref, data in updates.items():
                pdf.get_object((xref, 0)).ToUnicode = pdf.make_stream(data)
            if first != 1 or last != len(pdf.pages):
                del pdf.pages[last:]
                del pdf.pages[:first - 1]
            pdf.save(buffer)
        candidate = buffer.getvalue()
        recovered_total = missing_total = 0
        with fitz.open(stream=candidate, filetype="pdf") as reopened:
            for index, page in enumerate(reopened):
                progress(92 + 7 * index / len(reopened),
                         f"校验页面渲染（{index + 1}/{len(reopened)}）…")
                before = original[first - 1 + index].get_pixmap(dpi=144)
                after = page.get_pixmap(dpi=144)
                if (before.width, before.height, before.samples) != (
                    after.width, after.height, after.samples
                ):
                    raise ValueError(f"Rendering differs on source page {first + index}.")
                missing = occurrences[index]
                recovered = sum(pair in fixed for pair in missing)
                recovered_total += recovered
                missing_total += len(missing)
                print(f"Page {first + index}: pixels identical; {recovered}/{len(missing)} "
                      "unmapped glyph occurrences recovered.")
            for page_number, phrase in expected:
                extracted = reopened[page_number - first].get_text()
                if "".join(phrase.split()) not in "".join(extracted.split()):
                    raise ValueError(f"Expected text missing on source page {page_number}: {phrase}")
        progress(99, "正在保存修复后的 PDF…")
        # Exclusive creation prevents replacement if another process creates the path.
        with output.open("xb") as stream:
            stream.write(candidate)
        return last - first + 1, recovered_total, missing_total, len(fixed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pages", default="1-2", help="Source page range, inclusive and 1-based.")
    parser.add_argument("--min-score", type=float, default=0.88)
    parser.add_argument("--font", default=".", help="Regular expression for the PDF font name.")
    parser.add_argument("--recheck", action="store_true", help="Check existing mappings for wrong characters.")
    parser.add_argument("--expect", action="append", default=[], metavar="PAGE:TEXT")
    args = parser.parse_args()
    try:
        first_text, _, last_text = args.pages.partition("-")
        first, last = int(first_text), int(last_text or first_text)
        expected = [(int(page), phrase) for page, phrase in
                    (item.split(":", 1) for item in args.expect)]
        if not 0 <= args.min_score <= 1 or any(
            not first <= page <= last or not phrase.strip() for page, phrase in expected
        ):
            raise ValueError("Invalid score or expected text outside sample range.")
        repair(args.source, args.output, first, last, args.min_score, re.compile(args.font), expected, recheck=args.recheck)
    except (ValueError, OSError, re.error, pikepdf.PdfError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
