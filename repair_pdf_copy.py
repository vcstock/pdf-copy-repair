"""Repair Identity-H TrueType text mappings with local OCR.

Install with: python -m pip install "PyMuPDF>=1.23.16" pikepdf fonttools rapidocr_onnxruntime
Example: python scripts/repair_pdf_copy.py input.pdf sample.pdf --pages 1-2 --expect 1:可持续
"""

import argparse
from collections import defaultdict
from contextlib import ExitStack
from io import BytesIO
from math import ceil, isfinite
from pathlib import Path
import re
from struct import error as StructError
import unicodedata

import fitz
import pikepdf
from PIL import Image, ImageOps
from fontTools.ttLib import TTFont, TTLibError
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
    data = re.sub(rb"%[^\r\n]*", b"", data)
    if re.search(rb"\busecmap\b", data):
        return None
    mapping = {}
    entries = {
        b"bfchar": rb"<([0-9a-fA-F]{4})>\s*<([0-9a-fA-F]+)>",
        b"bfrange": rb"<([0-9a-fA-F]{4})>\s*<([0-9a-fA-F]{4})>\s*(<[^<>]+>|\[[^\[\]]*\])",
    }
    try:
        for section, pattern in entries.items():
            for block in re.findall(b"begin" + section + rb"(.*?)end" + section, data, re.S):
                if re.sub(pattern, b"", block).strip():
                    return None
                for row in re.findall(pattern, block):
                    start = int(row[0], 16)
                    if section == b"bfchar":
                        targets = [bytes.fromhex(row[1].decode("ascii"))]
                    else:
                        count = int(row[1], 16) - start + 1
                        if count <= 0:
                            return None
                        dest = row[2]
                        if dest.startswith(b"["):
                            if re.sub(rb"<[0-9a-fA-F]+>", b"", dest[1:-1]).strip():
                                return None
                            targets = [bytes.fromhex(item.decode("ascii"))
                                       for item in re.findall(rb"<([0-9a-fA-F]+)>", dest)]
                            if len(targets) != count:
                                return None
                        else:
                            target = bytes.fromhex(dest[1:-1].decode("ascii"))
                            first = int.from_bytes(target, "big")
                            targets = [(first + i).to_bytes(len(target), "big") for i in range(count)]
                    for code, chars in enumerate(targets, start):
                        mapping[code] = chars.decode("utf-16-be")
    except (UnicodeError, ValueError, OverflowError):
        return None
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


def digits_or_punctuation(text):
    return bool(text) and all(char.isdecimal() or unicodedata.category(char).startswith("P")
                              for char in text)


def embedded_font_info(doc, xref):
    """Only use unique Unicode assignments from the actual embedded font."""
    _, _, _, data = doc.extract_font(xref)
    if not data:
        return None, {}
    name = None
    try:
        reverse = defaultdict(set)
        with TTFont(BytesIO(data), lazy=True) as font:
            if "name" in font:
                name = font["name"].getDebugName(6)
            if "cmap" not in font:
                return name, {}
            for table in font["cmap"].tables:
                if table.isUnicode():
                    for codepoint, glyph_name in table.cmap.items():
                        glyph = font.getGlyphID(glyph_name)
                        if glyph and codepoint <= 0x10FFFF:
                            reverse[glyph].add(unicodedata.normalize("NFC", chr(codepoint)))
        return name, {glyph: next(iter(chars)) for glyph, chars in reverse.items()
                      if len(chars) == 1 and digits_or_punctuation(next(iter(chars)))}
    except (RuntimeError, ValueError, TTLibError, KeyError, StructError):
        return name, {}


def reference_mappings(doc, xref, references):
    """Accept a reference character only when the original glyph outline matches."""
    data = doc.extract_font(xref)[3]
    if not data or not references:
        return {}
    try:
        with TTFont(BytesIO(data), lazy=True) as subset:
            if "glyf" not in subset or "head" not in subset:
                return {}
            subset_glyphs = subset["glyf"]
            subset_order = subset.getGlyphOrder()
            candidates = defaultdict(set)
            for font, reverse in references:
                if font["head"].unitsPerEm != subset["head"].unitsPerEm:
                    continue
                glyphs = font["glyf"]
                for index, (name, char) in reverse.items():
                    if index >= len(subset_order):
                        continue
                    embedded = subset_glyphs[subset_order[index]]
                    if not embedded.numberOfContours:
                        continue
                    reference = glyphs[name]
                    points, endpoints, flags = embedded.getCoordinates(subset_glyphs)
                    other_points, other_endpoints, other_flags = reference.getCoordinates(glyphs)
                    if points == other_points and endpoints == other_endpoints and flags == other_flags:
                        candidates[index].add(char)
            return {index: next(iter(chars)) for index, chars in candidates.items() if len(chars) == 1}
    except (RuntimeError, ValueError, TTLibError, KeyError, StructError):
        return {}


def load_references(stack, paths):
    references = []
    for path in paths:
        font = stack.enter_context(TTFont(path, lazy=True))
        if "glyf" not in font or "head" not in font:
            raise ValueError(f"Reference font must contain TrueType outlines: {path}")
        by_index = defaultdict(set)
        for code, name in (font.getBestCmap() or {}).items():
            char = unicodedata.normalize("NFC", chr(code))
            if not unknown(char):
                by_index[font.getGlyphID(name)].add((name, char))
        references.append((font, {index: next(iter(chars)) for index, chars in by_index.items()
                                  if len(chars) == 1}))
    return references


def unknown(text):
    return not text.strip() or any(char == "\ufffd" or unicodedata.category(char) in ("Co", "Cc")
                                   for char in text)


