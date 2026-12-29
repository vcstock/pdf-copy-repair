"""Repair Identity-H TrueType text mappings with local OCR.

Install with: python -m pip install "PyMuPDF>=1.23.16" pikepdf fonttools rapidocr_onnxruntime
Example: python scripts/repair_pdf_copy.py input.pdf sample.pdf --pages 1-2 --expect 1:可持续
"""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
from io import BytesIO
from math import ceil, isfinite
import os
from pathlib import Path
import re
import sys
from struct import error as StructError
import unicodedata

import fitz
import pikepdf
from PIL import Image, ImageOps
from fontTools.agl import toUnicode
from fontTools.cffLib import CFFFontSet
from fontTools.ttLib import TTCollection, TTFont, TTLibError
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


def cmap(mapping, code_bytes=2):
    lines = [
        "/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /Adobe-Identity-UCS def", "/CMapType 2 def",
        "1 begincodespacerange", f"<{'00' * code_bytes}> <{'FF' * code_bytes}>", "endcodespacerange",
    ]
    pairs = sorted(mapping.items())
    for start in range(0, len(pairs), 100):
        batch = pairs[start:start + 100]
        lines.append(f"{len(batch)} beginbfchar")
        for code, chars in batch:
            lines.append(f"<{code:0{code_bytes * 2}X}> <{chars.encode('utf-16-be').hex().upper()}>")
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
                blank_spaces = []
                matches = 0
                for index, (name, char) in reverse.items():
                    if index >= len(subset_order):
                        continue
                    subset_name = subset_order[index]
                    embedded = subset_glyphs[subset_name]
                    reference = glyphs[name]
                    if not embedded.numberOfContours:
                        if char == " " and not reference.numberOfContours:
                            advance = subset["hmtx"][subset_name][0]
                            if advance > 0 and advance == font["hmtx"][name][0]:
                                blank_spaces.append(index)
                        continue
                    points, endpoints, flags = embedded.getCoordinates(subset_glyphs)
                    other_points, other_endpoints, other_flags = reference.getCoordinates(glyphs)
                    if (points == other_points and endpoints == other_endpoints
                            and [flag & 1 for flag in flags] == [flag & 1 for flag in other_flags]):
                        matches += 1
                        candidates[index].add(char)
                if matches >= 3:
                    for index in blank_spaces:
                        candidates[index].add(" ")
            return {index: next(iter(chars)) for index, chars in candidates.items() if len(chars) == 1}
    except (RuntimeError, ValueError, TTLibError, KeyError, StructError):
        return {}


def make_reference(font):
    if "glyf" not in font or "head" not in font:
        return None
    by_index = defaultdict(set)
    for code, name in (font.getBestCmap() or {}).items():
        char = unicodedata.normalize("NFC", chr(code))
        if char.isspace():
            char = " "
        if char == " " or not unknown(char):
            by_index[font.getGlyphID(name)].add((name, char))
    return font, {index: next(iter(chars)) for index, chars in by_index.items() if len(chars) == 1}


def font_key(name):
    return re.sub(r"[^\w]|_", "", re.sub(r"^[A-Z]{6}\+", "", name)).casefold()


class LocalFonts:
    def __init__(self, stack):
        self.stack = stack
        self.index = defaultdict(set)
        self.references = {}
        if sys.platform != "win32":
            return
        import winreg

        system_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        local_data = Path(os.environ.get("LOCALAPPDATA", Path.home()))
        user_fonts = local_data / "Microsoft" / "Windows" / "Fonts"
        app_fonts = local_data / "PDFCopyRepair" / "fonts"
        paths = {path for directory in (system_fonts, user_fonts, app_fonts) if directory.is_dir()
                 for path in directory.iterdir() if path.suffix.lower() in (".ttf", ".ttc")}
        registry_path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
        for hive, directory in ((winreg.HKEY_LOCAL_MACHINE, system_fonts),
                                (winreg.HKEY_CURRENT_USER, user_fonts)):
            try:
                with winreg.OpenKey(hive, registry_path) as key:
                    for index in range(winreg.QueryInfoKey(key)[1]):
                        _, filename, kind = winreg.EnumValue(key, index)
                        if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                            path = directory / os.path.expandvars(filename)
                            if path.suffix.lower() in (".ttf", ".ttc") and path.is_file():
                                paths.add(path)
            except OSError:
                continue
        for path in sorted(paths):
            try:
                if path.suffix.lower() == ".ttc":
                    with TTCollection(path, lazy=True) as collection:
                        for index, font in enumerate(collection.fonts):
                            self.add_names(font, path, index)
                else:
                    with TTFont(path, lazy=True) as font:
                        self.add_names(font, path, -1)
            except (OSError, ValueError, RuntimeError, TTLibError, KeyError, StructError):
                continue

    def add_names(self, font, path, index):
        if "name" in font:
            for name_id in (4, 6):
                name = font["name"].getDebugName(name_id)
                if name:
                    self.index[font_key(name)].add((path, index))

    def find(self, *names):
        matches = {item for name in names if name for item in self.index[font_key(name)]}
        for path, index in sorted(matches):
            key = path, index
            if key not in self.references:
                try:
                    font = self.stack.enter_context(TTFont(path, fontNumber=index, lazy=True))
                    self.references[key] = make_reference(font)
                except (OSError, ValueError, RuntimeError, TTLibError, KeyError, StructError):
                    self.references[key] = None
            if self.references[key] is not None:
                yield self.references[key]


