#!/usr/bin/env python3
"""Deterministic OpenCASCADE (OCP) surface repair CLI for XY Engineering Workbench."""

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

from OCP.Bnd import Bnd_Box
from OCP.BRep import BRep_Builder, BRep_Tool
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepBuilderAPI import (
    BRepBuilderAPI_MakeFace,
    BRepBuilderAPI_MakeSolid,
    BRepBuilderAPI_Sewing,
)
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepFill import BRepFill_Filling
from OCP.BRepGProp import BRepGProp
from OCP.BRepMesh import BRepMesh_IncrementalMesh
from OCP.BRepTools import BRepTools
from OCP.GeomAbs import GeomAbs_C0
from OCP.GProp import GProp_GProps
from OCP.IFSelect import IFSelect_RetDone
from OCP.IGESControl import IGESControl_Reader
from OCP.Interface import Interface_Static
from OCP.ShapeAnalysis import ShapeAnalysis_FreeBounds
from OCP.ShapeFix import (
    ShapeFix_FixSmallFace,
    ShapeFix_Shape,
    ShapeFix_Shell,
    ShapeFix_Solid,
    ShapeFix_Wireframe,
)
from OCP.ShapeUpgrade import ShapeUpgrade_UnifySameDomain
from OCP.STEPControl import (
    STEPControl_AsIs,
    STEPControl_Controller,
    STEPControl_Reader,
    STEPControl_Writer,
)
from OCP.StlAPI import StlAPI_Writer
from OCP.TopAbs import (
    TopAbs_EDGE,
    TopAbs_FACE,
    TopAbs_SHELL,
    TopAbs_SOLID,
    TopAbs_WIRE,
)
from OCP.TopExp import TopExp, TopExp_Explorer
from OCP.TopoDS import TopoDS, TopoDS_Compound, TopoDS_Shape
from OCP.TopTools import (
    TopTools_IndexedDataMapOfShapeListOfShape,
    TopTools_IndexedMapOfShape,
)


def _count_unique(shape: TopoDS_Shape, shape_type) -> int:
    smap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, shape_type, smap)
    return smap.Extent()


def _iter_unique(shape: TopoDS_Shape, shape_type) -> List[TopoDS_Shape]:
    smap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, shape_type, smap)
    return [smap.FindKey(i) for i in range(1, smap.Extent() + 1)]


def _count_free_and_non_manifold_edges(shape: TopoDS_Shape) -> Tuple[int, int]:
    edge_faces = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, edge_faces)
    free_edges = 0
    non_manifold_edges = 0
    for i in range(1, edge_faces.Extent() + 1):
        edge = TopoDS.Edge_s(edge_faces.FindKey(i))
        if BRep_Tool.Degenerated_s(edge):
            continue
        adj_count = edge_faces.FindFromIndex(i).Extent()
        if adj_count == 1:
            free_edges += 1
        elif adj_count > 2:
            non_manifold_edges += 1
    return free_edges, non_manifold_edges


def _count_wires(compound: TopoDS_Shape) -> int:
    if compound.IsNull():
        return 0
    count = 0
    exp = TopExp_Explorer(compound, TopAbs_WIRE)
    while exp.More():
        count += 1
        exp.Next()
    return count


def _face_area(face: TopoDS_Shape) -> float:
    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(face, props)
    return float(props.Mass())


def _shape_volume(shape: TopoDS_Shape) -> float:
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props)
    return float(props.Mass())


def _is_shell_closed(shell) -> bool:
    if shell.Closed():
        return True
    free_edges, _ = _count_free_and_non_manifold_edges(shell)
    face_count = _count_unique(shell, TopAbs_FACE)
    return face_count > 0 and free_edges == 0


