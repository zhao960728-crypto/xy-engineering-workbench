"""Build and verify a STEP from one fully specified flat or folded DXF."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor


def history_record(core, source, digest):
    """Read only operator-indexed evidence. No client paths or cross-job search."""
    path = core / "modeling/process-references" / (digest + ".json")
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 8192:
            return {}
        record = json.loads(path.read_bytes())
        if (record["sourceSha256"] == digest and record["version"] == 1
                and record["nameSha256"] == sha256(source.name.encode()).hexdigest()
                and len(bytes.fromhex(record["evidenceSha256"])) == 32
                and type(record["thicknessMm"]) in (int, float) and 0 < record["thicknessMm"] <= 200):
            return record
    except (KeyError, TypeError, ValueError, OSError):
        pass
    return {}


def marking_reference(doc, scale, filename):
    """Retry a labelled cutting export as a reference, never an approved cut list."""
    from model_dxf_contours import ENGRAVING, LAYOUT_SCHEMA, STUD_LAYER, recognize
    import re

    colors = {layer.dxf.name: layer.color for layer in doc.layers}
    if not LAYOUT_SCHEMA.issubset(colors) or scale != 1:
        return None
    model = doc.modelspace()
    geometry = [e for e in model if e.dxftype() not in ("TEXT", "MTEXT")]
    if any(e.dxftype() not in ("CIRCLE", "LINE", "ARC", "SPLINE", "LWPOLYLINE")
           or e.dxf.hasattr("true_color") for e in geometry):
        return None
    if any(re.search(r"激光总长|切割总长|钻孔|开孔|切孔", e.plain_text()) for e in model.query("TEXT MTEXT")):
        return None
    layers = {e.dxf.layer for e in geometry}
    merged = len(layers) == 1 and layers.issubset(ENGRAVING)
    if merged:
        color = colors.get(next(iter(layers)))
        if color in (None, 0, 7, 256) or not any(STUD_LAYER.fullmatch(n) and c == color for n, c in colors.items()):
            return None
        marks = [e for e in geometry if e.dxf.color in (color, 256)]
        if (not any(e.dxftype() == "SPLINE" for e in marks)
                or any(e.dxf.color not in (color, 7, 256) for e in geometry)
                or any(e.dxftype() not in ("SPLINE", "LINE", "CIRCLE") for e in marks)):
            return None
    else:
        marks = [e for e in geometry if STUD_LAYER.fullmatch(e.dxf.layer)]
        if any(e.dxftype() != "CIRCLE" for e in marks):
            return None
    circles = [e for e in marks if e.dxftype() == "CIRCLE"]
    if not circles:
        return None
    # Temporarily remove marks from this in-memory document. Never alter the input file.
    for e in marks:
        model.unlink_entity(e)
    try:
        plan = recognize(doc, scale, filename, flat_blank=True, direct_extrusion=True)
    finally:
        for e in marks:
            model.add_entity(e)
    if plan["status"] != "measured" or not plan["holes"]:
        return None
    plan["markingEntities"].extend(e.dxf.handle for e in marks)
    locations = [[round(e.dxf.center.x, 5), round(e.dxf.center.y, 5), round(e.dxf.radius * 2, 5)]
                 for e in circles]
    assumption = ("刻字层混合输出，按显式白色闭合边界试算。" if merged else "无激光总长可独立核对焊钉圆。")
    assumption += f"将 {len(circles)} 个工艺圆按定位标记保留，未切孔。投产前须确认加工用途。"
    return plan, assumption, locations


def eligible_plan(doc, source: Path, core: Path, flat_blank: bool, reference_thickness=None, reference_marks=False, history=None):
    sys.path.insert(0, str(core / "engine/scripts"))
    from model_dxf_contours import recognize

    scale = {1: 25.4, 2: 304.8, 4: 1, 5: 10, 6: 1000}.get(doc.header.get("$INSUNITS"))
    papers = any(layout.name != "Model" and any(entity.dxftype() != "VIEWPORT" for entity in layout)
                 for layout in doc.layouts)
    if scale is None or papers:
        return None
    measured = recognize(doc, scale, source.name, flat_blank=flat_blank, direct_extrusion=True,
                         reference_guides=reference_marks)
    assumption, locations = None, []
    if measured["status"] != "measured":
        retry = marking_reference(doc, scale, source.name) if reference_marks and flat_blank else None
        if retry is None:
            return None
        measured, assumption, locations = retry
    part = measured["part"]
    field = part["values"]["thickness"]
    thickness = field["value"]
    if not thickness:
        if (history and history.get("kind") == "formed" and reference_marks
                and history.get("openings") == len(measured["holes"]) and reference_thickness is None):
            reference_thickness = history["thicknessMm"]
        else:
            history = None
        if assumption or not (flat_blank and field.get("missing") and reference_thickness and 0 < reference_thickness <= 200):
            return None
        import re
        if re.search(r'厚度|板厚|料厚|(?:^|[^a-z0-9])(?:thk|t)\s*[:=]?\s*\d', source.stem, re.I):
            return None
        thickness = reference_thickness
        if history:
            match = (f"{history['registeredHoles']} 个等径孔逐一配准" if history.get("registeredHoles")
                     else "同图号边长相符")
            assumption = (f"原图未标板厚。历史 STEP {match}，已核孔槽数和材料体积，"
                          f"按主板面间距 {thickness:g} mm 建展开态。成形补偿未独立确认。")
        else:
            assumption = f"原图未标板厚，按任务指定的 {thickness:g} mm 试算。仅供参考，投产前须确认实际板厚。"
    if measured.get("guideAssumption"):
        assumption = (assumption or "") + measured["guideAssumption"]
    model = {"profile": part["profile"], "dimensions": {"thickness": thickness}, "program": part["program"]}
    return model, len(measured["markingEntities"]), measured.get("processNotes", []), assumption, locations


def build_step(model: dict, step: Path, core: Path):
    import cadquery as cq

    sys.path.insert(0, str(core / "modeling"))
    from drawing_profiles import Arc, Line
    from feature_program import check_result, feature_steps

    def point(p):
        return cq.Vector(p.real, p.imag, 0)

    wires = []
    for _, _, _, _, _, curves in feature_steps(model, direct_extrusion=True):
        edges = []
        for curve in curves:
            if isinstance(curve, Line):
                edge = cq.Edge.makeLine(point(curve.start), point(curve.end))
            elif isinstance(curve, Arc):
                edge = cq.Edge.makeThreePointArc(point(curve.start), point(curve.middle), point(curve.end))
            else:
                edge = cq.Edge.makeCircle(curve.radius, point(curve.center))
            edges.append(edge)
        wires.append(cq.Wire.assembleEdges(edges))
    solid = cq.Solid.extrudeLinear(wires[0], wires[1:], cq.Vector(0, 0, model["dimensions"]["thickness"]))
    box = solid.BoundingBox()
    check_result(model, (box.xmin, box.ymin, box.zmin, box.xmax, box.ymax, box.zmax), solid.Volume())
    cq.exporters.export(solid, str(step))


def audit_step(freecad: Path, core: Path, step: Path, plan: Path) -> dict:
    checked = subprocess.run(
        [str(freecad), "-B", str(core / "modeling/compare-drawing-solids.py"),
         "--source-plate", str(step), str(plan)],
        capture_output=True, check=True, timeout=45 if plan.stat().st_size > 128 * 1024 else 24,
        encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1", "QT_QPA_PLATFORM": "offscreen"},
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    return json.loads(checked.stdout.strip().splitlines()[-1])


def nested_blanks(doc, name):
    """Partition a geometry-only nest by containment, independently of DXF entity order."""
    import ezdxf
    import re
    from ezdxf import edgeminer
    from model_dxf_contours import Loop, read_geometry, recognize, TOL

    fields = re.findall(r"(?:^|[-_\s])(?:T|THK|板厚|厚度)\s*[:=]?\s*(\d+(?:\.\d+)?)(?:mm)?(?=[-_\s]|$)",
                        Path(name).stem, re.I)
    if len(fields) != 1 or not 0 < float(fields[0]) <= 200 or doc.units not in (0, 4):
        return None
    if any(layout.name != "Model" and any(e.dxftype() != "VIEWPORT" for e in layout) for layout in doc.layouts):
        return None
    m = doc.modelspace()
    if not 2 <= len(m) <= 6000:
        return None
    loops, edges = [], []
    for e in m:
        if (e.dxftype() not in ("LINE", "ARC", "CIRCLE", "LWPOLYLINE") or e.dxf.layer != "0"
                or e.dxf.color not in (7, 256) or e.dxf.hasattr("true_color")
                or e.dxf.linetype.upper() not in ("BYLAYER", "CONTINUOUS") or e.dxf.invisible):
            return None
        read_geometry(e, 1, e.dxf.handle, loops, edges, 2048)
    for chain in edgeminer.find_all_simple_chains(edgeminer.Deposit(edges, gap_tol=TOL)) if edges else ():
        segments = [e.payload[0].reverse() if e.is_reverse else e.payload[0] for e in chain]
        if len(segments) < 2 or abs(segments[0].a - segments[-1].b) > TOL:
            return None
        loops.append(Loop(segments, [e.payload[1] for e in chain]))
    if not 2 <= len(loops) <= 1536:
        return None
    roots, groups = [], []
    for loop in sorted(loops, key=lambda p: -p.area):
        for parent, group in zip(roots, groups):
            if parent.polygon.contains_properly(loop.polygon):
                group.append(loop)
                break
            if not parent.polygon.disjoint(loop.polygon):
                return None
        else:
            if len(roots) >= 96:
                return None
            roots.append(loop)
            groups.append([loop])
    if len(groups) < 2:
        return None
    plans, used = [], set()
    for group in groups:
        sheet = ezdxf.new(units=4)
        for loop in group:
            for ref in loop.refs:
                if ref in used:
                    return None
                used.add(ref)
                sheet.modelspace().add_entity(doc.entitydb[ref].copy())
        r = recognize(sheet, 1, name, flat_blank=True, direct_extrusion=True)
        if (r["status"] != "measured" or len(r["holes"]) != len(group)-1 or r.get("frames")
                or r.get("sideView") or r["markingEntities"]):
            return None
        part = r["part"]
        plans.append((r["origin"], dict(profile=part["profile"], program=part["program"],
                                         dimensions={"thickness": float(fields[0])})))
    return plans if len(used) == len(m) else None


def build_nest(doc, source, stage, core, freecad, pages_dir, digest):
    import cadquery as cq
    from verify_modeling import inspect_output
    plans = nested_blanks(doc, source.name)
    if not plans:
        return None
    x0, y0 = map(min, zip(*(origin for origin, _ in plans)))
    solids, checks = [], []
    # Exact repeats can share a kernel audit. Every placement is still
    # re-read from the final compound, including its internal wires.
    audited = {}
    for index, ((x, y), plan) in enumerate(plans):
        key = json.dumps(plan, allow_nan=False, sort_keys=True)
        if key not in audited:
            base = stage / f"blank-{index}"
            base.mkdir()
            path = base / "plan.json"
            path.write_text(key, encoding="utf-8")
            part = base / "model.step"
            build_step(plan, part, core)
            audit = audit_step(freecad, core, part, path)
            if audit["openings"] != len(plan["program"]["steps"]) - 1:
                raise ValueError("排版子件回读孔槽数不符")
            audited[key] = cq.importers.importStep(str(part)).solids().val(), audit
        shape, audit = audited[key]
        solids.append(shape.translate((x-x0, y-y0, 0)))
        checks.append(dict(originMm=[x, y], **audit))
    target = stage / "model.step"
    cq.exporters.export(cq.Compound.makeCompound(solids), str(target))
    result = inspect_output(stage)
    if result["solids"] != len(solids):
        raise ValueError("排版实体数量与原图不符")
    # A valid STEP may silently drop an inner wire or replace an arc by chords.
    def profile(solid):
        box = solid.BoundingBox()
        cap = cq.Workplane(obj=solid).faces(">Z").val()
        kinds = sorted((e.geomType(), round(e.Length(), 4), *(round(v, 4) for v in e.Center().toTuple()))
                       for e in cap.Edges())
        return [box.xmin, box.ymin, box.xmax, box.ymax, box.zlen], len(cap.Wires()), kinds
    remaining = [profile(part) for part in cq.importers.importStep(str(target)).solids().vals()]
    for part in solids:
        bounds, count, edges = profile(part)
        for j, (actual, n, kinds) in enumerate(remaining):
            if count == n and kinds == edges and max(abs(a-b) for a,b in zip(bounds, actual)) < .001:
                remaining.pop(j)
                break
        else:
            raise ValueError("合并排版后子件坐标、边界类型或内环数量不符")
    if pages_dir is not None:
        from prepare_inputs import prepare
        result["preparedSources"] = prepare(source.parent, pages_dir)["sources"]
    if sha256(source.read_bytes()).hexdigest() != digest:
        raise ValueError("建模时原排版图发生变化")
    thickness = plans[0][1]["dimensions"]["thickness"]
    assumptions = [f"按文件名厚度标记取 {thickness:g} mm，按独立外轮廓分别试算平板。"]
    record = history_record(core, source, digest)
    if (record.get("kind") == "nest" and record["thicknessMm"] == thickness
            and record.get("count") == len(solids) and record.get("areaMm2") == round(result["volume"]/thickness, 2)):
        assumptions.append("已按历史排版清单核对毫米单位、板厚、件数、板幅范围与材料利用率。")
    elif doc.units == 0:
        assumptions.append("原图未声明单位，按毫米试算。投产前确认比例。")
    openings = sum(it["openings"] for it in checks)
    result["sourceComparison"] = dict(
        status="reference", kind="assembly", method="nested_dxf", assumptions=assumptions,
        sourceSha256=digest, stepSha256=sha256(target.read_bytes()).hexdigest(), blanks=checks,
        originMm=[x0, y0], openings=openings,
        finding=f"参考排版。已逐件核对 {len(solids)} 件、{openings} 处孔槽与各件原图位置。" + "".join(assumptions))
    (stage / "source-review.json").write_text(json.dumps(result["sourceComparison"], ensure_ascii=False), encoding="utf-8")
    return {"eligible": True, **result}



def run(source: Path, stage: Path, core: Path, freecad: Path, flat_blank: bool,
        pages_dir: Path | None = None, folded=False, formed_only=False, reference_thickness=None, reference_marks=False) -> dict:
    if source.stat().st_size > 4 * 1024 * 1024:
        return {"eligible": False}
    digest = sha256(source.read_bytes()).hexdigest()
    import ezdxf

    doc = ezdxf.readfile(source)
    if folded:
        from model_folded_dxf import build_folded_dxf

        result = build_folded_dxf(doc, source, stage, core, pages_dir)
        if result is not None:
            if sha256(source.read_bytes()).hexdigest() != digest:
                raise ValueError("折弯原图在读取与交付之间发生变化")
            result["sourceComparison"]["sourceSha256"] = digest
            return result
    if formed_only:
        return {"eligible": False}
    history = history_record(core, source, digest) if flat_blank and reference_marks else None
    parsed = eligible_plan(doc, source, core, flat_blank, reference_thickness, reference_marks, history)
    if parsed is None:
        if flat_blank and reference_marks:
            result = build_nest(doc, source, stage, core, freecad, pages_dir, digest)
            if result:
                return result
        return {"eligible": False}
    model, markings, process_notes, assumption, locations = parsed
    from verify_modeling import inspect_output

    plan = stage / "plan.json"
    plan.write_text(json.dumps(model, allow_nan=False), encoding="utf-8")
    step = stage / "model.step"
    with ThreadPoolExecutor(max_workers=2) as pool:
        original = None
        if pages_dir is not None:
            from prepare_inputs import prepare

            original = pool.submit(prepare, source.parent, pages_dir)
        build_step(model, step, core)
        pending = pool.submit(audit_step, freecad, core, step, plan)
        result = inspect_output(stage)
        audit = pending.result()
        if original is not None:
            result["preparedSources"] = original.result()["sources"]
    if audit["openings"] != len(model["program"]["steps"]) - 1 or digest != sha256(source.read_bytes()).hexdigest():
        raise ValueError("原 DXF 不一致或比图结果不完整")
    if audit["comparison"].get("section") == 1:
        result["geometryProfile"] = {**result.get("geometryProfile",{}), "family":"flat_plate",
                                     "skinThicknessMm": model["dimensions"]["thickness"]}
        result["geometryProfile"].pop("detail",None)
    size = " × ".join(f"{number:.6f}".rstrip("0").rstrip(".") for number in audit["sizeMm"])
    result["sourceComparison"] = {
        **audit, "kind": "part", "method": "measured_dxf", "sourceSha256": digest,
        "markingEntities": markings,
        "stepSha256": sha256(step.read_bytes()).hexdigest(),
        "finding": (f"原 DXF 与交付 STEP 的完整切割轮廓、{audit['openings']} 个闭合内孔槽及板厚一致。"
                    f"实体尺寸 {size} mm。" + (f"已排除 {markings} 条划线或标线。" if markings else "")
                    + "".join(process_notes)),
    }
    if assumption:
        comparison = result["sourceComparison"]
        comparison.update(status="reference", assumptions=[assumption],
                          finding=f"参考模型。{assumption} 已回读完整外轮廓与 {audit['openings']} 个闭合内孔槽。"
                                  f"实体尺寸 {size} mm。" + "".join(process_notes))
        if locations:
            comparison["referenceMarkCirclesXYDiameterMm"] = locations
        (stage / "source-review.json").write_text(json.dumps(comparison, ensure_ascii=False), encoding="utf-8")
    return {"eligible": True, **result}


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("source", type=Path)
    cli.add_argument("stage", type=Path)
    cli.add_argument("core", type=Path)
    cli.add_argument("freecad", type=Path)
    cli.add_argument("--blank", action="store_true")
    cli.add_argument("--reference-thickness", type=float)
    cli.add_argument("--reference-marks", action="store_true")
    cli.add_argument("--pages", type=Path)
    cli.add_argument("--folded", action="store_true")
    cli.add_argument("--formed-only", action="store_true")
    args = cli.parse_args()
    try:
        result = run(args.source, args.stage, args.core, args.freecad, args.blank, args.pages, args.folded, args.formed_only, args.reference_thickness, args.reference_marks)
    except Exception as exc:
        result = {"ok": False, "error": str(exc)[:500]}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