def load_references(stack, paths):
    references = []
    for path in paths:
        font = stack.enter_context(TTFont(path, lazy=True))
        reference_font = make_reference(font)
        if reference_font is None:
            raise ValueError(f"Reference font must contain TrueType outlines: {path}")
        references.append(reference_font)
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


def collect_evidence(doc, ocr, minimum, font_pattern, recheck, first, progress, references, local_fonts):
    maps = {}
    evidence = defaultdict(lambda: defaultdict(set))
    symbols = {}
    font_info = {}
    font_names = {}
    verified = {}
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
                font_names[xref] = (base, alias)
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
                    found = list(local_fonts.find(*font_names.get(xref, ())))
                    verified[xref] = reference_mappings(doc, xref, [*references, *found])
                    symbols[xref] = font_info.get(xref, (None, {}))[1] | verified[xref]
            mapping = maps[xref]
            if mapping is None or span["type"] != 0 or span["dir"][0] < 0.999:
                continue
            glyphs = [glyph for _, glyph, _, _ in span["chars"]]
            if not glyphs or any(not 0 < glyph <= 65535 for glyph in glyphs):
                continue
            missing = [glyph for glyph in glyphs if unknown(mapping.get(glyph, "\ufffd"))]
            for glyph in set(glyphs) & symbols[xref].keys():
                char = symbols[xref][glyph]
                if glyph in missing or (recheck and glyph in verified[xref]
                                        and len(mapping.get(glyph, "")) == 1):
                    evidence[xref, glyph][char].add(tuple(glyphs))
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
                aligned = [glyph for glyph in glyphs
                           if not symbols[xref].get(glyph, mapping.get(glyph, "\ufffd")).isspace()]
            if score < minimum or len(chars) != len(aligned):
                continue
            # Existing Unicode values anchor alignment where they are available.
            if not recheck and any(not unknown(mapping.get(glyph, "\ufffd"))
                   and mapping[glyph] != char
                   for glyph, char in zip(aligned, chars)):
                continue
            for glyph, char in zip(aligned, chars):
                if glyph in symbols[xref] or unknown(char):
                    continue
                old = mapping.get(glyph, "\ufffd")
                if not digits_or_punctuation(old) and (unknown(old) or score >= 0.88):
                    evidence[xref, glyph][char].add(tuple(glyphs))
    return maps, evidence, occurrences, symbols, verified


