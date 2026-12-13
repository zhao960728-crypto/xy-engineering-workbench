"""Build an explicitly dimensioned constant-width folded part from a native DXF section."""

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import cmath
import json
import math
from pathlib import Path
import re
import sys
from time import time_ns
import unicodedata

from model_drawing_evidence import source_notes


TOL = 1e-5
N = r"[+-]?\d+(?:\.\d+)?"
SERIES = rf"{N}(?:\s*°)?(?:\s*[/、]\s*{N}(?:\s*°)?)*"
HOLE = re.compile(rf"孔\s*(\d+)\s+S\s*(\d+)\s+S\s*=\s*({N})\s+Y\s*=\s*({N})\s+(?:[ØΦ]|D\s*=)\s*({N})", re.I)
UNSUPPORTED = re.compile(r"示意|非按比例|未标注|原稿未注|刨槽|开槽|切槽|压铆|攻牙|攻丝|盲孔|沉孔|沉头|沉台|腰孔|长圆孔|槽口|铣|焊|刻字|分段折弯|局部折弯|补孔|再钻|倒角")


@dataclass(frozen=True)
class Edge:
    start: complex
    end: complex
    bulge: float

    def arc(self):
        center = (self.start + self.end) / 2 + 1j * (self.end - self.start) * (1 - self.bulge**2) / (4 * self.bulge)
        radial = self.start - center
        angle = 4 * math.atan(self.bulge)
        return center, abs(radial), angle, center + radial * cmath.exp(0.5j * angle)


def quantized(p):
    return round(p.real, 5), round(p.imag, 5)


def key(start, end, middle=None):
    return tuple(sorted((quantized(start), quantized(end)))) + ((quantized(middle),) if middle is not None else ())


def valid_numbers(values):
    return all(math.isfinite(v) and 0 < v <= 20000 for v in values)


def dimensions(pattern, text):
    found = re.findall(pattern, text, re.I | re.M)
    return found[0] if len(found) == 1 else None


