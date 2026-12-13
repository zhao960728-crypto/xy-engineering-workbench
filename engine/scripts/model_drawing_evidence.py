"""Read explicit sheet-metal notes independently of the modeling agent."""

import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import unicodedata


NUMBER = r"(?<![\d.])(?:\d{1,3}(?:\.\d{1,4})?)(?![\d.])"
MATERIAL = r"(?:镀锌板|冷轧板|热轧板|不锈钢板?|铁板|钢板|铝板|铜板|SPCC\b|SECC\b|SGCC\b)"
THICKNESS = re.compile(
    rf"(?:(?:名义板厚|材料厚度|板厚|料厚|(?<![A-Z0-9])(?:THK\.?|SHEET\s+THICKNESS)(?![A-Z]))\s*[:=]?\s*(?P<label>{NUMBER})(?:\s*(?:mm|毫米)|(?=\s*(?:$|[,;。])))"
    rf"|(?P<material>{NUMBER})\s*(?:mm|毫米)\s*(?:厚\s*)?{MATERIAL})", re.I
)
FORMING_TERM = r"刨\s*[槽模漕糟]\s*折|槽\s*折|折\s*弯|弯\s*折|翻\s*边|回\s*折|返\s*边|回\s*边|折\s*边|折\s*返|压\s*死\s*边|翻\s*孔|压\s*筋"
FORMING = re.compile(FORMING_TERM)
NEGATED = re.compile(
    rf"(?:无需|不用|无|禁止|不得|不做|不)\s*(?:再|进行|做)?\s*(?:{FORMING_TERM})"
    rf"|(?:{FORMING_TERM})\s*[:=]\s*(?:无|否|不适用|N/?A)(?=\s|[,;。]|$)", re.I
)


SHAPE_NOTES = (
    r"敞口(?:盒体|罩体|箱体)|(?:空心|中空)(?:盒体|罩体|箱体)|开口式(?:盒体|罩体|箱体)",
    r"封闭腔|密闭腔|盲腔|沉台|盲孔|通孔",
    r"(?:U|C)\s*(?:形|型)(?:槽|型材)|槽钢|角钢|方管|圆管|矩形管|套筒",
    r"阶梯轴|加强筋|法兰|卷圆|卷弯|卷边",
    r"弯头|三通|卡盘|活接|管接头|焊接管|压铆|沉头孔|攻丝|攻牙|螺纹孔|腰孔",
    r"(?:壁厚|内径|外径)\s*[:=]?\s*\d+(?:\.\d+)?\s*mm\b",
)


def shape_notes(text):
    text = unicodedata.normalize("NFKC", text)
    return list(dict.fromkeys(match.group() for pattern in SHAPE_NOTES
                              for match in re.finditer(pattern, text, re.I)))[:8]


def source_notes(text):
    text = unicodedata.normalize("NFKC", text)
    thickness = {}
    forming = {}
    for line in text.splitlines():
        line = line.strip()
        for match in THICKNESS.finditer(line):
            number = float(match.group("label") or match.group("material"))
            if 0 < number <= 100:
                thickness[number] = match.group()
        for match in FORMING.finditer(NEGATED.sub("", line)):
            term = re.sub(r"\s+", "", match.group())
            forming[term] = term
    return thickness, list(forming)