def text_lines(span):
    """MuPDF text traces may place an entire paragraph in one span."""
    groups = []
    for character in span["chars"]:
        x, y = character[2]
        if not groups or abs(y - groups[-1][0][2][1]) > 0.2 * span["size"] or (
            x < groups[-1][-1][2][0] - 0.5 * span["size"]
        ):
            groups.append([])
        groups[-1].append(character)
    if len(groups) <= 1:
        yield span
        return
    for group in groups:
        bounds = fitz.Rect(group[0][3])
        for character in group[1:]:
            bounds |= fitz.Rect(character[3])
        yield {**span, "chars": group, "bbox": bounds}


def collect_evidence(doc, ocr, minimum, font_pattern, recheck, first, progress, references):
    maps = {}
    evidence = defaultdict(lambda: defaultdict(set))
    symbols = {}
    font_info = {}
    occurrences = defaultdict(list)
    for page in doc:
        label = f"识别原文第 {first + page.number} 页（{page.number + 1}/{len(doc)}）"
        progress(90 * page.number / len(doc), label)
        if page.rotation:
            continue
        fonts = defaultdict(set)
        for xref, _, kind, base, *_ in page.get_fonts(full=True):
            fonts[re.sub(r"^[A-Z]{6}\+", "", base)].add(xref)
            if kind == "Type0":
                if xref not in font_info:
                    font_info[xref] = embedded_font_info(doc, xref)
                alias, _ = font_info[xref]
                if alias:
                    fonts[re.sub(r"^[A-Z]{6}\+", "", alias)].add(xref)

        spans = [line for span in page.get_texttrace() for line in text_lines(span)]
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
                if maps[xref] is not None:
                    symbols[xref] = font_info.get(xref, (None, {}))[1] | reference_mappings(
                        doc, xref, references
                    )
            mapping = maps[xref]
            if mapping is None or span["type"] != 0 or span["dir"][0] < 0.999:
                continue
            glyphs = [glyph for _, glyph, _, _ in span["chars"]]
            if not glyphs or any(not 0 < glyph <= 65535 for glyph in glyphs):
                continue
            missing = [glyph for glyph in glyphs if unknown(mapping.get(glyph, "\ufffd"))]
            for glyph in missing:
                if glyph in symbols[xref]:
                    evidence[xref, glyph][symbols[xref][glyph]].add(tuple(glyphs))
            occurrences[page.number].extend((xref, glyph) for glyph in missing)
            if not recheck and all(glyph in symbols[xref] for glyph in missing):
                continue

            if glyphs and all(glyph in symbols[xref] for glyph in glyphs):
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
            chars = [char for char in recognized if not char.isspace()]
            aligned = glyphs
            if len(chars) != len(glyphs):
                aligned = [glyph for glyph in glyphs if not mapping.get(glyph, "\ufffd").isspace()]
            if score < minimum or len(chars) != len(aligned):
                continue
            # Existing Unicode values anchor alignment where they are available.
            if not recheck and any(not unknown(mapping.get(glyph, "\ufffd"))
                   and mapping[glyph] != char
                   for glyph, char in zip(aligned, chars)):
                continue
            for glyph, char in zip(aligned, chars):
                if glyph in symbols[xref]:
                    continue
                old = mapping.get(glyph, "\ufffd")
                if not digits_or_punctuation(old) and (unknown(old) or score >= 0.88):
                    evidence[xref, glyph][char].add(tuple(glyphs))
    return maps, evidence, occurrences, symbols


def repair(source, output, first, last, minimum, font_pattern, expected,
           recheck=False, notify=lambda message: None, progress=lambda value, message: None,
           reference_fonts=()):
    if output.exists() or source.resolve() == output.resolve():
        raise ValueError("Choose a new output PDF path.")
    with fitz.open(source) as original, fitz.open(source) as sample:
        last = len(original) if last is None else last
        if not 1 <= first <= last <= len(original):
            raise ValueError("Page range is outside the source PDF.")
        sample.select(list(range(first - 1, last)))
        notify("正在加载本地 OCR 模型…")
        ocr = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=2, print_verbose=False)
        with ExitStack() as stack:
            references = load_references(stack, reference_fonts)
            maps, evidence, occurrences, symbols = collect_evidence(
                sample, ocr, minimum, font_pattern, recheck, first, progress, references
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
                if (unknown(old) and not old.isspace()) or (old.isspace() and glyph in symbols.get(xref, {})) or (
                    recheck and old != char and len(contexts) >= 2 and not digits_or_punctuation(old)
                ):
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
    parser.add_argument("--pages", default="", help="1-based inclusive page range. Defaults to all pages.")
    parser.add_argument("--min-score", type=float, default=0.88)
    parser.add_argument("--font", default=".", help="Regular expression for the PDF font name.")
    parser.add_argument("--recheck", action="store_true", help="Check existing mappings for wrong characters.")
    parser.add_argument("--reference-font", action="append", type=Path, default=[],
                        help="Optional TrueType font for verified matching of embedded outlines.")
    parser.add_argument("--expect", action="append", default=[], metavar="PAGE:TEXT")
    args = parser.parse_args()
    try:
        first_text, _, last_text = args.pages.partition("-")
        first, last = (int(first_text), int(last_text or first_text)) if first_text else (1, None)
        expected = [(int(page), phrase) for page, phrase in
                    (item.split(":", 1) for item in args.expect)]
        if not 0 <= args.min_score <= 1 or any(
            page < first or (last is not None and page > last) or not phrase.strip() for page, phrase in expected
        ):
            raise ValueError("Invalid score or expected text outside sample range.")
        repair(args.source, args.output, first, last, args.min_score, re.compile(args.font), expected, recheck=args.recheck,
               reference_fonts=args.reference_font)
    except (ValueError, OSError, re.error, pikepdf.PdfError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