def cff_updates(doc, ocr, minimum, font_pattern, progress, first):
    """Recover one-byte PDF encodings from CFF glyph names and line OCR."""
    fonts = {}
    programs = {}
    evidence = defaultdict(Counter)
    seen_contexts = set()
    used = defaultdict(list)
    glyph_samples = defaultdict(list)
    for page in doc:
        progress(72 * page.number / len(doc), f"分析第 {first + page.number} 页的 CFF 字体…")
        face_charsets = defaultdict(set)
        for xref, extension, kind, base, *_ in page.get_fonts(full=True):
            if extension != "cff" or kind != "Type1":
                continue
            face = re.sub(r"^[A-Z]{6}\+", "", base)
            if not font_pattern.search(face):
                continue
            if xref not in fonts:
                fonts[xref] = None
                if doc.xref_get_key(xref, "ToUnicode")[0] != "null":
                    continue
                encoding = doc.xref_get_key(xref, "Encoding/Differences")[1]
                if not encoding.startswith("["):
                    continue
                differences = {}
                code = 256
                for token in re.findall(r"/[^/\s\[\]]+|[0-9]+", encoding):
                    if token.startswith("/"):
                        if code < 256:
                            differences[code] = token[1:]
                        code += 1
                    else:
                        code = int(token)
                data = doc.extract_font(xref)[3]
                try:
                    if data not in programs:
                        cff = CFFFontSet()
                        cff.decompile(BytesIO(data), None)
                        programs[data] = tuple(cff[cff.fontNames[0]].charset)
                    fonts[xref] = face, programs[data], differences
                except (OSError, ValueError, IndexError, KeyError, StructError, TTLibError):
                    continue
            if fonts[xref]:
                face_charsets[face].add(fonts[xref][1])
        if not face_charsets or page.rotation:
            continue
        for span in page.get_texttrace():
            face = span["font"]
            charsets = face_charsets.get(face)
            if not charsets or span["type"] != 0 or span["dir"][0] < 0.999:
                continue
            for line in text_lines(span):
                names = []
                for _, gid, *_ in line["chars"]:
                    options = {charset[gid] for charset in charsets if 0 < gid < len(charset)}
                    names.append(next(iter(options)) if len(options) == 1 else "")
                for name, (_, _, _, bounds) in zip(names, line["chars"]):
                    if not name or toUnicode(name):
                        continue
                    key = face, name
                    used[page.number].append(key)
                    if len(glyph_samples[key]) < 3:
                        rect = fitz.Rect(bounds)
                        if 0.8 * rect.height <= rect.width <= 1.3 * rect.height and rect.height > 0:
                            if not any(item[0] == page.number for item in glyph_samples[key]):
                                glyph_samples[key].append((page.number, rect))
                if not names or not all(names) or all(toUnicode(name) for name in names):
                    continue
                context = face, tuple(names)
                if context in seen_contexts:
                    continue
                scale = min(8, max(2, 56 / line["size"])) if line["size"] > 0 else 2
                pad = line["size"] * 0.12
                rect = fitz.Rect(line["bbox"]) + (-pad, -pad, pad, pad)
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect, annots=False)
                if not pix.width or not pix.height:
                    continue
                result, _ = recognize_crop(ocr, pix)
                if not result or result[0][1] < minimum:
                    continue
                chars = [char for char in result[0][0] if not char.isspace()]
                aligned = [name for name in names if not toUnicode(name).isspace()]
                if len(chars) != len(aligned):
                    continue
                anchors = [(toUnicode(name), char) for name, char in zip(aligned, chars) if toUnicode(name)]
                if any(actual.isalnum() and actual != predicted for actual, predicted in anchors):
                    continue
                seen_contexts.add(context)
                for name, char in zip(aligned, chars):
                    if not toUnicode(name) and not unknown(char):
                        evidence[face, name][char] += 1

    decoded = {}
    for key, votes in evidence.items():
        ranked = votes.most_common(2)
        if len(ranked) == 1 or ranked[0][1] >= 3 * ranked[1][1]:
            decoded[key] = ranked[0][0]
    # Retry unresolved full-width glyphs individually when line OCR cannot align them.
    pending = [(key, crops) for key, crops in glyph_samples.items() if key not in decoded]
    for index, (key, crops) in enumerate(pending):
        if index % 20 == 0:
            progress(72 + 16 * index / len(pending), f"复核 CFF 字形 {index}/{len(pending)}…")
        readings = []
        for page_number, rect in crops:
            scale = min(12, max(2, 52 / rect.height))
            pix = doc[page_number].get_pixmap(
                matrix=fitz.Matrix(scale, scale), clip=rect, annots=False
            )
            if not pix.width or not pix.height:
                continue
            result, _ = recognize_crop(ocr, pix)
            if not result:
                continue
            char, score = result[0]
            char = char.strip()
            if len(char) == 1 and not unknown(char) and score >= max(minimum, 0.90):
                readings.append((char, score))
        if readings and len({char for char, _ in readings}) == 1 and (
            len(readings) >= 2 or readings[0][1] >= 0.98
        ):
            decoded[key] = readings[0][0]

    updates = {}
    for xref, info in fonts.items():
        if not info:
            continue
        face, _, differences = info
        mapping = {code: text for code, name in differences.items()
                   if (text := toUnicode(name) or decoded.get((face, name)))}
        if mapping:
            updates[xref] = cmap(mapping, code_bytes=1)
    return updates, used, decoded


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
        has_cff = any(ext == "cff" and kind == "Type1"
                      for page in sample for _, ext, kind, *_ in page.get_fonts(full=True))
        updates, cff_used, cff_decoded = {}, defaultdict(list), {}
        font_progress = progress
        if has_cff:
            updates, cff_used, cff_decoded = cff_updates(
                sample, ocr, minimum, font_pattern,
                lambda value, message: progress(value * 0.8, message), first,
            )
            font_progress = lambda value, message: progress(72 + value * 0.2, message)
        with ExitStack() as stack:
            references = load_references(stack, reference_fonts)
            notify("正在匹配本机字体…")
            local_fonts = LocalFonts(stack)
            maps, evidence, occurrences, symbols, verified = collect_evidence(
                sample, ocr, minimum, font_pattern, recheck, first, font_progress, references, local_fonts
            )
        fixed = set()
        for xref, mapping in maps.items():
            if mapping is None:
                continue
            additions = {}
            for (font, glyph), readings in evidence.items():
                if font != xref or len(readings) != 1:
                    continue
                char, contexts = next(iter(readings.items()))
                old = mapping.get(glyph, "\ufffd")
                trusted = glyph in verified.get(xref, {})
                if old != char and (
                    (unknown(old) and (not old.isspace() or glyph in symbols.get(xref, {})))
                    or (recheck and (trusted or (len(contexts) >= 2 and not digits_or_punctuation(old))))
                ):
                    additions[glyph] = char
            if not additions:
                continue
            updates[xref] = cmap(mapping | additions)
            fixed.update((xref, glyph) for glyph in additions)
        if not updates:
            raise ValueError("未找到可确认的字符映射。请检查选定页是否仍有复制乱码，或尝试提供对应的参考字体。")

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
                recovered = sum(pair in fixed for pair in missing) + sum(
                    pair in cff_decoded for pair in cff_used[index]
                )
                missing = missing + cff_used[index]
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
        return last - first + 1, recovered_total, missing_total, len(fixed) + len(cff_decoded)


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