def ocr_text(image, executable):
    from PIL.Image import Resampling

    target_width = min(2400, image.width * 2)
    image = image.resize((target_width, round(image.height * target_width / image.width)), Resampling.BICUBIC)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    result = subprocess.run(
        [executable, "stdin", "stdout", "-l", "chi_sim+eng", "--psm", "11"],
        input=buffer.getvalue(), capture_output=True, timeout=3,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.stdout.decode("utf-8", errors="replace") if result.returncode == 0 else ""


def raster_notes(file):
    from concurrent.futures import ThreadPoolExecutor

    import numpy as np
    from PIL import Image, ImageOps

    executable = shutil.which("tesseract")
    if not executable:
        return None
    with Image.open(file) as raw:
        if raw.width * raw.height > 4_000_000 or getattr(raw, "n_frames", 1) != 1:
            return None
        rgb = ImageOps.exif_transpose(raw).convert("RGB")
    r, g, b = np.moveaxis(np.asarray(rgb), -1, 0)
    yellow = (r > 105) & (g > 105) & (b < np.minimum(r, g) * .7)
    gray = ImageOps.autocontrast(rgb.convert("L"))
    if sum(gray.histogram()[:96]) > gray.width * gray.height / 2:
        gray = ImageOps.invert(gray)
    # Check an independent luminance rendering as well, to distinguish 1.2 from 12.
    alternate = (Image.fromarray(np.uint8(255 * ~yellow))
                 if 80 <= int(yellow.sum()) <= yellow.size * .15 else gray.point(lambda p: 0 if p < 160 else 255))
    with ThreadPoolExecutor(max_workers=2) as pool:
        texts = list(pool.map(lambda im: ocr_text(im, executable), (alternate, gray)))
    readings = [source_notes(text) for text in texts]
    first, second = (numbers for numbers, _ in readings)
    forming = list(dict.fromkeys(term for _, terms in readings for term in terms))
    agreed = first if len(first) == 1 and first.keys() == second.keys() else {}
    return make_evidence(agreed, forming, "raster_ocr", shape_notes('\n'.join(texts)))


def make_evidence(numbers, forming, method, structure=None):
    if not numbers and not forming and not structure:
        return None
    result = {"method": method, "forming": forming[:6]}
    if structure:
        result["structuralNotes"] = structure
    if len(numbers) == 1:
        result["thicknessMm"], result["thicknessLabel"] = next(iter(numbers.items()))
    return result


def read_evidence(input_dir, prepared):
    """Keep dimension evidence attached to the drawing and page it came from."""
    if len(prepared) == 1:
        source = prepared[0]
        previews = source.get("pages", [])
        rendered = Path(previews[0]["image"]) if len(previews) == 1 else None
        return read_source(input_dir / source["name"], rendered)
    notes = []
    for source in prepared:
        original = input_dir / source["name"]
        if original.suffix.lower() != ".pdf":
            continue
        evidence = read_source(original)
        if not evidence:
            continue
        if "drawingPages" in evidence:
            notes.extend(evidence["drawingPages"])
        else:
            notes.append(page_notes(original.name, 1, evidence))
    return {"method": "pdf_text", "drawingPages": notes} if notes else None


def read_single_original(input_dir):
    if not input_dir.is_dir():
        return None
    files = [file for file in input_dir.iterdir() if file.is_file() and not file.name.startswith(".")]
    return read_source(files[0]) if len(files) == 1 else None


def assembly_outline_rows(page):
    """Collect annotated component dimensions from a PDF bill of materials."""
    boxes = [(word[4], (word[0] + word[2]) / 2, (word[1] + word[3]) / 2)
             for word in page.get_text("words")]
    part_headers = {"零件号", "零件代号", "零部件代号", "图号"}
    triplet_pattern = re.compile(r"^(\d+(?:\.\d+)?)[xX×*](\d+(?:\.\d+)?)[xX×*](\d+(?:\.\d+)?)(?:mm)?$")
    for label, extent_x, title_y in boxes:
        if label != "外形尺寸":
            continue
        same_row = [(name, x) for name, x, y in boxes if abs(y - title_y) < 4 and x < extent_x]
        qty_x = max((x for name, x in same_row if name == "数量"), default=0)
        id_x = max((x for name, x in same_row if name in part_headers and x < qty_x), default=0)
        if not id_x:
            continue
        # Header columns bind each dimension to its part and quantity on the same row.
        rows = []
        for token, x, y in boxes:
            if y <= title_y or abs(x - extent_x) >= (extent_x - qty_x) / 2:
                continue
            triplet = triplet_pattern.fullmatch(unicodedata.normalize("NFKC", token))
            if not triplet:
                continue
            adjacent = [(name, column) for name, column, height in boxes if abs(y - height) < 4]
            qty = [name for name, column in adjacent if abs(column - qty_x) < 12 and name.isdecimal()]
            part = [name for name, column in adjacent if abs(column - id_x) < (qty_x - id_x) / 3]
            size = [float(value) for value in triplet.groups()]
            if len(qty) == 1 and len(part) == 1 and 0 < int(qty[0]) and all(0 < v < 1e7 for v in size):
                rows.append({"part": part[0], "quantity": int(qty[0]), "sizeMm": size})
        if rows:
            return rows
    return []


def read_parts_list(page):
    """Join native PDF table cells by their coordinates, including wrapped descriptions."""
    cells = []
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block.get("lines", []):
            if line["dir"][0] < .999:
                continue
            text = unicodedata.normalize("NFKC", "".join(s["text"] for s in line["spans"])).strip()
            if text:
                x, y, X, Y = line["bbox"]
                cells.append(((x+X)/2, (y+Y)/2, max(1, Y-y), text))
    if len(cells) > 6000:
        return []
    for ix, header_y, h, title in cells:
        if title not in ("项目号", "序号", "项次"):
            continue
        headings = [(x, v) for x, y, _, v in cells if abs(y-header_y)<h*.4 and x>ix]
        part = [x for x,v in headings if v in ("零件号","零件名称","代号","图号")]
        info = [x for x,v in headings if v in ("说明","规格","规格型号","描述")]
        qty = [x for x,v in headings if v in ("数量","件数","单台数量")]
        if not (len(part)==len(info)==len(qty)==1 and ix<part[0]<info[0]<qty[0]):
            continue
        px, dx, qx = part[0], info[0], qty[0]
        numeric = [(x,y,int(v)) for x,y,_,v in cells if y>header_y+h*.65 and re.fullmatch(r'[1-9]\d{0,4}',v)]
        anchors = []
        for x,y,n in sorted(numeric, key=lambda item:item[1]):
            if abs(x-ix) > h*.85 or (anchors and y-anchors[-1][0]>h*5):
                continue
            quantities = [v for cx,cy,v in numeric if abs(cx-qx)<h*.85 and abs(cy-y)<h*.4]
            if len(quantities)==1:
                anchors.append((y,n,quantities[0]))
        if not anchors or len(anchors)>80 or len({a[1] for a in anchors}) != len(anchors):
            continue
        rows = []
        for i,(y,n,count) in enumerate(anchors):
            lo = max(y-h*1.3, (y+anchors[i-1][0])/2 if i else header_y+h*.45)
            hi = min(y+h*1.3, (y+anchors[i+1][0])/2 if i+1<len(anchors) else y+h*1.3)
            def column(a,b):
                return " ".join(v for cy,cx,v in sorted((cy,cx,v) for cx,cy,_,v in cells
                                if lo<cy<hi and a<cx<b))
            name = column(ix+h, (px+dx)/2)
            description = column((px+dx)/2, qx-h)
            if not name or len(name)>90 or len(description)>220:
                continue
            row = dict(item=n, part=name, description=description, quantity=count)
            for key,label in (("outsideDiameterMm","外径"),("wallMm","壁厚|厚度"),("lengthMm","长度")):
                values = {float(m) for m in re.findall(
                    rf"(?:{label})\s*[:=]?\s*(\d+(?:\.\d+)?)\s*mm(?![a-z0-9])", description, re.I)}
                if len(values)==1 and 0 < min(values) < 1e6:
                    row[key] = values.pop()
            # Nominal pipe size and flange diameters do not establish a pipe bore.
            if ("outsideDiameterMm" in row and "wallMm" in row and
                    re.search(r"管道|直管|钢管|管材|管[- ]?\d", name+" "+description)
                    and not re.search(r"弯头|三通|接头|活接|法兰|变径|异径", name+" "+description)):
                bore = row["outsideDiameterMm"] - 2*row["wallMm"]
                if bore>0:
                    row["calculatedBoreMm"] = round(bore,6)
            rows.append(row)
        if rows:
            return rows
    return []


def pdf_evidence(page):
    text = page.get_text()
    evidence = make_evidence(*source_notes(text), "pdf_text", shape_notes(text)) or {}
    if "外形尺寸" in text and "数量" in text:
        components = assembly_outline_rows(page)
        if components:
            evidence["assemblyComponents"] = components
    if re.search("项目号|项次|序号",text) and re.search("说明|规格|描述",text):
        rows = read_parts_list(page)
        if rows:
            evidence["partsList"] = rows
            labels = evidence.setdefault("structuralNotes", [])
            for row in rows[:20]:
                line = f"明细第{row['item']}项 {row['part']} ×{row['quantity']}，{row['description']}"
                if "calculatedBoreMm" in row:
                    line += f"，按等壁直管推算内径 {row['calculatedBoreMm']:g} mm"
                labels.append(line)
    return {"method":"pdf_text", **evidence} if evidence else None


def page_notes(name, page, evidence):
    return {"name": name, "page": page, "forming": evidence.get("forming", []),
            "structure": evidence.get("structuralNotes", []), "thicknessMm": evidence.get("thicknessMm"),
            **({"partsList":evidence["partsList"]} if evidence.get("partsList") else {})}


def read_source(original, rendered=None):
    try:
        extension = original.suffix.lower()
        if extension == ".pdf":
            import pymupdf

            with pymupdf.open(original) as pdf:
                if len(pdf) != 1:
                    notes = []
                    for index, page in enumerate(pdf, 1):
                        evidence = pdf_evidence(page)
                        if evidence:
                            notes.append(page_notes(original.name, index, evidence))
                    return {"method": "pdf_text", "drawingPages": notes} if notes else None
                evidence = pdf_evidence(pdf[0])
            if evidence:
                return evidence
            return raster_notes(rendered) if rendered is not None else None
        if extension in {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff"}:
            return raster_notes(original)
    except (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError):
        # OCR is supplemental. A missing reader must leave the normal visual path available.
        return None
    return None