def instructions(lines):
    text = "\n".join(lines)
    thicknesses, forming = source_notes(text)
    if (len(thicknesses) != 1 or not forming or UNSUPPORTED.search(text)
            or not re.search(r"A[–—-]B\s*截面[,，]\s*X\s*向右[,，]\s*Z\s*向上", text, re.I)
            or not re.search(r"起点端面板厚中点\s*X\s*=\s*0\s*[,，]\s*Z\s*=\s*0[^\n]*前端\s*Y\s*=\s*0", text, re.I)
            or not re.search(r"沿(?:各)?直段.*法向贯穿", text)):
        return None
    width = dimensions(rf"沿\s*Y\s*(?:方向)?\s*(?:通长|全长)\s*({N})\s*mm\b", text)
    count = dimensions(r"通孔总数\s*[:=]?\s*(\d+)\b", text)
    axis = dimensions(r"起段方向\s*([+-][XZ])\b", text)
    bbox = dimensions(rf"外包络\s*X\s*({N})\s*[×x]\s*Y\s*({N})\s*[×x]\s*Z\s*({N})", text)
    lengths = dimensions(rf"^.*直段切点到切点的长度[^\n0-9]*({SERIES})\s*$", text)
    angles = dimensions(rf"转向\s*({SERIES})", text)
    radii = dimensions(rf"折弯内\s*R\s*({SERIES})", text)
    hole_table = r"^通孔表\s*段号\s*/\s*沿直段起点的距离\s*S\s*/\s*距前端\s*Y\s*/\s*直径\s*[ØΦD]\s*$"
    table = dimensions(hole_table, text)
    if (len(re.findall(r"通孔总数|通孔表", text)) != 1 or
            None in (width, bbox, lengths, angles, radii) or
            (count is None) == (table is None) or
            (axis is None) != (not re.search(r"XZ\s*单一等厚截面", text, re.I))):
        return None
    labels = (hole_table,
        r"^\S.*\|\s*单位\s*mm\s*$",
        rf"^(?:名义板厚|板厚|料厚)\s*[:=]?\s*{N}\s*mm\s*\|\s*沿\s*Y\s*(?:方向)?\s*(?:通长|全长)\s*{N}\s*mm\s*$",
        rf"^折弯内\s*R\s*{SERIES}\s*\|\s*从\s*A\s*至\s*B\s*转向\s*{SERIES}\s*(?:\(逆时针为正\))?\s*$",
        rf"^各直段切点到切点的长度\s*(?:\(自由端取端面\))?\s*{SERIES}\s*$",
        rf"^外包络\s*X\s*{N}\s*[×x]\s*Y\s*{N}\s*[×x]\s*Z\s*{N}\s*(?:mm)?\s*$",
        r"^A\s*为起点端面板厚中点\s*X\s*=\s*0\s*[,，]\s*Z\s*=\s*0\s*\|\s*图纸前端\s*Y\s*=\s*0\s*$",
        r"^起段方向\s*[+-][XZ]\s*\|\s*XZ\s*单一等厚截面\s*$",
        r"^通孔总数\s*[:=]?\s*\d+\s*段号\s*/\s*沿段距离\s*S\s*/\s*距前端\s*Y\s*/\s*直径\s*D\s*$",
        r"^A[–—-]B\s*截面[,，]\s*X\s*向右[,，]\s*Z\s*向上[;；]\s*孔沿各直段法向贯穿\s*$",
        r"^S[1-9]\d*$",
    )
    if any(not HOLE.fullmatch(line) and not any(re.fullmatch(p, line, re.I) for p in labels) for line in lines):
        return None
    rows = [HOLE.fullmatch(line) for line in lines if re.match(r"^孔\s*\d+\b", line)]
    if ((count is not None and int(count) != len(rows)) or (table and not rows)
            or len(rows) > 64 or any(row is None for row in rows)):
        return None
    holes = []
    for order, match in enumerate(rows, 1):
        serial, face, x, y, diameter = match.groups()
        if int(serial) != order:
            return None
        holes.append([int(face), float(x), float(y), float(diameter)])
    lengths, angles, radii = [[float(x) for x in re.findall(N, found)] for found in (lengths, angles, radii)]
    if len(angles) != len(radii) or len(angles)+1 != len(lengths):
        return None
    return dict(kind="part", thickness=next(iter(thicknesses)), width=float(width), straightLengths=lengths,
                bends=[list(pair) for pair in zip(angles, radii, strict=True)], holes=holes, unknowns=[],
                axis=axis.upper() if axis else None, bbox=list(map(float, bbox)))


def native_section(doc):
    if doc.header.get("$INSUNITS") != 4:
        return None
    if any(layout.name != "Model" and any(entity.dxftype() != "VIEWPORT" for entity in layout) for layout in doc.layouts):
        return None
    sheet = list(doc.modelspace())
    if len(sheet) > 500:
        return None
    outlines = [item for item in sheet if item.dxftype() == "LWPOLYLINE" and item.closed]
    if len(outlines) != 1:
        return None
    outline = outlines[0]
    if (abs(outline.dxf.elevation) > TOL or tuple(outline.dxf.extrusion) != (0, 0, 1)
            or outline.dxf.const_width or outline.dxf.thickness):
        return None
    notes, centerlines = [], []
    for item in sheet:
        layer = doc.layers.get(item.dxf.layer)
        if not item.dxf.get("invisible", 0) and layer.is_on() and not layer.is_frozen():
            kind = item.dxftype()
            if kind in {"TEXT", "MTEXT"}:
                content = unicodedata.normalize("NFKC", item.plain_text())
                notes.extend(row.strip() for row in content.splitlines() if row.strip())
                continue
            if kind == "LINE" and re.search(r"center|中心", item.dxf.layer, re.I):
                (x, z, y), (x1, z1, y1) = tuple(item.dxf.start), tuple(item.dxf.end)
                if abs(y) <= TOL and abs(y1) <= TOL:
                    centerlines.append(key(complex(x, z), complex(x1, z1)))
                    continue
            if item is outline:
                continue
        # Extra or hidden geometry needs the normal source review.
        return None
    if sum(map(len, notes)) > 16000:
        return None
    facts = instructions(notes)
    if facts is None or not valid_numbers([facts["thickness"], facts["width"], *facts["straightLengths"], *facts["bbox"]]):
        return None
    if not 1 <= len(facts["bends"]) <= 8 or len(facts["straightLengths"]) != len(facts["bends"]) + 1:
        return None
    if any(not 1 <= abs(a) <= 175 or not 0 < radius <= 2000 for a, radius in facts["bends"]):
        return None
    points = list(outline.get_points("xyseb"))
    if len(points) != 4 * len(facts["bends"]) + 4 or any(a or b for _, _, a, b, _ in points):
        return None
    edges = [Edge(complex(x, z), complex(x1, z1), bulge)
             for (x, z, _, _, bulge), (x1, z1, _, _, _) in zip(points, points[1:] + points[:1])]
    return facts, edges, centerlines