def diagnose_shape(shape: TopoDS_Shape) -> Dict[str, Any]:
    """Compute topological and geometric diagnostics for a TopoDS_Shape."""
    if shape is None or shape.IsNull():
        raise ValueError("输入模型不包含有效几何体")

    solids = _count_unique(shape, TopAbs_SOLID)
    shell_shapes = _iter_unique(shape, TopAbs_SHELL)
    shells = len(shell_shapes)
    closed_shells = 0
    open_shells = 0
    for sh_shape in shell_shapes:
        sh = TopoDS.Shell_s(sh_shape)
        if _is_shell_closed(sh):
            closed_shells += 1
        else:
            open_shells += 1

    face_shapes = _iter_unique(shape, TopAbs_FACE)
    faces = len(face_shapes)
    edges = _count_unique(shape, TopAbs_EDGE)
    free_edges, non_manifold_edges = _count_free_and_non_manifold_edges(shape)

    fb = ShapeAnalysis_FreeBounds(shape)
    closed_loops = _count_wires(fb.GetClosedWires())
    open_loops = _count_wires(fb.GetOpenWires())

    small_faces = 0
    for f in face_shapes:
        if _face_area(f) < 1e-3:
            small_faces += 1

    valid = bool(BRepCheck_Analyzer(shape).IsValid())
    watertight = bool(solids >= 1 and free_edges == 0)

    sprops = GProp_GProps()
    BRepGProp.SurfaceProperties_s(shape, sprops)
    surface_area = round(float(sprops.Mass()), 6)

    volume = 0.0
    if solids >= 1:
        solid_shapes = _iter_unique(shape, TopAbs_SOLID)
        volume = round(sum(abs(_shape_volume(sol)) for sol in solid_shapes), 6)

    bbox = Bnd_Box()
    try:
        BRepBndLib.AddOptimal_s(shape, bbox)
    except Exception:
        BRepBndLib.Add_s(shape, bbox)

    if bbox.IsVoid():
        bbox_mm = {"x": 0.0, "y": 0.0, "z": 0.0}
    else:
        xmin, ymin, zmin, xmax, ymax, zmax = bbox.Get()
        bbox_mm = {
            "x": round(float(xmax - xmin), 6),
            "y": round(float(ymax - ymin), 6),
            "z": round(float(zmax - zmin), 6),
        }

    return {
        "solids": solids,
        "shells": shells,
        "closedShells": closed_shells,
        "openShells": open_shells,
        "faces": faces,
        "edges": edges,
        "freeEdges": free_edges,
        "nonManifoldEdges": non_manifold_edges,
        "freeLoops": {"closed": closed_loops, "open": open_loops},
        "smallFaces": small_faces,
        "valid": valid,
        "watertight": watertight,
        "volumeMm3": volume,
        "surfaceAreaMm2": surface_area,
        "bboxMm": bbox_mm,
    }


def _init_cad_units() -> None:
    """Force STEP/IGES cascade unit handling to millimeters (MM)."""
    STEPControl_Controller.Init_s()
    Interface_Static.SetCVal_s("xstep.cascade.unit", "MM")
    Interface_Static.SetCVal_s("write.step.unit", "MM")


def _read_shape(input_path: str) -> TopoDS_Shape:
    if not os.path.isfile(input_path):
        raise FileNotFoundError("待修复模型文件不存在")

    _init_cad_units()
    ext = os.path.splitext(input_path)[1].lower()
    if ext in (".step", ".stp"):
        reader = STEPControl_Reader()
        status = reader.ReadFile(input_path)
        if status != IFSelect_RetDone:
            raise ValueError("STEP 文件读取失败，请确认文件格式完整")
        roots = reader.TransferRoots()
        if roots <= 0:
            raise ValueError("STEP 文件中未包含可转换的几何实体")
        shape = reader.OneShape()
    elif ext in (".igs", ".iges"):
        reader = IGESControl_Reader()
        status = reader.ReadFile(input_path)
        if status != IFSelect_RetDone:
            raise ValueError("IGES 文件读取失败，请确认文件格式完整")
        roots = reader.TransferRoots()
        if roots <= 0:
            raise ValueError("IGES 文件中未包含可转换的几何实体")
        shape = reader.OneShape()
    elif ext in (".brep", ".brp"):
        shape = TopoDS_Shape()
        ok = BRepTools.Read_s(shape, input_path, BRep_Builder())
        if not ok:
            raise ValueError("BREP 文件读取失败，请确认文件格式完整")
    else:
        raise ValueError(f"不支持的模型格式：{ext or '无后缀'}，仅支持 STEP/IGES/BREP")

    if shape.IsNull() or _count_unique(shape, TopAbs_FACE) == 0:
        raise ValueError("输入模型不包含有效曲面或实体")
    return shape


def _parse_options(raw_options: str) -> Dict[str, Any]:
    try:
        parsed = json.loads(raw_options or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("修复参数 JSON 格式无效") from exc
    if not isinstance(parsed, dict):
        raise ValueError("修复参数必须为 JSON 对象")

    try:
        tol = float(parsed.get("sewingTolerance", 0.1))
    except (TypeError, ValueError) as exc:
        raise ValueError("缝合容差必须为有效数字") from exc
    if tol < 0.001 or tol > 5.0:
        raise ValueError("缝合容差必须在 0.001 ~ 5.0 mm 之间")

    try:
        max_hole_edges = int(parsed.get("maxHoleEdges", 24))
    except (TypeError, ValueError) as exc:
        raise ValueError("最大补洞边数必须为整数") from exc
    if max_hole_edges < 3 or max_hole_edges > 256:
        raise ValueError("最大补洞边数必须在 3 ~ 256 之间")

    return {
        "removeSmallFaces": bool(parsed.get("removeSmallFaces", True)),
        "sewFaces": bool(parsed.get("sewFaces", True)),
        "sewingTolerance": tol,
        "fillHoles": bool(parsed.get("fillHoles", True)),
        "maxHoleEdges": max_hole_edges,
        "unifySameDomain": bool(parsed.get("unifySameDomain", False)),
        "makeSolid": bool(parsed.get("makeSolid", True)),
    }


def _sew_shapes(shapes: List[TopoDS_Shape], tol: float) -> TopoDS_Shape:
    sew = BRepBuilderAPI_Sewing(tol)
    sew.SetNonManifoldMode(False)
    for item in shapes:
        if item is not None and not item.IsNull():
            sew.Add(item)
    sew.Perform()
    sewed = sew.SewedShape()
    if sewed is None or sewed.IsNull():
        return shapes[0]
    return sewed


def _wire_edges(wire) -> List[Any]:
    emap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(wire, TopAbs_EDGE, emap)
    edges = []
    for i in range(1, emap.Extent() + 1):
        edge = TopoDS.Edge_s(emap.FindKey(i))
        if not BRep_Tool.Degenerated_s(edge):
            edges.append(edge)
    return edges


def _try_make_hole_face(wire) -> Optional[TopoDS_Shape]:
    # Try planar face first
    try:
        mf = BRepBuilderAPI_MakeFace(wire, True)
        if mf.IsDone():
            face = mf.Face()
            if (
                face is not None
                and not face.IsNull()
                and _face_area(face) > 1e-6
                and BRepCheck_Analyzer(face).IsValid()
            ):
                return face
    except Exception:
        pass

    # Fallback to N-sided plate filling
    try:
        edges = _wire_edges(wire)
        if not edges:
            return None
        filling = BRepFill_Filling()
        for edge in edges:
            filling.Add(edge, GeomAbs_C0)
        filling.Build()
        if filling.IsDone():
            face = filling.Face()
            if (
                face is not None
                and not face.IsNull()
                and _face_area(face) > 1e-6
                and BRepCheck_Analyzer(face).IsValid()
            ):
                return face
    except Exception:
        pass

    return None


def _pack_shapes(shapes: List[TopoDS_Shape]) -> TopoDS_Shape:
    valid_shapes = [s for s in shapes if s is not None and not s.IsNull()]
    if not valid_shapes:
        raise ValueError("修复后未保留有效几何体")
    if len(valid_shapes) == 1:
        return valid_shapes[0]
    compound = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(compound)
    for item in valid_shapes:
        builder.Add(compound, item)
    return compound


def _build_solids_from_shape(shape: TopoDS_Shape) -> Tuple[TopoDS_Shape, int]:
    shells = _iter_unique(shape, TopAbs_SHELL)
    if not shells:
        return shape, 0

    result_items: List[TopoDS_Shape] = []
    solids_created = 0

    for sh_shape in shells:
        sh = TopoDS.Shell_s(sh_shape)
        sfs = ShapeFix_Shell(sh)
        sfs.Perform()
        fixed_shell = sfs.Shell()
        if fixed_shell is None or fixed_shell.IsNull():
            fixed_shell = sh

        if _is_shell_closed(fixed_shell):
            fixed_shell.Closed(True)
            ms = BRepBuilderAPI_MakeSolid(fixed_shell)
            if ms.IsDone():
                solid = ms.Solid()
                sf_solid = ShapeFix_Solid(solid)
                sf_solid.Perform()
                fixed_solid = sf_solid.Solid()
                if fixed_solid is not None and not fixed_solid.IsNull():
                    solid = fixed_solid
                if _shape_volume(solid) < 0:
                    solid.Reverse()
                if not BRepCheck_Analyzer(solid).IsValid():
                    sf_solid_retry = ShapeFix_Solid(solid)
                    sf_solid_retry.Perform()
                    retried = sf_solid_retry.Solid()
                    if retried is not None and not retried.IsNull():
                        solid = retried
                        if _shape_volume(solid) < 0:
                            solid.Reverse()
                result_items.append(solid)
                solids_created += 1
                continue

        result_items.append(fixed_shell)

    # Preserve stray faces that are not part of any shell
    shell_faces = TopTools_IndexedMapOfShape()
    for sh_shape in shells:
        TopExp.MapShapes_s(sh_shape, TopAbs_FACE, shell_faces)

    for face in _iter_unique(shape, TopAbs_FACE):
        if not shell_faces.Contains(face):
            result_items.append(face)

    return _pack_shapes(result_items), solids_created


def repair_shape(shape: TopoDS_Shape, opts: Dict[str, Any]) -> Tuple[TopoDS_Shape, List[Dict[str, Any]], int]:
    actions: List[Dict[str, Any]] = []
    holes_filled = 0
    tol = opts["sewingTolerance"]
    small_prec = min(tol, 1e-3)

    # Stage 1: Remove small/degenerate faces and clean wireframe
    if opts["removeSmallFaces"]:
        before_faces = _count_unique(shape, TopAbs_FACE)
        fsf = ShapeFix_FixSmallFace()
        fsf.Init(shape)
        fsf.SetPrecision(small_prec)
        fsf.Perform()
        candidate = fsf.Shape()
        if candidate is not None and not candidate.IsNull() and _count_unique(candidate, TopAbs_FACE) > 0:
            shape = candidate

        fw = ShapeFix_Wireframe(shape)
        fw.SetPrecision(small_prec)
        fw.FixSmallEdges()
        fw.FixWireGaps()
        candidate2 = fw.Shape()
        if candidate2 is not None and not candidate2.IsNull() and _count_unique(candidate2, TopAbs_FACE) > 0:
            shape = candidate2
        after_faces = _count_unique(shape, TopAbs_FACE)
        actions.append({
            "stage": "removeSmallFaces",
            "applied": True,
            "detail": f"微小面与短边清理（面数 {before_faces} -> {after_faces}）",
        })
    else:
        actions.append({"stage": "removeSmallFaces", "applied": False, "detail": "已跳过微小面清理"})

    # Stage 2: Base ShapeFix_Shape
    sfs = ShapeFix_Shape(shape)
    sfs.SetPrecision(min(tol, 0.05))
    sfs.Perform()
    candidate = sfs.Shape()
    if candidate is not None and not candidate.IsNull() and _count_unique(candidate, TopAbs_FACE) > 0:
        shape = candidate
    actions.append({"stage": "shapeFix", "applied": True, "detail": "完成基础拓扑与曲线边界修复"})

    # Stage 3: Sew faces
    if opts["sewFaces"]:
        before_free, _ = _count_free_and_non_manifold_edges(shape)
        shape = _sew_shapes([shape], tol)
        after_free, _ = _count_free_and_non_manifold_edges(shape)
        actions.append({
            "stage": "sewFaces",
            "applied": True,
            "detail": f"容差 {tol} mm 缝合破面（自由边 {before_free} -> {after_free}）",
        })
    else:
        actions.append({"stage": "sewFaces", "applied": False, "detail": "已跳过破面缝合"})

    # Stage 4: Fill closed holes / gaps
    if opts["fillHoles"]:
        fb = ShapeAnalysis_FreeBounds(shape)
        closed_wires = fb.GetClosedWires()
        patch_faces: List[TopoDS_Shape] = []
        skipped_wires = 0
        if not closed_wires.IsNull():
            exp_w = TopExp_Explorer(closed_wires, TopAbs_WIRE)
            while exp_w.More():
                wire = TopoDS.Wire_s(exp_w.Current())
                edges = _wire_edges(wire)
                if 0 < len(edges) <= opts["maxHoleEdges"]:
                    face = _try_make_hole_face(wire)
                    if face is not None:
                        patch_faces.append(face)
                    else:
                        skipped_wires += 1
                elif len(edges) > opts["maxHoleEdges"]:
                    skipped_wires += 1
                exp_w.Next()

        if patch_faces:
            shape = _sew_shapes([shape, *patch_faces], tol)
            holes_filled = len(patch_faces)

        detail = f"补齐 {holes_filled} 处闭合缺口"
        if skipped_wires:
            detail += f"，另有 {skipped_wires} 处环未自动补面"
        actions.append({"stage": "fillHoles", "applied": True, "detail": detail})
    else:
        actions.append({"stage": "fillHoles", "applied": False, "detail": "已跳过破洞补面"})

    # Stage 5: Unify same domain
    if opts["unifySameDomain"]:
        before_faces = _count_unique(shape, TopAbs_FACE)
        usd = ShapeUpgrade_UnifySameDomain(shape, True, True, True)
        usd.Build()
        unified = usd.Shape()
        if unified is not None and not unified.IsNull() and _count_unique(unified, TopAbs_FACE) > 0:
            shape = unified
        after_faces = _count_unique(shape, TopAbs_FACE)
        actions.append({
            "stage": "unifySameDomain",
            "applied": True,
            "detail": f"同域面合并（面数 {before_faces} -> {after_faces}）",
        })
    else:
        actions.append({"stage": "unifySameDomain", "applied": False, "detail": "未启用同域面合并"})

    # Stage 6: Make closed solid
    if opts["makeSolid"]:
        shape, solids_created = _build_solids_from_shape(shape)
        actions.append({
            "stage": "makeSolid",
            "applied": True,
            "detail": f"壳转闭合实体（生成实体 {solids_created} 个）",
        })
    else:
        actions.append({"stage": "makeSolid", "applied": False, "detail": "已跳过壳转实体"})

    return shape, actions, holes_filled


def _export_outputs(shape: TopoDS_Shape, output_dir: str) -> Dict[str, str]:
    os.makedirs(output_dir, exist_ok=True)
    step_path = os.path.join(output_dir, "repaired.step")
    stl_path = os.path.join(output_dir, "repaired.stl")
    report_path = os.path.join(output_dir, "report.json")

    writer = STEPControl_Writer()
    writer.Transfer(shape, STEPControl_AsIs)
    if writer.Write(step_path) != IFSelect_RetDone:
        raise RuntimeError("导出修复后的 STEP 文件失败")

    # Read-back verification
    verify_reader = STEPControl_Reader()
    if verify_reader.ReadFile(step_path) != IFSelect_RetDone or verify_reader.TransferRoots() <= 0:
        raise RuntimeError("导出的 STEP 文件回读校验失败")
    verified_shape = verify_reader.OneShape()
    if verified_shape.IsNull() or _count_unique(verified_shape, TopAbs_FACE) == 0:
        raise RuntimeError("导出的 STEP 文件不包含有效几何面")

    BRepMesh_IncrementalMesh(shape, 0.1, False, 0.5, True)
    stl_writer = StlAPI_Writer()
    if not stl_writer.Write(shape, stl_path):
        raise RuntimeError("导出 STL 网格文件失败")

    return {"step": step_path, "stl": stl_path, "report": report_path}


def _build_summary(before: Dict[str, Any], after: Dict[str, Any], holes_filled: int) -> str:
    if after["watertight"] and after["valid"]:
        return (
            f"修复完成：模型已闭合为有效实体（自由边 {before['freeEdges']} -> {after['freeEdges']}，"
            f"补洞 {holes_filled} 处，实体 {after['solids']} 个）。"
        )
    if after["freeEdges"] < before["freeEdges"] or holes_filled > 0:
        return (
            f"已完成几何修复：自由边从 {before['freeEdges']} 降至 {after['freeEdges']}，"
            f"补洞 {holes_filled} 处，当前实体 {after['solids']} 个。"
        )
    if after["valid"] and after["watertight"]:
        return "模型拓扑完整有效，已完成标准化清理与重导出。"
    return (
        f"已完成修复处理：当前自由边 {after['freeEdges']} 条、开放壳 {after['openShells']} 个，"
        f"若仍有局部大缺口可尝试增大缝合容差。"
    )


def _evaluate_health(after: Dict[str, Any], opts: Dict[str, Any]) -> Tuple[int, List[str]]:
    score = 100
    warnings: List[str] = []

    if not after["valid"]:
        score -= 25
        warnings.append("BRep 拓扑校验存在异常，建议在三维 CAD 软件中复核局部自交或退化边。")

    if after["freeEdges"] > 0:
        score -= min(35, max(5, after["freeEdges"] * 5))
        warnings.append(
            f"仍存在 {after['freeEdges']} 条自由边未缝合，可尝试适当增大缝合容差（当前 {opts['sewingTolerance']} mm）。"
        )

    if after["openShells"] > 0:
        score -= min(20, after["openShells"] * 10)
        warnings.append(f"尚有 {after['openShells']} 个开放壳未能闭合为实体。")

    if after["freeLoops"]["open"] > 0:
        score -= min(15, after["freeLoops"]["open"] * 5)
        warnings.append(
            f"检测到 {after['freeLoops']['open']} 处非闭合自由边界链，需人工修补大缺口或局部曲面延伸。"
        )

    if after["freeLoops"]["closed"] > 0:
        score -= min(15, after["freeLoops"]["closed"] * 5)
        warnings.append(
            f"检测到 {after['freeLoops']['closed']} 处闭合自由边界环未补齐，可尝试调大最大补洞边数（当前 {opts['maxHoleEdges']}）。"
        )

    if after["nonManifoldEdges"] > 0:
        score -= min(15, after["nonManifoldEdges"] * 5)
        warnings.append(
            f"存在 {after['nonManifoldEdges']} 条非流形边（邻接面数 > 2），建议排查重叠面或共面干涉。"
        )

    if after["smallFaces"] > 0:
        score -= min(10, after["smallFaces"] * 2)
        warnings.append(f"仍包含 {after['smallFaces']} 个面积小于 1e-3 mm² 的微小面。")

    if after["solids"] == 0:
        score -= 15
        warnings.append("当前未生成闭合实体（仅含曲面壳），请确认是否启用「壳转闭合实体」。")

    health_score = max(0, min(100, int(round(score))))
    return health_score, warnings


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic CAD surface repair CLI")
    parser.add_argument("--input", required=True, help="Input CAD file path (.step/.stp/.igs/.iges/.brep/.brp)")
    parser.add_argument("--output-dir", required=True, help="Output directory")
    parser.add_argument("--options", default="{}", help="JSON repair options")
    args = parser.parse_args()

    try:
        _init_cad_units()
        opts = _parse_options(args.options)
        shape = _read_shape(args.input)
        before = diagnose_shape(shape)
        repaired_shape, actions, holes_filled = repair_shape(shape, opts)
        after = diagnose_shape(repaired_shape)
        paths = _export_outputs(repaired_shape, args.output_dir)
        health_score, warnings = _evaluate_health(after, opts)

        status = "watertight" if after["watertight"] else ("improved" if after["freeEdges"] < before["freeEdges"] or holes_filled > 0 else "processed")
        report = {
            "status": status,
            "summary": _build_summary(before, after, holes_filled),
            "healthScore": health_score,
            "warnings": warnings,
            "before": before,
            "after": after,
            "actions": actions,
            "holesFilled": holes_filled,
            "options": opts,
        }
        with open(paths["report"], "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)

        print(json.dumps(report, ensure_ascii=False))
        return 0
    except Exception as exc:
        err_msg = str(exc) or "曲面修复处理失败"
        # Strip any accidental local filesystem paths from error text
        if ":\\" in err_msg or ":/" in err_msg:
            err_msg = "曲面修复处理失败，请检查模型文件是否完整"
        print(json.dumps({"status": "error", "error": err_msg}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