def geometry_from_section(doc):
    from drawing_profiles import Arc, folded_profile

    section = native_section(doc)
    if section is None:
        return None
    facts, measured, centerlines = section
    thickness, width = facts["thickness"], facts["width"]
    markers = {"kind", "thickness", "width", "straightLengths", "bends", "holes", "unknowns"}
    data = {label: facts[label] for label in facts if label in markers}
    profile = {"thickness":thickness,
               "flanges":[{"length": v, "basis": "tangent"} for v in facts["straightLengths"]],
               "bends":[{"angle":a,"radius":r} for a,r in facts["bends"]]}
    expected, flanges, area = folded_profile(profile)
    rotations = {"+X":1,"-X":-1,"+Z":1j,"-Z":-1j}
    measured_keys = Counter(key(c.start, c.end, c.arc()[3] if c.bulge else None) for c in measured)
    matches = []
    for axis, rotation in rotations.items():
        if facts["axis"] and axis != facts["axis"]:
            continue
        signature = Counter(key(rotation*c.start, rotation*c.end, rotation*c.middle if isinstance(c, Arc) else None)
                            for c in expected)
        if signature != measured_keys:
            continue
        predicted = Counter(key(rotation*start, rotation*(start+direction*length))
                            for start,direction,_,length in flanges)
        if Counter(centerlines) - predicted or (not facts["axis"] and Counter(centerlines) != predicted):
            continue
        matches.append(axis)
    if len(matches) != 1:
        return None
    facts["axis"] = matches[0]
    rotation = rotations[facts["axis"]]
    bores = []
    for face,s,y,d in facts["holes"]:
        if not 1 <= face <= len(flanges) or not valid_numbers([s,y,d]):
            return None
        start,direction,normal,length = flanges[face - 1]
        radius = d/2
        if not radius + TOL < s < length - radius - TOL or not radius + TOL < y < width - radius - TOL:
            return None
        for other, x1, y1, d1 in facts["holes"]:
            if (other == face and (x1, y1, d1) != (s, y, d)
                    and math.hypot(s-x1, y-y1) <= (d + d1)/2 + TOL):
                return None
        bores.append(((start + direction * s) * rotation, y, normal * rotation, radius))
    if len(set(map(tuple, facts["holes"]))) != len(bores):
        return None
    net_volume = width * area - thickness * sum(math.pi*b[3]**2 for b in bores)
    if net_volume <= TOL:
        return None
    return facts, data, measured, bores, net_volume


def produce(plan, stage: Path):
    import cadquery as cq

    facts, _, measured, bores, net_volume = plan

    def point(p, y=0):
        return cq.Vector(p.real, y, p.imag)

    edges = [cq.Edge.makeThreePointArc(point(c.start), point(c.arc()[3]), point(c.end))
             if c.bulge else cq.Edge.makeLine(point(c.start), point(c.end)) for c in measured]
    section = cq.Wire.assembleEdges(edges)
    solid = cq.Solid.extrudeLinear(section, [], cq.Vector(0, facts["width"], 0))
    for center, y, normal, radius in bores:
        start = center - normal * (facts["thickness"] / 2 + 1)
        solid = solid.cut(cq.Solid.makeCylinder(radius, facts["thickness"]+2, point(start, y), point(normal)))
    if len(solid.Solids()) != 1 or not solid.isValid() or not math.isclose(solid.Volume(), net_volume, abs_tol=1e-4):
        raise ValueError("折弯截面或切孔未形成完整单件")
    filename = stage / "model.step"
    cq.exporters.export(solid, str(filename))
    return solid, filename, round(time_ns()/1e6)


def clear_section(width, bores):
    """Choose the widest interval free of hole projections in the extrusion direction."""
    previous = 0.
    best = (0., 0.)
    for lo, hi in sorted([(y-r, y+r) for _,y,_,r in bores] + [(width, width)]):
        if lo-previous > best[1]-best[0]:
            best = previous, lo
        previous = max(previous, hi)
    return sum(best)/2 if best[1]-best[0] > 2*TOL else width/2


def readback(plan, authored, step, stage):
    import cadquery as cq
    from verify_modeling import inspect_output, measure_sheet

    facts, data, _, bores, volume = plan
    models = cq.importers.importStep(str(step)).solids().vals()
    if len(models) != 1 or not math.isclose(models[0].Volume(), volume, abs_tol=1e-4):
        raise ValueError("折弯 STEP 体积回读不符")
    overlap = authored.intersect(models[0]).Volume()
    if abs(volume-overlap) > max(1e-4, volume*1e-8):
        raise ValueError("折弯 STEP 的截面、折弯圆弧或孔位回读不符")
    sheet = measure_sheet(models[0], facts["thickness"], forming=True)
    # Only supply this datum after measuring both the manufactured shape and the
    # complete STEP overlap. A hole through a flange is not the part's section.
    checked = inspect_output(stage, folded_section=(clear_section(facts["width"], bores),
                                                    sheet["nominalThicknessMm"]))
    extent = [checked["bbox"][f"{axis}len"] for axis in ("x", "y", "z")]
    if any(abs(a-b) > .005 for a,b in zip(extent, facts["bbox"])):
        raise ValueError("折弯 STEP 外包络与图纸标注不符")
    size = " × ".join(f"{v:g}" for v in extent)+" mm"
    checked["sourceComparison"] = {
        "status":"match", "kind":"part", "method":"measured_folded_dxf", "sizeMm":extent,
        "stepSha256":sha256(step.read_bytes()).hexdigest(), "nominalThicknessMm":sheet["nominalThicknessMm"],
        "formedSheet":sheet,
        "finding":f"原 DXF 截面、{len(facts['bends'])} 道折弯和 {len(bores)} 个通孔已通过 STEP 回读。",
        "checks":{
            "outline":{"status":"match","original":size,"measured":size},
            "forming":{"status":"match","original":str(data["bends"]),
                       "measured":f"板厚 {sheet['nominalThicknessMm']:g} mm，主板面法向深度 {sheet['formedDepthMm']:g} mm，折弯截面完整叠合"},
            "holes":{"status":"match","original":str(data["holes"]),"measured":f"{len(bores)} 个圆通孔位置及轮廓叠合"}
        }
    }
    return checked


def build_folded_dxf(doc, source, stage, core, pages_dir=None):
    from concurrent.futures import ThreadPoolExecutor

    sys.path.insert(0, str(core / "modeling"))
    plan = geometry_from_section(doc)
    if plan is None:
        return None
    recognized = round(time_ns()/1e6)
    (stage / "recognition.json").write_text(json.dumps(plan[1], ensure_ascii=False, allow_nan=False), encoding="utf8")
    with ThreadPoolExecutor(max_workers=1) as pool:
        original = None
        if pages_dir is not None:
            from prepare_inputs import prepare

            original = pool.submit(prepare, source.parent, pages_dir)
        solid, step, generated = produce(plan, stage)
        result = readback(plan, solid, step, stage)
        if original is not None:
            result["preparedSources"] = original.result()["sources"]
    return {"eligible": True, "recognitionFile": "recognition.json", "recognizedAtMs": recognized,
            "stepGeneratedAtMs": generated, **result}
