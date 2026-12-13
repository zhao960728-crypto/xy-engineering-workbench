#!/usr/bin/env python3
"""
Assembly blanking splitter & sheet-metal unfolder using OpenCASCADE (OCP) and ezdxf.

CLI:
  python split_assembly.py --input <in_file> --output-dir <dir> --options <json_str>

Outputs on the last line of stdout a single JSON summary object.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import mmap
import os
import re
import sys
import zipfile
from bisect import bisect_left, bisect_right, insort_right
from collections import Counter, deque
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import nullcontext
from dataclasses import dataclass
from itertools import permutations, product
from multiprocessing import get_context
from operator import itemgetter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from OCP.BinTools import BinTools, BinTools_FormatVersion_CURRENT
from OCP.Bnd import Bnd_OBB, Bnd_Box
from OCP.BRep import BRep_Builder, BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Section
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepBuilderAPI import (
    BRepBuilderAPI_MakeFace,
    BRepBuilderAPI_MakeSolid,
    BRepBuilderAPI_Sewing,
    BRepBuilderAPI_Transform,
)
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepClass import BRepClass_FaceClassifier
from OCP.BRepClass3d import BRepClass3d_SolidClassifier
from OCP.BRepGProp import BRepGProp, BRepGProp_Face
from OCP.BRepLib import BRepLib
from OCP.BRepMesh import BRepMesh_IncrementalMesh
from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
from OCP.BRepTools import BRepTools, BRepTools_WireExplorer
from OCP.ShapeAnalysis import ShapeAnalysis_FreeBounds
from OCP.ShapeFix import ShapeFix_Shell
from OCP.GCPnts import GCPnts_UniformDeflection
from OCP.GC import GC_MakeCircle
from OCP.Geom import Geom_CylindricalSurface, Geom_Plane
from OCP.GeomAdaptor import GeomAdaptor_Surface
from OCP.GeomAbs import (
    GeomAbs_BSplineSurface,
    GeomAbs_Circle,
    GeomAbs_Cone,
    GeomAbs_Cylinder,
    GeomAbs_Line,
    GeomAbs_Plane,
    GeomAbs_SurfaceOfExtrusion,
    GeomAbs_SurfaceOfRevolution,
    GeomAbs_Torus,
)
from OCP.gp import gp_Pln, gp_Ax1, gp_Ax3, gp_Dir, gp_Pnt, gp_Pnt2d, gp_Trsf, gp_Vec, gp_XYZ
from OCP.GProp import GProp_GProps
from OCP.IFSelect import IFSelect_RetDone
from OCP.IGESControl import IGESControl_Reader
from OCP.Interface import Interface_Static
from OCP.Message import Message
from OCP.OSD import OSD_ThreadPool
from OCP.STEPCAFControl import STEPCAFControl_Reader
from OCP.STEPControl import (
    STEPControl_AsIs,
    STEPControl_Controller,
    STEPControl_Reader,
    STEPControl_Writer,
)
from OCP.TCollection import TCollection_AsciiString, TCollection_ExtendedString
from OCP.TDataStd import TDataStd_Name
from OCP.TDF import TDF_Label, TDF_LabelSequence, TDF_Tool
from OCP.TDocStd import TDocStd_Document
from OCP.TopAbs import (
    TopAbs_EDGE,
    TopAbs_FACE,
    TopAbs_COMPOUND,
    TopAbs_COMPSOLID,
    TopAbs_IN,
    TopAbs_ON,
    TopAbs_OUT,
    TopAbs_VERTEX,
    TopAbs_REVERSED,
    TopAbs_SHELL,
    TopAbs_SOLID,
    TopAbs_WIRE,
)
from OCP.TopExp import TopExp
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS, TopoDS_Face, TopoDS_Iterator, TopoDS_Shape
from OCP.TopTools import (
    TopTools_HSequenceOfShape,
    TopTools_IndexedDataMapOfShapeListOfShape,
    TopTools_IndexedMapOfShape,
)
from OCP.XCAFApp import XCAFApp_Application
from OCP.XCAFDoc import XCAFDoc_DocumentTool


TOL_LEN = 0.05
TOL_NORM = 0.999
VOLUME_ABS_TOL = 0.001
VOLUME_REL_TOL = 0.00001
CLINCH_NUT_RE = re.compile(r"^(?:CLS|CLSS|CLA|SP|S|SS)[ -]M\d+(?:\.\d+)?(?:[-_. ]|$)", re.IGNORECASE)
FASTENER_NAME_RE = re.compile(
    r"(?<![a-z])(?:bolt|screw|nut|washer|rivet|pin|stud|standoff|fastener|circlip)(?![a-z])|"
    r"(?:螺栓|螺母|螺柱|垫片|垫圈|螺钉|螺丝|铆钉|销钉|紧固件|卡簧)(?![ _-]*(?:[板座孔位架套盒罩槽]|支架|安装|固定板|定位板))|"
    r"(?<![a-z0-9])(?:din[- _]?(?:912|931|933|934|125)|"
    r"iso[- _]?(?:4014|4017|4032|4762|7089)|gb[- /_]?t?[- _]?(?:70(?:\.\d+)?|578[23]|6170))(?!\d)",
    re.IGNORECASE,
)
GENERIC_NAME_RE = re.compile(
    r"^(?:solid|compound|shell|part|body|shape|open\s*cascade.*|step.*|unnamed|none|=>\[\d+(?::\d+)*\])$",
    re.IGNORECASE,
)
MECHANICAL_NAME_PATTERNS = {
    "bearing_component": r"(?<![a-z])bearing(?![a-z]|[ _-]*(?:holder|plate|block|housing|bracket))|"
                         r"轴承(?!座|支架|安装|盖|压板|端盖|托架|固定板|挡板|垫板)|(?<![a-z0-9])gb[- /_]?t?[- _]?292(?!\d)",
    "seal": r"(?<![a-z])seal(?![a-z]|[ _-]*(?:plate|holder|cover))|(?:油封|密封圈|密封条|O形圈)(?!座|盖|槽|压板|安装)",
    "sleeve": r"(?<![a-z])bushing(?![a-z])|轴套|间隔环|间隔套",
    "drivetrain": r"(?<![a-z])(?:pulley|gear|spindle|shaft)(?![a-z]|[ _-]*(?:plate|holder|cover|box))|"
                  r"齿轮(?!箱|罩|板|安装)|(?:阶梯轴|传动轴|主轴|长轴|销轴)(?!座|箱|罩|孔|板|支架|安装)",
    "electrical_device": r"(?:显示屏|显示器|触摸屏|变频器|断路器|接触器|开关电源|伺服驱动器)"
                         r"(?=$|[ _.-]*\d+$|[ _.-]*(?:总成|组件)$)",
    "purchased_hardware": r"(?<![a-z])(?:hinge|latch|handle)(?![a-z]|[ _-]*(?:plate|mount|bracket))|"
                          r"(?:铰链|合页|锁具|门把手|气弹簧)(?![ _-]*(?:安装|支架|固定板|连接板|加强板|底板|主体|本体|垫片|板|座|孔|槽))",
}
PROFILE_NAME_RE = re.compile(
    r"方管|矩形管|圆管|无缝管|焊管|角钢|角铁|槽钢|工字钢|[CHILTU]\s*型钢|挤压型材|铝型材|"
    r"\b(?:[RCS]HS|HSS|angle stock|extruded profile|c-channel|structural tube)\b",
    re.IGNORECASE,
)
DRAWING_PART_NUMBER_RE = re.compile(r"^(P\d{3,})(?=$|[_\s.-])", re.IGNORECASE)
NAME_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]")
STEP_PRODUCT_RE = re.compile(rb"PRODUCT\s*\(\s*'((?:[^']|'')*)'")

CATEGORY_LABELS = {
    "sheet_metal": "钣金件",
    "profile": "型材结构件",
    "fastener": "紧固件",
    "other": "其他机械件",
}
PART_DETAILS = {
    "electrical_device": ("电气元件", "按型号及安装接口核对外购件"),
    "bent_rod": ("弯圆杆", "按中心线估算用料，弯曲伸长和端部余量按工艺调整"),
    "closed_profile": ("闭口型材", "型材定尺切断，端切、钻孔按零件图"),
    "hex_sleeve": ("六角通孔件", "实测对边、高度和通孔，螺纹及标准号按明细核对"),
    "angle_stock": ("L 形型材", "同截面角材定尺，端切与钻孔按原件核对"),
    "named_profile": ("等截面型材", "型材定尺切断，端切、钻孔按零件图"),
    "profile_candidate": ("长条件", "核对母材截面及端部加工"),
    "identified_fastener": ("紧固件", "按明细核对标准号、规格和安装方式"),
    "press_fastener": ("压铆紧固件", "按具体系列核对底孔、板厚和压铆方向"),
    "bearing_component": ("轴承或轴承内部件", "按装配层级核对轴承型号和成套采购数量"),
    "seal": ("密封件", "按图核对截面、材料和装配压缩量"),
    "sleeve": ("轴套或隔圈", "核对内外径、端面和配合公差"),
    "drivetrain": ("轴或传动件", "核对回转基准、配合、键槽或齿形"),
    "turned_part": ("阶梯回转件", "核对车削基准、台肩和径向加工"),
    "rotational_part": ("环件或套筒", "核对采购规格、管料或车削工艺"),
    "cut_plate": ("平板配裁件", "1:1 净料外形，按材质和零件图选择切割工艺"),
    "bent_plate": ("折弯件", "切割后成形，展开按任务 K 因子计算"),
    "curved_plate": ("圆弧钣金件", "核对卷弯或模具成形，展开按任务 K 因子计算"),
    "formed_plate": ("曲面成形件", "核对冲压、拉伸或其他成形工艺及原始坯料"),
    "nonprismatic_plate": ("需确认加工的板件", "核对两面轮廓、台阶、沉孔与加工基准"),
    "referenced_sheet": ("原工艺图下料件", "按原图切割和成形"),
    "purchased_hardware": ("采购件", "按原清单采购及装配"),
    "filter_stock": ("滤材配裁件", "按原清单规格配裁"),
    "sharp_sheet": ("尖角板件", "有明确板厚和转角，内 R 与折弯扣除按工艺图"),
    "tube_frame": ("熔合圆管架", "管径、壁厚与圆柱段可测，分件按接合面或原装配"),
    "round_tube_member": ("圆管分件", "按拆分档案的成品 STEP 加工端口"),
    "compound_forming": ("复合曲率成形件", "按成形工序及坯料图下料"),
}
REVIEW_LABELS = {
    "source": "缺少原图依据",
    "process": "需确认工艺",
    "program": "展开算法待核",
}
REVIEW_SOURCES = {
    "needs_repair": "source",
    "single_body_assembly": "source",
    "cyclic_bends": "source",
    "cut_sides_differ": "process",
    "non_prismatic_plate": "process",
    "self_intersection": "process",
}


class BlankingError(Exception):
    """Domain error with user-safe message (no absolute local paths)."""


def silence_ocp_messenger() -> None:
    try:
        printers = Message.DefaultMessenger_s().Printers()
        printers.Clear()
    except Exception:
        pass


def init_step_units() -> None:
    STEPControl_Controller.Init_s()
    Interface_Static.SetCVal_s("xstep.cascade.unit", "MM")
    Interface_Static.SetCVal_s("write.step.unit", "MM")


def sanitize_filename(name: str, fallback: str = "part") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(name or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = cleaned.strip("._ ")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > 40:
        cleaned = cleaned[:40].rstrip("._ ")
    return cleaned or fallback


def format_thickness(t: float) -> str:
    s = f"{t:.3f}".rstrip("0").rstrip(".")
    return s or "0"


def _decode_step_label(name: str) -> str:
    # Some translators replace ISO 10303 escape delimiters with underscores.
    def decode(match):
        codec = "utf-16-be" if match[1] == "2" else "utf-32-be"
        try:
            decoded = bytes.fromhex(match[2]).decode(codec)
        except (UnicodeError, ValueError):
            return match[0]
        return decoded if decoded.isprintable() else match[0]

    return re.sub(r"_X([24])_([0-9A-Fa-f]{4,4096})_X0_", decode, name)


def _label_name(label: TDF_Label) -> str:
    attr = TDataStd_Name()
    if label.FindAttribute(TDataStd_Name.GetID_s(), attr):
        name = TCollection_AsciiString(attr.Get()).ToCString() or ""
        # Some STEP writers store UTF-8 product labels as Latin-1 characters.
        # Try recovery before removing C1 controls, which may be UTF-8 bytes.
        if any(ord(char) >= 128 for char in name):
            try:
                recovered = name.encode("latin-1").decode("utf-8")
            except UnicodeError:
                recovered = name
            if any("\u3400" <= char <= "\u9fff" for char in recovered):
                name = recovered
        return NAME_CONTROL_RE.sub(" ", _decode_step_label(name)).strip()
    return ""


def _label_entry(label: TDF_Label) -> str:
    s = TCollection_AsciiString()
    TDF_Tool.Entry_s(label, s)
    return s.ToCString()


def _choose_name(comp_name: str, ref_name: str, fallback: str) -> str:
    for cand in (ref_name, comp_name):
        c = (cand or "").strip()
        if c and not GENERIC_NAME_RE.match(c):
            return c
    return fallback


@dataclass
class AssemblyBody:
    name: str
    shape: TopoDS_Shape
    is_solid: bool
    solid_key: Optional[bytes] = None
    quantity: int = 1
    auxiliary_shells: int = 0


def _exact_solid_key(shape: TopoDS_Shape) -> Optional[bytes]:
    """Fingerprint the full binary B-rep, including trims, at native precision."""
    try:
        location = shape.Location()
        if not location.IsIdentity():
            transform = location.Transformation()
            if transform.ScaleFactor() == 1.0 and not transform.IsNegative():
                shape = shape.Located(TopLoc_Location())
        buffer = io.BytesIO()
        BinTools.Write_s(shape, buffer, False, False, BinTools_FormatVersion_CURRENT)
        view = buffer.getbuffer()
        return hashlib.sha256(view).digest() if len(view) else None
    except RuntimeError:
        return None


def _valid_solid(shape: TopoDS_Shape, solid: TopoDS_Shape) -> bool:
    shells = TopoDS_Iterator(solid)
    face_count = 0
    while shells.More():
        face_count += shells.Value().NbChildren()
        shells.Next()
    return BRepCheck_Analyzer(shape, True, face_count >= 64).IsValid()


def _is_fastener_name(name):
    if CLINCH_NUT_RE.search(name):
        return True
    # A bracket with a screw hole is still a bracket.
    for match in FASTENER_NAME_RE.finditer(name):
        if not re.match(r"[ _-]*(?:(?:mounting|support)[ _-]*)?(?:plate|bracket|holder|housing|hole|cover|block)\b",
                        name[match.end():], re.I):
            return True
    return False


def _is_cosmetic_thread(shell, solid):
    """Verify a zero-thickness thread representation against a coaxial bore in its own solid."""
    faces = compute_signature(shell, False, (0, 0, 0))
    cylinders = _extract_cylinders(faces)
    if not cylinders or len(cylinders) != faces.face_count:
        return False
    overlay = cylinders[0]
    if (not math.tau - 0.2 <= sum(c["angle"] for c in cylinders) <= math.tau + 0.01 or
            any(not _coaxial(c, overlay) or abs(c["radius"] - overlay["radius"]) > 0.01 or
                abs(c["ax_lo"] - overlay["ax_lo"]) > TOL_LEN or abs(c["ax_hi"] - overlay["ax_hi"]) > TOL_LEN
                for c in cylinders)):
        return False
    radius, height, axis = overlay["radius"], overlay["height"], overlay["axis_dir"]
    if height <= 0.05:
        return False
    body = compute_signature(solid, True, (0, 0, 0))
    bores = [c for c in _extract_cylinders(body) if c["is_inner"] and _coaxial(c, overlay)
             and 0.01 < radius - c["radius"] <= 0.3 * radius and
             min(c["ax_hi"], overlay["ax_hi"]) - max(c["ax_lo"], overlay["ax_lo"]) >= 0.6 * height]
    if not bores:
        return False
    axis_point = overlay["axis_pt"] - (overlay["axis_pt"] @ axis) * axis
    radial = overlay["mid_radial"]
    tangent = np.cross(axis, radial)
    classifier = BRepClass3d_SolidClassifier(solid)
    for fraction, angle in product((0.25, 0.5, 0.75), np.linspace(0, math.tau, 8, endpoint=False)):
        point = axis_point + (overlay["ax_lo"] + fraction * height) * axis
        point += radius * (math.cos(angle) * radial + math.sin(angle) * tangent)
        classifier.Perform(gp_Pnt(*point), 1e-5)
        if classifier.State() not in (TopAbs_IN, TopAbs_ON):
            return False
    return True


def _thread_fastener_definition(shape, solid_validity):
    children = TopoDS_Iterator(shape)
    solids, shells = [], []
    while children.More():
        child = children.Value()
        kind = child.ShapeType()
        if kind == TopAbs_SOLID:
            solids.append(child)
        elif kind == TopAbs_SHELL and not BRep_Tool.IsClosed_s(child):
            shells.append(child)
        else:
            return []
        children.Next()
    if len(solids) != 1 or not shells:
        return []
    solid, = solids
    try:
        bodies = _extract_solids_or_shells(solid, "", solid_validity)
        if not bodies[0].is_solid or not all(_is_cosmetic_thread(shell, solid) for shell in shells):
            return []
    except RuntimeError:
        return []
    bodies[0].auxiliary_shells = len(shells)
    return bodies


def _extract_solids_or_shells(
    shape: TopoDS_Shape, base_name: str, solid_validity: Dict[bytes, bool]
) -> List[AssemblyBody]:
    bodies: List[AssemblyBody] = []

    def collect(body: TopoDS_Shape) -> None:
        kind = body.ShapeType()
        if kind == TopAbs_SOLID:
            solid_key = _exact_solid_key(body)
            if solid_key is not None and solid_key in solid_validity:
                valid = solid_validity[solid_key]
            else:
                valid = _valid_solid(body, body)
                if solid_key is not None:
                    solid_validity[solid_key] = valid
            repaired_key = solid_key if valid else None
            if not valid:
                shells = TopTools_IndexedMapOfShape()
                TopExp.MapShapes_s(body, TopAbs_SHELL, shells)
                if shells.Extent() == 1:
                    repaired, closed = try_heal_shell_to_solid(TopoDS.Shell_s(shells.FindKey(1)), cap_declared_solid=True)
                    if closed:
                        body, valid = repaired, True
                        repaired_key = _exact_solid_key(body)
            bodies.append(AssemblyBody("", body, valid, repaired_key))
        elif kind == TopAbs_SHELL:
            repaired, valid = try_heal_shell_to_solid(TopoDS.Shell_s(body))
            bodies.append(AssemblyBody("", repaired, valid))
        elif kind == TopAbs_FACE:
            bodies.append(AssemblyBody("", body, False))
        elif kind in (TopAbs_COMPOUND, TopAbs_COMPSOLID):
            children = TopoDS_Iterator(body)
            while children.More():
                collect(children.Value())
                children.Next()

    collect(shape)
    for i, body in enumerate(bodies, 1):
        body.name = base_name if len(bodies) == 1 else f"{base_name}_{i}"
    return bodies


def try_heal_shell_to_solid(shell: Any, *, cap_declared_solid: bool = False) -> Tuple[TopoDS_Shape, bool]:
    """Attempt lightweight sewing & shell-to-solid healing for open shells."""
    try:
        sew = BRepBuilderAPI_Sewing(0.05)
        sew.Add(shell)
        sew.Perform()
        sewn = sew.SewedShape()
        shmap = TopTools_IndexedMapOfShape()
        TopExp.MapShapes_s(sewn, TopAbs_SHELL, shmap)
        if shmap.Extent() != 1:
            return shell, False
        candidate = TopoDS.Shell_s(shmap.FindKey(1))
        fixer = ShapeFix_Shell(candidate)
        fixer.Perform()
        fixed_shell = fixer.Shell()

        fb = ShapeAnalysis_FreeBounds(fixed_shell)
        closed, opened = fb.GetClosedWires(), fb.GetOpenWires()
        if closed.NbChildren() or opened.NbChildren():
            # A standalone shell may deliberately represent a surface. Only a declared
            # solid with one planar free loop provides evidence of a missing face.
            if not cap_declared_solid or opened.NbChildren() or closed.NbChildren() != 1 or fixed_shell.NbChildren() < 4:
                return fixed_shell, False
            wire = TopoDS.Wire_s(TopoDS_Iterator(closed).Value())
            patch = BRepBuilderAPI_MakeFace(wire, True)
            if not patch.IsDone():
                return fixed_shell, False
            combined = BRepBuilderAPI_Sewing(TOL_LEN)
            combined.Add(fixed_shell)
            combined.Add(patch.Face())
            combined.Perform()
            patched = combined.SewedShape()
            if patched.IsNull() or patched.ShapeType() != TopAbs_SHELL or not BRep_Tool.IsClosed_s(patched):
                return fixed_shell, False
            fixer = ShapeFix_Shell(TopoDS.Shell_s(patched))
            fixer.Perform()
            fixed_shell = fixer.Shell()

        mk_solid = BRepBuilderAPI_MakeSolid(fixed_shell)
        if not mk_solid.IsDone():
            return fixed_shell, False
        solid = mk_solid.Solid()
        BRepLib.OrientClosedSolid_s(solid)
        vp = GProp_GProps()
        BRepGProp.VolumeProperties_s(solid, vp)
        if float(vp.Mass()) <= 1e-6 or not BRepCheck_Analyzer(solid).IsValid():
            return fixed_shell, False
        return solid, True
    except Exception:
        return shell, False


def load_assembly_instances(input_path: Path, progress=None) -> List[AssemblyBody]:
    """Read local-coordinate bodies and count repeated assembly occurrences."""
    ext = input_path.suffix.lower()
    if not input_path.is_file():
        raise BlankingError("输入模型文件不存在")

    if ext in (".step", ".stp"):
        instances = _load_step_xcaf(input_path, progress)
        if instances:
            return instances
        reader = STEPControl_Reader()
        status = reader.ReadFile(str(input_path))
        if status != IFSelect_RetDone:
            raise BlankingError("STEP 模型读取失败，请确认文件未损坏")
        reader.TransferRoots()
        shape = reader.OneShape()
        if shape.IsNull():
            raise BlankingError("STEP 模型中未检测到有效几何")
        instances = _extract_solids_or_shells(shape, input_path.stem or "Part", {})
        if not instances:
            raise BlankingError("模型中未检测到可拆分的实体或壳体")
        return instances

    if ext in (".igs", ".iges"):
        reader = IGESControl_Reader()
        status = reader.ReadFile(str(input_path))
        if status != IFSelect_RetDone:
            raise BlankingError("IGES 模型读取失败，请确认文件未损坏")
        reader.TransferRoots()
        shape = reader.OneShape()
        if shape.IsNull():
            raise BlankingError("IGES 模型中未检测到有效几何")
        instances = _extract_solids_or_shells(shape, input_path.stem or "Part", {})
        if not instances:
            raise BlankingError("模型中未检测到可拆分的实体或壳体")
        return instances

    if ext in (".brep", ".brp"):
        shape = TopoDS_Shape()
        builder = BRep_Builder()
        if not BRepTools.Read_s(shape, str(input_path), builder) or shape.IsNull():
            raise BlankingError("BREP 模型读取失败，请确认文件未损坏")
        instances = _extract_solids_or_shells(shape, input_path.stem or "Part", {})
        if not instances:
            raise BlankingError("模型中未检测到可拆分的实体或壳体")
        return instances

    raise BlankingError("不支持的模型格式，仅支持 STEP/IGES/BREP")


def _has_legacy_chinese_names(input_path: Path) -> bool:
    """Check raw STEP product labels before OCCT interprets them as UTF-8."""
    with input_path.open("rb") as file:
        if os.fstat(file.fileno()).st_size == 0:
            return False
        with mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
            names = [match[1] for match in STEP_PRODUCT_RE.finditer(data) if not match[1].isascii()]
    if not names:
        return False
    try:
        for name in names:
            name.decode("utf-8")
        return False
    except UnicodeDecodeError:
        try:
            decoded = [raw.decode("gbk") for raw in names]
        except UnicodeDecodeError:
            return False
        return any(re.search(r"[\u3400-\u9fff]{2,}", name) for name in decoded)


def _load_step_xcaf(input_path: Path, progress=None) -> List[AssemblyBody]:
    app = XCAFApp_Application.GetApplication_s()
    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    app.NewDocument(TCollection_ExtendedString("MDTV-XCAF"), doc)
    reader = STEPCAFControl_Reader()
    reader.SetNameMode(True)
    reader.SetColorMode(False)
    reader.SetLayerMode(False)
    reader.SetPropsMode(False)
    reader.SetSHUOMode(False)
    reader.SetGDTMode(False)
    reader.SetViewMode(False)
    reader.SetMatMode(False)
    page = "read.step.codepage"
    previous_page = Interface_Static.IVal_s(page)
    try:
        if _has_legacy_chinese_names(input_path):
            Interface_Static.SetCVal_s(page, "GB")
        status = reader.ReadFile(str(input_path))
        if status != IFSelect_RetDone:
            raise BlankingError("STEP 模型读取失败，请确认文件未损坏")
        if progress:
            progress("transfer")
        if not reader.Transfer(doc):
            return []
    finally:
        Interface_Static.SetIVal_s(page, previous_page)

    st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    free = TDF_LabelSequence()
    st.GetFreeShapes(free)
    if free.Length() == 0:
        return []
    if progress:
        progress("bodies")

    bodies_by_definition: Dict[str, Tuple[List[AssemblyBody], str, str]] = {}
    counts_by_assembly: Dict[str, Counter[Tuple[str, str]]] = {}
    solid_validity: Dict[bytes, bool] = {}

    def count_bodies(label: TDF_Label, comp_name: str, trail: Tuple[str, ...]) -> Tuple[Counter[Tuple[str, str]], bool]:
        target = label
        if st.IsReference_s(label):
            ref = TDF_Label()
            if st.GetReferredShape_s(label, ref):
                target = ref
        entry = _label_entry(target)
        if entry in trail:
            return Counter(), False
        if entry in counts_by_assembly:
            return counts_by_assembly[entry], True
        ref_name = bodies_by_definition[entry][1] if entry in bodies_by_definition else _label_name(target)
        is_assembly = st.IsAssembly_s(target)
        if _is_fastener_name(ref_name):
            if entry not in bodies_by_definition:
                definition = st.GetShape_s(target)
                bodies = (_thread_fastener_definition(definition, solid_validity)
                          if not definition.IsNull() and definition.ShapeType() == TopAbs_COMPOUND else [])
                if bodies:
                    bodies_by_definition[entry] = (bodies, ref_name, ref_name)
            if entry in bodies_by_definition:
                return Counter({(entry, ref_name): 1}), True

        if is_assembly:
            comps = TDF_LabelSequence()
            st.GetComponents_s(target, comps, False)
            if comps.Length() > 0:
                counts = Counter()
                acyclic = True
                next_trail = trail + (entry,)
                for idx in range(1, comps.Length() + 1):
                    child = comps.Value(idx)
                    child_counts, child_acyclic = count_bodies(child, _label_name(child), next_trail)
                    counts.update(child_counts)
                    acyclic = acyclic and child_acyclic
                if acyclic:
                    counts_by_assembly[entry] = counts
                return counts, acyclic

        if entry not in bodies_by_definition:
            shape = st.GetShape_s(target)
            bodies = [] if shape.IsNull() else _extract_solids_or_shells(shape, "", solid_validity)
            bodies_by_definition[entry] = (bodies, ref_name, f"Part_{len(bodies_by_definition) + 1}")
        bodies, ref_name, fallback = bodies_by_definition[entry]
        return (Counter({(entry, _choose_name(comp_name, ref_name, fallback)): 1}) if bodies else Counter()), True

    counts = Counter()
    for i in range(1, free.Length() + 1):
        lbl = free.Value(i)
        root_counts, _ = count_bodies(lbl, _label_name(lbl), ())
        counts.update(root_counts)

    return [AssemblyBody(name + body.name, body.shape, body.is_solid, body.solid_key, quantity, body.auxiliary_shells)
            for (entry, name), quantity in counts.items() for body in bodies_by_definition[entry][0]]


def _mesh_pca_obb(shape: TopoDS_Shape) -> Tuple[np.ndarray, Tuple[np.ndarray, np.ndarray, np.ndarray], Tuple[float, float, float]]:
    BRepMesh_IncrementalMesh(shape, 0.5, False, 0.5)
    pts_list: List[List[float]] = []
    fmap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, TopAbs_FACE, fmap)
    for i in range(1, fmap.Extent() + 1):
        face = TopoDS.Face_s(fmap.FindKey(i))
        loc = TopLoc_Location()
        tri = BRep_Tool.Triangulation_s(face, loc)
        if tri is None:
            continue
        trsf = loc.Transformation()
        for k in range(1, tri.NbNodes() + 1):
            p = tri.Node(k).Transformed(trsf)
            pts_list.append([p.X(), p.Y(), p.Z()])
    if len(pts_list) < 3:
        return np.zeros(3), (np.array([1.0, 0.0, 0.0]), np.array([0.0, 1.0, 0.0]), np.array([0.0, 0.0, 1.0])), (0.0, 0.0, 0.0)

    pts = np.asarray(pts_list, dtype=float)
    mean = pts.mean(axis=0)
    centered = pts - mean
    _, _, vt = np.linalg.svd(centered, full_matrices=False)
    proj = centered @ vt.T
    lo = proj.min(axis=0)
    hi = proj.max(axis=0)
    extents = hi - lo
    center = mean + ((lo + hi) * 0.5) @ vt
    axes = [vt[0], vt[1], vt[2]]
    paired = sorted(zip(extents.tolist(), axes), key=lambda x: x[0], reverse=True)
    ax0 = paired[0][1] / max(np.linalg.norm(paired[0][1]), 1e-12)
    ax1 = paired[1][1] / max(np.linalg.norm(paired[1][1]), 1e-12)
    ax2 = np.cross(ax0, ax1)
    ax2 = ax2 / max(np.linalg.norm(ax2), 1e-12)
    ax1 = np.cross(ax2, ax0)
    return center, (ax0, ax1, ax2), (float(paired[0][0]), float(paired[1][0]), float(paired[2][0]))


def compute_obb_and_reset_pose(shape: TopoDS_Shape) -> Tuple[Tuple[float, float, float], TopoDS_Shape]:
    """Compute OBB (L >= W >= H) via BRepBndLib.AddOBB_s (with PCA fallback) and return pose-reset shape."""
    center = None
    axes = None
    dims = None
    try:
        faces = TopTools_IndexedMapOfShape()
        TopExp.MapShapes_s(shape, TopAbs_FACE, faces)
        obb = Bnd_OBB()
        # The exhaustive orientation search grows sharply on perforated and detailed parts.
        BRepBndLib.AddOBB_s(shape, obb, True, faces.Extent() <= 120, False)
        if not obb.IsVoid():
            raw_dims = [2.0 * obb.XHSize(), 2.0 * obb.YHSize(), 2.0 * obb.ZHSize()]
            raw_axes = [
                np.array([obb.XDirection().X(), obb.XDirection().Y(), obb.XDirection().Z()], dtype=float),
                np.array([obb.YDirection().X(), obb.YDirection().Y(), obb.YDirection().Z()], dtype=float),
                np.array([obb.ZDirection().X(), obb.ZDirection().Y(), obb.ZDirection().Z()], dtype=float),
            ]
            if all(math.isfinite(d) and d > 1e-4 for d in raw_dims):
                c = obb.Center()
                center = np.array([c.X(), c.Y(), c.Z()], dtype=float)
                paired = sorted(zip(raw_dims, raw_axes), key=lambda x: x[0], reverse=True)
                ax0 = paired[0][1] / max(np.linalg.norm(paired[0][1]), 1e-12)
                ax1 = paired[1][1] / max(np.linalg.norm(paired[1][1]), 1e-12)
                ax2 = np.cross(ax0, ax1)
                n2 = np.linalg.norm(ax2)
                if n2 > 1e-6:
                    ax2 = ax2 / n2
                    ax1 = np.cross(ax2, ax0)
                    axes = (ax0, ax1, ax2)
                    dims = (float(paired[0][0]), float(paired[1][0]), float(paired[2][0]))
    except Exception:
        center = None

    if center is None or axes is None or dims is None:
        center, axes, dims = _mesh_pca_obb(shape)

    ax_from = gp_Ax3(
        gp_Pnt(float(center[0]), float(center[1]), float(center[2])),
        gp_Dir(float(axes[2][0]), float(axes[2][1]), float(axes[2][2])),
        gp_Dir(float(axes[0][0]), float(axes[0][1]), float(axes[0][2])),
    )
    ax_to = gp_Ax3(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0), gp_Dir(1.0, 0.0, 0.0))
    trsf = gp_Trsf()
    trsf.SetTransformation(ax_to, ax_from)
    reset = BRepBuilderAPI_Transform(shape, trsf, True).Shape()
    # Spline poles may lie far outside the trimmed STEP faces. Rebound in
    # the same frame and reorder axes when the coarse box was misleading.
    try:
        if any(BRepAdaptor_Surface(TopoDS.Face_s(faces.FindKey(i))).GetType() == GeomAbs_BSplineSurface
               for i in range(1, faces.Extent()+1)):
            box = Bnd_Box()
            BRepBndLib.AddOptimal_s(reset, box, False, False)
            bounds = np.array(box.Get()).reshape(2, 3)
            sizes = bounds[1] - bounds[0]
            if min(sizes) > 1e-4 and np.isfinite(sizes).all():
                order = np.argsort(-sizes, kind="stable")
                axes = np.eye(3)[order]
                frame = gp_Ax3(gp_Pnt(*bounds.mean(axis=0)), gp_Dir(*np.cross(axes[0], axes[1])), gp_Dir(*axes[0]))
                trsf.SetTransformation(frame)
                reset = BRepBuilderAPI_Transform(reset, trsf, False).Shape()
                dims = tuple(float(d) for d in sizes[order])
    except RuntimeError:
        pass
    return dims, reset


@dataclass
class PartSignature:
    volume: float
    area: float
    dims: Tuple[float, float, float]
    face_count: int
    plane_count: int
    cyl_count: int
    cone_count: int
    cyl_cone_area: float
    plane_area: float
    faces: list
    center: np.ndarray


def _spline_plane(surf):
    """Recover the supporting plane only when the full control net lies in it."""
    if surf.NbUPoles() * surf.NbVPoles() > 4096:
        return None
    u = (surf.FirstUParameter() + surf.LastUParameter()) / 2
    v = (surf.FirstVParameter() + surf.LastVParameter()) / 2
    point, du, dv = gp_Pnt(), gp_Vec(), gp_Vec()
    surf.D1(u, v, point, du, dv)
    normal = du.Crossed(dv)
    if normal.Magnitude() < 1e-10:
        return None
    # du x dv preserves the underlying surface orientation. Face reversal
    # is applied later in _plane_face_info, exactly as for analytic faces.
    plane = gp_Pln(point, gp_Dir(normal))
    spline = surf.BSpline()
    if all(plane.Distance(spline.Pole(i, j)) <= 1e-7
           for i in range(1, spline.NbUPoles() + 1) for j in range(1, spline.NbVPoles() + 1)):
        return GeomAdaptor_Surface(Geom_Plane(plane))
    return None


def _spline_cylinder(surf):
    """Recognize a rational circular extrusion, without changing the STEP."""
    if (surf.UDegree(), surf.VDegree()) not in ((1, 2), (2, 1)):
        return None
    spline = surf.BSpline()
    u0, u1 = surf.FirstUParameter(), surf.LastUParameter()
    v0, v1 = surf.FirstVParameter(), surf.LastVParameter()
    if spline.UDegree() == 2:
        spline.ExchangeUV()
        u0, u1, v0, v1 = v0, v1, u0, u1
    if spline.NbUPoles() != 2 or spline.NbVPoles() > 64:
        return None
    delta = _vec(spline.Pole(2, 1)) - _vec(spline.Pole(1, 1))
    if np.linalg.norm(delta) < 1e-6:
        return None
    for j in range(1, spline.NbVPoles()+1):
        if (abs(spline.Weight(1, j) - spline.Weight(2, j)) > 1e-10
                or np.linalg.norm(_vec(spline.Pole(2, j)) - _vec(spline.Pole(1, j)) - delta) > 1e-7):
            return None

    # On each rational quadratic span the circle equation after clearing
    # denominators has degree <= 4. Check each span, including trim limits.
    breaks = [v0] + [k for k in spline.VKnots() if v0 < k < v1] + [v1]
    points = [spline.Value(u0, a+(b-a)*i/8) for a,b in zip(breaks, breaks[1:]) for i in range(8)]
    points.append(spline.Value(u0, v1))
    maker = GC_MakeCircle(points[0], points[len(points)//4], points[len(points)//2])
    if not maker.IsDone():
        return None
    circle = maker.Value().Circ()
    axis = _vec(circle.Axis().Direction())
    if np.linalg.norm(np.cross(axis, delta)) > 1e-7 or any(circle.Distance(p) > 1e-7 for p in points):
        return None
    radial = np.array([_vec(p) for p in points]) - _vec(circle.Location())
    angles = np.arctan2(np.cross(radial[:-1], radial[1:]) @ axis,
                        np.sum(radial[:-1] * radial[1:], axis=1))
    arc = float(angles.sum())
    if angles.min() < -1e-9 or not 1e-6 < arc <= math.tau+1e-7:
        return None
    support = Geom_CylindricalSurface(gp_Ax3(circle.Position()), circle.Radius())
    return GeomAdaptor_Surface(support, 0, arc, 0, spline.Value(u0,v0).Distance(spline.Value(u1,v0)))


def compute_signature(shape: TopoDS_Shape, is_solid: bool, dims: Tuple[float, float, float]) -> PartSignature:
    vol = 0.0
    center = np.zeros(3)
    if is_solid:
        vprops = GProp_GProps()
        BRepGProp.VolumeProperties_s(shape, vprops)
        vol = abs(float(vprops.Mass()))
        center = _vec(vprops.CentreOfMass())

    fmap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, TopAbs_FACE, fmap)
    face_count = fmap.Extent()
    plane_count = 0
    cyl_count = 0
    cone_count = 0
    cyl_cone_area = 0.0
    plane_area = 0.0
    area = 0.0
    faces = []

    has_spline = False
    for i in range(1, face_count + 1):
        face = TopoDS.Face_s(fmap.FindKey(i))
        surf = BRepAdaptor_Surface(face)
        stype = surf.GetType()
        fp = GProp_GProps()
        if stype == GeomAbs_BSplineSurface:
            has_spline = True
            try:
                support = _spline_plane(surf) or _spline_cylinder(surf)
                if support is not None:
                    surf, stype = support, support.GetType()
            except RuntimeError:
                pass
            BRepGProp.SurfaceProperties_s(face, fp, 1e-7)
        else:
            BRepGProp.SurfaceProperties_s(face, fp)
        fa = abs(float(fp.Mass()))
        area += fa
        faces.append((face, surf, stype, fa, _vec(fp.CentreOfMass())))
        if stype == GeomAbs_Plane:
            plane_count += 1
            plane_area += fa
        elif stype == GeomAbs_Cylinder:
            cyl_count += 1
            cyl_cone_area += fa
        elif stype == GeomAbs_Cone:
            cone_count += 1
            cyl_cone_area += fa

    if has_spline and is_solid:
        BRepGProp.VolumeProperties_s(shape, vprops, 1e-7)
        vol = abs(float(vprops.Mass()))
        center = _vec(vprops.CentreOfMass())
    return PartSignature(
        volume=vol,
        area=area,
        dims=dims,
        face_count=face_count,
        plane_count=plane_count,
        cyl_count=cyl_count,
        cone_count=cone_count,
        cyl_cone_area=cyl_cone_area,
        plane_area=plane_area,
        faces=faces,
        center=center,
    )


def signatures_match(a: PartSignature, b: PartSignature) -> bool:
    if (a.face_count, a.plane_count, a.cyl_count, a.cone_count) != (
        b.face_count,
        b.plane_count,
        b.cyl_count,
        b.cone_count,
    ):
        return False
    if abs(a.volume - b.volume) > max(VOLUME_ABS_TOL, VOLUME_REL_TOL * max(a.volume, b.volume)):
        return False
    if abs(a.area - b.area) > max(0.001, 0.00001 * max(a.area, b.area)):
        return False
    for da, db in zip(a.dims, b.dims):
        if abs(da - db) > max(0.2, 0.005 * max(da, db)):
            return False
    return True


def _outside_vertices(solid, candidate):
    """Cheap rejection before intersecting two large near-coincident B-reps."""
    vertices = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(candidate, TopAbs_VERTEX, vertices)
    classifier = BRepClass3d_SolidClassifier(solid)
    outside = 0
    for i in range(1, vertices.Extent()+1, max(1, vertices.Extent()//64)):
        point = BRep_Tool.Pnt_s(TopoDS.Vertex_s(vertices.FindKey(i)))
        classifier.Perform(point, .001)
        if classifier.State() == TopAbs_OUT:
            outside += 1
            if outside >= 3:
                return True
    return False


def same_solid_geometry(
    a: TopoDS_Shape, b: TopoDS_Shape, previous: PartSignature, current: PartSignature
) -> bool:
    """Confirm the entire solid after OBB alignment, allowing only proper rotations."""
    ca, cb = previous.center, current.center
    tolerance = max(1e-5, current.volume * 1e-9)
    points = np.asarray([f[4] for f in previous.faces])
    anchors = sorted(current.faces, key=lambda f: f[3], reverse=True)
    # The volume check below is exact to tolerance. Face centers cheaply reject most wrong poses first.
    anchors = anchors if len(anchors) <= 24 else anchors[:12] + anchors[-12:]
    compatible = [
        (f[4] - cb, points[[g[2] == f[2] and abs(g[3] - f[3]) <= max(0.001, f[3] * 1e-5)
                           for g in previous.faces]])
        for f in anchors
    ]
    axes = np.eye(3)
    for order in permutations(range(3)):
        if any(abs(previous.dims[i] - current.dims[j]) > max(0.2, current.dims[j] * 0.005)
               for i, j in enumerate(order)):
            continue
        for signs in product((1.0, -1.0), repeat=3):
            rotation = axes[list(order)] * np.asarray(signs)[:, None]
            if np.linalg.det(rotation) < 0:
                continue
            if any(not np.any(np.max(np.abs(candidates - (ca + rotation @ point)), axis=1) <= TOL_LEN)
                   for point, candidates in compatible):
                continue
            offset = ca - rotation @ cb
            transform = gp_Trsf()
            transform.SetValues(*np.column_stack((rotation, offset)).ravel().tolist())
            aligned = BRepBuilderAPI_Transform(b, transform, False).Shape()
            try:
                if current.face_count > 64 and _outside_vertices(a, aligned):
                    continue
                common = BRepAlgoAPI_Common(a, aligned)
                if not common.IsDone():
                    continue
                props = GProp_GProps()
                # Use the same integration as compute_signature, including
                # curved spline faces that have no analytic equivalent.
                if any(f[2] == GeomAbs_BSplineSurface or isinstance(f[1], GeomAdaptor_Surface)
                       for f in current.faces):
                    BRepGProp.VolumeProperties_s(common.Shape(), props, 1e-7)
                else:
                    BRepGProp.VolumeProperties_s(common.Shape(), props)
                overlap = abs(float(props.Mass()))
                if abs(previous.volume - overlap) <= tolerance and abs(current.volume - overlap) <= tolerance:
                    return True
            except RuntimeError:
                continue
    return False


def _vec(v: Any) -> np.ndarray:
    return np.array([float(v.X()), float(v.Y()), float(v.Z())], dtype=float)


def _unit(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v)
    return v / n if n > 1e-12 else np.array([0.0, 0.0, 1.0])


def _plane_face_info(face: TopoDS_Face, surf: Any, area: float, com: np.ndarray, idx: int) -> Dict[str, Any]:
    pln = surf.Plane()
    n = _vec(pln.Axis().Direction())
    if face.Orientation() == TopAbs_REVERSED:
        n = -n
    n = _unit(n)
    loc = _vec(pln.Location())
    return {
        "idx": idx,
        "face": face,
        "normal": n,
        "point": loc,
        "com": com,
        "area": area,
        "u_ax": _unit(_vec(pln.XAxis().Direction())),
    }


def _face_sample_points(face: TopoDS_Face) -> np.ndarray:
    vmap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(face, TopAbs_VERTEX, vmap)
    pts = []
    for i in range(1, vmap.Extent() + 1):
        p = BRep_Tool.Pnt_s(TopoDS.Vertex_s(vmap.FindKey(i)))
        pts.append([p.X(), p.Y(), p.Z()])
    return np.asarray(pts, dtype=float) if pts else np.zeros((0, 3), dtype=float)


def _faces_overlap_in_plane(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    for candidate in (a, b):
        if "pts" not in candidate:
            candidate["pts"] = _face_sample_points(candidate["face"])
    if not len(a["pts"]) or not len(b["pts"]):
        return True
    u_ax = a["u_ax"]
    v_ax = np.cross(a["normal"], u_ax)
    au = a["pts"] @ u_ax
    av = a["pts"] @ v_ax
    bu = b["pts"] @ u_ax
    bv = b["pts"] @ v_ax
    ou = min(float(au.max()), float(bu.max())) - max(float(au.min()), float(bu.min()))
    ov = min(float(av.max()), float(bv.max())) - max(float(av.min()), float(bv.min()))
    return ou > 0.1 and ov > 0.1


def _planar_faces(sig: PartSignature) -> List[Dict[str, Any]]:
    return [
        _plane_face_info(face, surf, area, center, i)
        for i, (face, surf, stype, area, center) in enumerate(sig.faces, 1)
        if stype == GeomAbs_Plane and area > 0.5
    ]


def _prismatic_side_faces(sig: PartSignature, normal: np.ndarray, end_a: int, end_b: int) -> bool:
    for i, (_, surf, stype, _, _) in enumerate(sig.faces, 1):
        if i in (end_a, end_b):
            continue
        if stype == GeomAbs_Plane:
            if abs(float(_vec(surf.Plane().Axis().Direction()) @ normal)) < 1e-7:
                continue
        elif stype == GeomAbs_Cylinder:
            if abs(float(_vec(surf.Cylinder().Axis().Direction()) @ normal)) > 1.0 - 1e-7:
                continue
        elif stype == GeomAbs_SurfaceOfExtrusion:
            if abs(float(_vec(surf.Direction()) @ normal)) > 1.0 - 1e-7:
                continue
        return False
    return True


def _prismatic_end_faces(
    shape: TopoDS_Shape, sig: PartSignature, planes: List[Dict[str, Any]], distance: Optional[float]
) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Find perpendicular end faces whose area and offset account for the solid volume."""
    volume = sig.volume
    for i, a in enumerate(planes):
        length = distance if distance is not None else volume / a["area"]
        if abs(a["area"] * length - volume) > max(0.01, volume * 0.001):
            continue
        for b in planes[i + 1:]:
            if float(a["normal"] @ b["normal"]) > -0.99999:
                continue
            if abs(a["area"] - b["area"]) > max(0.01, a["area"] * 1e-6):
                continue
            offset = a["com"] - b["com"]
            gap = float(offset @ a["normal"])
            if abs(gap - length) > TOL_LEN or np.linalg.norm(offset - gap * a["normal"]) > TOL_LEN:
                continue
            if _prismatic_side_faces(sig, a["normal"], a["idx"], b["idx"]):
                return a, b
            try:
                prism = BRepPrimAPI_MakePrism(a["face"], gp_Vec(*(-gap * a["normal"]))).Shape()
                common = BRepAlgoAPI_Common(shape, prism)
                if common.IsDone():
                    props = GProp_GProps()
                    BRepGProp.VolumeProperties_s(common.Shape(), props, 1e-7)
                    if abs(abs(props.Mass()) - volume) <= max(0.01, volume * 1e-7):
                        return a, b
            except RuntimeError:
                continue
    return None


def detect_sheet_metal_thickness(
    planes: List[Dict[str, Any]], total_area: float, dims: Tuple[float, float, float]
) -> Tuple[Optional[float], List[Tuple[Dict[str, Any], Dict[str, Any]]]]:
    """Detect consistent parallel-opposite planar walls in the supported bending range."""

    # Collect candidate opposite pairs with 0.3 <= t <= 12.0
    candidates: List[Tuple[float, int, int]] = []
    for i in range(len(planes)):
        pa = planes[i]
        for j in range(i + 1, len(planes)):
            pb = planes[j]
            if float(np.dot(pa["normal"], pb["normal"])) > -TOL_NORM:
                continue
            # Both outward normals point away from material -> pa.com - pb.com along pa.normal = +t
            dist = float(np.dot(pa["com"] - pb["com"], pa["normal"]))
            if not (0.3 <= dist <= 12.0):
                continue
            if not _faces_overlap_in_plane(pa, pb):
                continue
            candidates.append((dist, i, j))

    if not candidates:
        return None, []

    # Cluster thickness values within ±0.05 mm
    unique_ts = sorted({round(c[0], 3) for c in candidates})
    best_t: Optional[float] = None
    best_score = -1.0
    best_pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []

    for t_cand in unique_ts:
        matching = [(abs(planes[i]["area"] - planes[j]["area"]), planes[i]["area"] + planes[j]["area"], i, j)
                    for d, i, j in candidates if abs(d - t_cand) <= TOL_LEN]
        # Greedily match face pairs prioritizing closest area and largest area
        matching.sort(key=lambda x: (-x[1], x[0]))
        used_idx = set()
        pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        covered_area = 0.0
        dists = []
        for _, area_sum, i, j in matching:
            if i in used_idx or j in used_idx:
                continue
            used_idx.add(i)
            used_idx.add(j)
            pairs.append((planes[i], planes[j]))
            covered_area += area_sum
            dists.append(float(np.dot(planes[i]["com"] - planes[j]["com"], planes[i]["normal"])))
        if covered_area > best_score:
            best_score = covered_area
            best_t = float(sum(dists) / len(dists))
            best_pairs = pairs

    if best_t is None:
        return None, []

    L, W, H = dims
    coverage_ratio = best_score / max(total_area, 1e-6)
    if coverage_ratio < 0.45:
        return None, []
    if L < 2.5 * best_t or (best_t > 4.0 and W < 2.0 * best_t and len(best_pairs) == 1):
        return None, []

    return round(best_t, 3), best_pairs


def _extract_cylinders(sig: PartSignature) -> List[Dict[str, Any]]:
    cyls = []
    for i, (face, surf, stype, _, _) in enumerate(sig.faces, 1):
        if stype != GeomAbs_Cylinder:
            continue
        cyl = surf.Cylinder()
        u0, u1 = float(surf.FirstUParameter()), float(surf.LastUParameter())
        v0, v1 = float(surf.FirstVParameter()), float(surf.LastVParameter())
        ax_pt = _vec(cyl.Location())
        ax_dir = _unit(_vec(cyl.Axis().Direction()))
        # Canonicalize axis direction
        for k in range(3):
            if abs(ax_dir[k]) > 1e-6:
                if ax_dir[k] < 0:
                    ax_dir = -ax_dir
                break
        gf = BRepGProp_Face(face)
        p = gp_Pnt()
        v = gp_Vec()
        # Always evaluate the face normal in its native parametrization.
        native = BRepAdaptor_Surface(face) if isinstance(surf, GeomAdaptor_Surface) else surf
        gf.Normal(.5 * (native.FirstUParameter()+native.LastUParameter()),
                  .5 * (native.FirstVParameter()+native.LastVParameter()), p, v)
        pv = _vec(p)
        nv = _vec(v)
        dp = pv - ax_pt
        radial = dp - ax_dir * float(np.dot(dp, ax_dir))
        is_inner = float(np.dot(nv, radial)) < 0.0

        pts = _face_sample_points(face)
        if len(pts):
            proj = pts @ ax_dir
            ax_lo, ax_hi = float(proj.min()), float(proj.max())
        else:
            ax_lo, ax_hi = v0, v1

        cyls.append({
            "idx": i,
            "face": face,
            "radius": float(cyl.Radius()),
            "angle": abs(u1 - u0),
            "axis_pt": ax_pt,
            "axis_dir": ax_dir,
            "mid_pt": pv,
            "mid_radial": _unit(radial),
            "is_inner": is_inner,
            "ax_lo": ax_lo,
            "ax_hi": ax_hi,
            "height": ax_hi - ax_lo,
        })
    return cyls


def _coaxial(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    if abs(float(np.dot(a["axis_dir"], b["axis_dir"]))) < TOL_NORM:
        return False
    delta = b["axis_pt"] - a["axis_pt"]
    perp = delta - a["axis_dir"] * float(np.dot(delta, a["axis_dir"]))
    return float(np.linalg.norm(perp)) < TOL_LEN


def find_bend_pairs(cyls: List[Dict[str, Any]], thickness: float) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Match partial cylinders into coaxial (inner, outer) bend pairs; return (bends, unmatched_partials)."""
    partial = [c for c in cyls if 0.02 < c["angle"] <= math.pi + 0.02]
    used = set()
    bends: List[Dict[str, Any]] = []

    for i, a in enumerate(partial):
        if i in used:
            continue
        for j in range(i + 1, len(partial)):
            if j in used:
                continue
            b = partial[j]
            if not _coaxial(a, b):
                continue
            if abs(a["angle"] - b["angle"]) > 0.02:
                continue
            if float(a["mid_radial"] @ b["mid_radial"]) < TOL_NORM:
                continue
            if abs(a["ax_lo"] - b["ax_lo"]) > 0.2 or abs(a["ax_hi"] - b["ax_hi"]) > 0.2:
                continue
            if a["is_inner"] == b["is_inner"]:
                continue
            inner, outer = (a, b) if a["is_inner"] else (b, a)
            if abs((outer["radius"] - inner["radius"]) - thickness) > 0.08:
                continue
            used.add(i)
            used.add(j)
            bends.append({
                "inner": inner,
                "outer": outer,
                "r_in": inner["radius"],
                "r_out": outer["radius"],
                "angle": 0.5 * (inner["angle"] + outer["angle"]),
                "axis_pt": inner["axis_pt"],
                "axis_dir": inner["axis_dir"],
                "ax_lo": min(inner["ax_lo"], outer["ax_lo"]),
                "ax_hi": max(inner["ax_hi"], outer["ax_hi"]),
            })
            break

    unmatched = [c for idx, c in enumerate(partial) if idx not in used]
    return bends, unmatched


def count_unique_holes(flange_pairs: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]]) -> int:
    """Count physical holes across paired top/bottom flange faces without double counting."""
    # A hole can have two cap wires. Match opposite skins only, never collapse
    # two real openings on the same skin or on different flanges.
    count = 0
    for fa, fb in flange_pairs:
        cells = {}
        mid_pt = 0.5 * (fa["com"] + fb["com"])
        n = fa["normal"]
        for f_info in (fa, fb):
            face = f_info["face"]
            outer_wire = BRepTools.OuterWire_s(face)
            wmap = TopTools_IndexedMapOfShape()
            TopExp.MapShapes_s(face, TopAbs_WIRE, wmap)
            for wi in range(1, wmap.Extent() + 1):
                w = TopoDS.Wire_s(wmap.FindKey(wi))
                if w.IsSame(outer_wire):
                    continue
                wp = GProp_GProps()
                BRepGProp.LinearProperties_s(w, wp)
                c = _vec(wp.CentreOfMass())
                projected = c - n * float(np.dot(c - mid_pt, n))
                key = tuple(math.floor(x * 5) for x in projected)
                if f_info is fa:
                    cells.setdefault(key, []).append(projected)
                    count += 1
                    continue
                x, y, z = key
                best = None
                best_distance = .2
                for i in (x, x-1, x+1):
                    for j in (y, y-1, y+1):
                        for k in (z, z-1, z+1):
                            bucket = cells.get((i, j, k), ())
                            for index, other in enumerate(bucket):
                                distance = math.dist(projected, other)
                                if distance < best_distance:
                                    best_distance, best = distance, (bucket, index)
                if best is None:
                    count += 1
                else:
                    best[0].pop(best[1])
    return count



def _through_cut_wall_indices(cylinders: List[Dict[str, Any]], flange_pairs: Sequence[Tuple[Dict[str, Any], Dict[str, Any]]]) -> set:
    cut_walls = set()
    edges_by_wall = {}
    for fa, fb in flange_pairs:
        openings = []
        for flange in (fa, fb):
            edges = TopTools_IndexedMapOfShape()
            TopExp.MapShapes_s(flange["face"], TopAbs_EDGE, edges)
            openings.append(edges)
        for cyl in cylinders:
            if cyl["idx"] in cut_walls or abs(float(cyl["axis_dir"] @ fa["normal"])) < TOL_NORM:
                continue
            if cyl["idx"] not in edges_by_wall:
                edges = TopTools_IndexedMapOfShape()
                TopExp.MapShapes_s(cyl["face"], TopAbs_EDGE, edges)
                edges_by_wall[cyl["idx"]] = [edges.FindKey(i) for i in range(1, edges.Extent()+1)]
            if all(any(end.Contains(edge) for edge in edges_by_wall[cyl["idx"]])
                   for end in openings):
                cut_walls.add(cyl["idx"])
    return cut_walls


def _bent_rod(sig, cylinders):
    """Check a constant solid round section swept through tangent bends."""
    if not cylinders or not any(f[2] == GeomAbs_Torus for f in sig.faces):
        return None
    if any(c["is_inner"] for c in cylinders):
        return None
    radius = cylinders[0]["radius"]
    ends, bends = [], set()
    for face, surf, kind, area, _ in sig.faces:
        if kind == GeomAbs_Plane:
            if face.NbChildren() != 1 or abs(area - math.pi*radius**2) > .001:
                return None
            ends.append(area)
        elif kind == GeomAbs_Torus:
            torus = surf.Torus()
            if abs(torus.MinorRadius()-radius) > .0001 or torus.MajorRadius() <= radius:
                return None
            bends.add(round(torus.MajorRadius(), 3))
        elif kind != GeomAbs_Cylinder or abs(surf.Cylinder().Radius()-radius) > .0001:
            return None
    if len(ends) != 2:
        return None
    length = sig.volume / (math.pi*radius**2)
    skin_length = (sig.area-sum(ends)) / (math.tau*radius)
    if abs(length-skin_length) > max(.01, length*1e-5) or length < 8*radius:
        return None
    return {"subtype":"bent_rod", "geometryEvidence": {
        "rodDiameterMm": round(2*radius, 3), "centerlineLengthMm": round(length, 3),
        "bendCenterlineRadiiMm": sorted(bends)}}


def _section_contours(aligned, z):
    section = BRepAlgoAPI_Section(aligned, gp_Pln(gp_Pnt(0, 0, z), gp_Dir(0, 0, 1)))
    if not section.IsDone():
        return None
    edge_map = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(section.Shape(), TopAbs_EDGE, edge_map)
    edges, wires = TopTools_HSequenceOfShape(), TopTools_HSequenceOfShape()
    for i in range(1, edge_map.Extent()+1):
        edges.Append(edge_map.FindKey(i))
    ShapeAnalysis_FreeBounds.ConnectEdgesToWires_s(edges, 1e-5, False, wires)
    if wires.Length() not in (1, 2):
        return None
    areas = []
    moments = []
    for i in range(1, wires.Length()+1):
        wire = TopoDS.Wire_s(wires.Value(i))
        if not BRep_Tool.IsClosed_s(wire):
            return None
        face = BRepBuilderAPI_MakeFace(wire, True)
        if not face.IsDone():
            return None
        props = GProp_GProps()
        BRepGProp.SurfaceProperties_s(face.Face(), props)
        areas.append(abs(props.Mass()))
        moments.append((areas[-1], props.CentreOfMass().X(), props.CentreOfMass().Y()))
    outer, void = max(areas), min(areas) if len(areas) == 2 else 0
    return outer, void, sorted(moments), edge_map.Extent()


def _stock_section(shape, sig, planes, named):
    """Find the constant core of a member with mitres or coped ends."""
    length, width, _ = sig.dims
    # Local bores can dominate face count. For dense bodies defer the
    # budget decision until we have tested the longitudinal skin coverage.
    if length < 3 * width or len(planes) < 4 or sig.face_count > 1800:
        return None
    # An unnamed tube needs a pierced end. Open sections also need a
    # structural designation and multiple non-coplanar longitudinal walls.
    if not named and not any(p["face"].NbChildren() > 1 and abs(p["normal"][0]) > .5 for p in planes):
        return None
    major = sorted(planes, key=lambda p: -p["area"])
    normal = major[0]["normal"]
    other = next((p for p in major if abs(normal @ p["normal"]) < .1), None)
    if other is None:
        return None
    axis = _unit(np.cross(normal, other["normal"]))
    if abs(axis[0]) < .95:
        return None
    walls = [p for p in planes if abs(axis @ p["normal"]) < 1e-7]
    if len(walls) < 4 or sum(p["area"] for p in walls) < .5 * sig.area:
        return None

    if sig.face_count > 180:
        # End reliefs and slots can add many tiny axial planes. Limit the
        # quadratic wall-pair search to continuous skins on dense stock.
        walls = [p for p in walls if p["area"] > .01 * sig.area]
        if not 8 <= len(walls) <= 32:
            return None

    # Measure the extreme end cuts along the true stock direction, not
    # along the approximate OBB axis or between the end-face centroids.
    transform = gp_Trsf()
    transform.SetTransformation(gp_Ax3(gp_Pnt(), gp_Dir(*axis), gp_Dir(*normal)))
    aligned = BRepBuilderAPI_Transform(shape, transform, False).Shape()
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(aligned, box, False, False)
    x0, y0, z0, x1, y1, z1 = box.Get()
    span = z1 - z0
    if span < 3 * max(x1-x0, y1-y0):
        return None
    # Project local holes and end work onto the member. A cross drill
    # can occupy the exact midpoint. Sample unobstructed stock on both
    # sides and compare area, cavities and centroid of each contour.
    clear = [(z0 + .15*span, z1 - .15*span)]
    for face, surf, kind, _, _ in sig.faces:
        if kind == GeomAbs_Plane and abs(_vec(surf.Plane().Axis().Direction()) @ axis) < 1e-7:
            continue
        if kind == GeomAbs_Cylinder and abs(_vec(surf.Cylinder().Axis().Direction()) @ axis) > 1 - 1e-12:
            continue
        bounds = Bnd_Box()
        BRepBndLib.AddOptimal_s(BRepBuilderAPI_Transform(face, transform, False).Shape(), bounds, False, False)
        lo, hi = bounds.Get()[2], bounds.Get()[5]
        clear = [(u,v) for a,b in clear for u,v in ((a,min(lo,b)),(max(a,hi),b)) if v-u > .01]
        if not clear:
            return None
    if sum(b-a for a,b in clear) < .4*span:
        return None
    samples = []
    for low, high in ((z0, z0+.45*span), (z0+.55*span,z1)):
        a,b = max(((max(a,low),min(b,high)) for a,b in clear), key=lambda ab: ab[1]-ab[0])
        if b-a < .05*span:
            return None
        measured = _section_contours(aligned, (a+b)/2)
        if not measured:
            return None
        samples.append(measured)
    outer, void, contours, edges = samples[0]
    if len(contours) != len(samples[1][2]) or not np.allclose(contours, samples[1][2], atol=.001, rtol=1e-6):
        return None
    area = outer - void
    if area <= 0 or not .65 <= sig.volume / (span * area) <= 1.001:
        return None
    if void:
        if void < .25 * outer:
            return None
    elif not named or len(walls) < 6 or area > .65 * (x1-x0) * (y1-y0):
        return None
    wall, pairs = detect_sheet_metal_thickness(walls, sig.area, sig.dims)
    bores = []
    for c in _extract_cylinders(sig):
        if not c["is_inner"] or abs(c["axis_dir"] @ axis) > 1e-6:
            continue
        group = next((g for g in bores if _coaxial(c,g[0]) and abs(c["radius"]-g[0]["radius"]) < .001
                      and abs(c["ax_lo"]-g[0]["ax_lo"]) < .001 and abs(c["ax_hi"]-g[0]["ax_hi"]) < .001), None)
        if group is None:
            bores.append([c])
        else:
            group.append(c)
    count = sum(abs(sum(c["angle"] for c in g) - math.tau) < .001 for g in bores)
    # Slots and polygonal cutouts have no full cylindrical bore. Pair
    # openings on opposite skins of the same tube wall, never across the void.
    if pairs:
        count = max(count, count_unique_holes(pairs))
    # For a sharp equal-wall L section both orthogonal legs, the area
    # and the first moments must agree with the same corner placement.
    angle_stock = False
    if not void and wall and edges == samples[1][3] == 6 and len(pairs) == 2 and min(x1-x0, y1-y0) > 3 * wall:
        w, h = x1-x0, y1-y0
        _, cx, cy = contours[0]
        expected = wall * (w+h-wall)
        angle_stock = (abs(pairs[0][0]["normal"] @ pairs[1][0]["normal"]) < 1e-7
                       and abs(expected - area) < .01
                       and abs(min(cx-x0, x1-cx) - (w*w + wall*(h-wall))*wall/(2*expected)) < .001
                       and abs(min(cy-y0, y1-cy) - (h*h + wall*(w-wall))*wall/(2*expected)) < .001)
    return {"holeCount": count, "subtype": "closed_profile" if void else "angle_stock" if angle_stock else "named_profile",
            "sectionLengthMm": round(span, 3), "sectionVoidCount": int(bool(void)),
            "thicknessMm": wall if void or angle_stock else None,
            "geometryEvidence": {"sectionAreaMm2": round(area, 3), "endCuts": True,
                                 "stockSizeMm": sorted([round(span, 3), round(x1-x0, 3), round(y1-y0, 3)],
                                                       reverse=True)}}


def _match_angle_members(parts):
    """Propagate only a measured sharp L section in this assembly, never a name alone."""
    def key(info):
        geo = info["geometryEvidence"]
        return (*geo["stockSizeMm"][1:], info["thicknessMm"], geo["sectionAreaMm2"])

    def measure(part):
        sig = part["sig"]
        try:
            info = _stock_section(part["shape"], sig, _planar_faces(sig), True)
        except RuntimeError:
            return None
        return info if info and info["subtype"] == "angle_stock" else None

    known = set()
    for part in parts:
        cls = part["cls"]
        if cls.get("subtype") not in ("named_profile", "angle_stock") or "角钢" not in part["name"]:
            continue
        stock = cls if cls["subtype"] == "angle_stock" else measure(part)
        if stock:
            known.add(key(stock))
            cls.update(stock)
    if not known:
        return
    for part in parts:
        cls = part["cls"]
        if (part.get("reference") or cls["category"] != "sheet_metal" or cls["bendCount"]
                or cls.get("prismatic_plate") or re.search("钣金|折弯|展开", part["name"])):
            continue
        stock = measure(part)
        if stock and key(stock) in known:
            stock["geometryEvidence"]["matchingAngleStock"] = True
            part["cls"] = dict(category="profile", bendCount=0, **stock)


def closed_section(shape, sig, planes, named, cylinders):
    ends = _prismatic_end_faces(shape, sig, [p for p in planes if p["face"].NbChildren() > 1], None)
    if ends is None:
        return None
    a, b = ends
    length = float((a["com"] - b["com"]) @ a["normal"])
    outer = BRepBuilderAPI_MakeFace(BRepTools.OuterWire_s(a["face"]), True)
    if not outer.IsDone():
        return None
    props = GProp_GProps()
    BRepGProp.SurfaceProperties_s(outer.Face(), props)
    overall_area = props.Mass()
    # Thin perforated plates also have ring-shaped faces. Compare the axial
    # span with the section size before interpreting the opening as a tube.
    cavities = a["face"].NbChildren() - 1
    long_stock = (cavities == 1 and sig.dims[0] / max(sig.dims[1], .1) >= 3
                  and abs(length - sig.dims[0]) < TOL_LEN)
    if not named and not long_stock and (length < .22 * math.sqrt(overall_area) or a["area"] > .74 * overall_area):
        return None
    walls = [p for p in planes if p["idx"] not in (a["idx"], b["idx"])]
    # A short hex body with a single concentric bore is commonly a nut
    # in a multi-solid weldment. Do not infer the thread specification.
    if (not named and cavities == 1 and len(walls) == 6 and sig.cyl_count in (1, 2)
            and len(cylinders) == sig.cyl_count and sig.face_count == 8 + sig.cyl_count
            and all(c["is_inner"] and abs(c["height"] - length) < TOL_LEN for c in cylinders)):
        flats = [abs(float((p["com"] - a["com"]) @ p["normal"])) for p in walls]
        apothem = sum(flats)/6
        if (2 <= apothem <= 30 and .4 <= length/apothem <= 2.5
                and max(flats)-min(flats) < .001
                and abs(overall_area - 2 * math.sqrt(3) * apothem**2) < .001
                and .4 < cylinders[0]["radius"]/apothem < .9
                and abs(a["area"] + math.pi*cylinders[0]["radius"]**2 - overall_area) < .001):
            return {"subtype": "hex_sleeve", "holeCount": 1,
                    "geometryEvidence": {"acrossFlatsMm": round(apothem*2, 3),
                                         "boreMm": round(cylinders[0]["radius"]*2, 3),
                                         "heightMm": round(length, 3)}}
    thickness, _ = detect_sheet_metal_thickness(walls, sig.area, sig.dims)
    if sig.cyl_count >= 2 and thickness is None:
        cylinders = [c for c in cylinders if c["angle"] >= math.tau - .01
                     and abs(c["height"] - length) < TOL_LEN and abs(c["axis_dir"] @ a["normal"]) > TOL_NORM]
        measured = {round(out["radius"] - inner["radius"], 3)
                    for out in cylinders if not out["is_inner"]
                    for inner in cylinders if inner["is_inner"] and _coaxial(out, inner)
                    and inner["radius"] < out["radius"]}
        if len(measured) == 1:
            thickness = measured.pop()
    return {"subtype": "closed_profile", "sectionLengthMm": round(length, 3),
            "sectionVoidCount": cavities, "thicknessMm": thickness}


def has_turning_shoulders(cylinders):
    segments = [c for c in cylinders if not c["is_inner"] and c["angle"] >= math.tau - .01]
    return any(abs(a["radius"] - b["radius"]) > TOL_LEN and _coaxial(a, b)
               and min(a["ax_hi"], b["ax_hi"]) <= max(a["ax_lo"], b["ax_lo"]) + TOL_LEN
               for j, a in enumerate(segments) for b in segments[j + 1:])


def _named_mechanical_subtype(name: str) -> Optional[str]:
    return next((subtype for subtype, pattern in MECHANICAL_NAME_PATTERNS.items()
                 if re.search(pattern, name, flags=re.IGNORECASE)), None)


def classify_part(
    name: str,
    sig: PartSignature,
    shape: TopoDS_Shape,
) -> Dict[str, Any]:
    """Classify part into fastener, sheet_metal, profile, or other."""
    L, W, H = sig.dims
    basic = {"thicknessMm": None, "bendCount": 0, "holeCount": 0}
    if sig.volume <= 0:
        return {"category": "other", **basic}
    # A flat custom shim may have rounded corners but no hole or thread.
    shim = "垫片" in name and not any(f.NbChildren() > 1 for f, *_ in sig.faces)
    if not shim and _is_fastener_name(name) and L <= 300 and sig.cyl_count + sig.cone_count:
        subtype = ("press_fastener" if CLINCH_NUT_RE.search(name) or "压铆" in name or
                   "self-clinching" in name.lower() else "identified_fastener")
        return {"category": "fastener", **basic, "subtype": subtype}
    mechanical = _named_mechanical_subtype(name)
    if mechanical:
        return {"category": "other", **basic, "subtype": mechanical}
    cylinders = _extract_cylinders(sig) if sig.cyl_count else []
    if len(cylinders) >= 2 and has_turning_shoulders(cylinders):
        return {"category": "other", **basic, "subtype": "turned_part"}

    rod = _bent_rod(sig, cylinders)
    if rod:
        return {"category": "profile", **basic, **rod}
    planes = _planar_faces(sig)
    # Assembly writers propagate the stock name to mounting plates.
    # A rectangular six-plane solid filling its box has no section detail.
    box_plate = (sig.face_count == sig.plane_count == 6 and W >= 2*H
                 and math.isclose(sig.volume, L*W*H, rel_tol=1e-5))
    named_profile = bool(PROFILE_NAME_RE.search(name)) and not box_plate
    section = closed_section(shape, sig, planes, named_profile, cylinders)
    if section:
        category = "other" if section["subtype"] == "hex_sleeve" else "profile"
        return {"category": category, **basic, **section}
    if named_profile:
        ends = _prismatic_end_faces(shape, sig, planes, None)
        if ends:
            a, b = ends
            length = float((a["com"] - b["com"]) @ a["normal"])
            wall, _ = detect_sheet_metal_thickness(planes, sig.area, sig.dims)
            return {"category": "profile", **basic, "subtype": "named_profile",
                    "sectionLengthMm": round(length, 3), "thicknessMm": wall}

    try:
        stock = _stock_section(shape, sig, planes, named_profile)
    except RuntimeError:
        stock = None
    if stock:
        return {"category": "profile", **basic, **stock}

    # A flat extrusion can be cut from plate beyond the supported bending range.
    flanges = None
    if H >= 0.01 and W >= 2.0 * H and L >= 2.5 * H:
        flanges = _prismatic_end_faces(shape, sig, planes, H)
    # A bent strip is also an extrusion along its bend line. Its narrow
    # end section must not turn the strip width into the stock thickness.
    if flanges and len(cylinders) >= 2 and flanges[0]["area"] < .1 * sig.area:
        wall, pairs = detect_sheet_metal_thickness(planes, sig.area, sig.dims)
        if wall and wall < H/2 and len(pairs) >= 2:
            paired, _ = find_bend_pairs(cylinders, wall)
            if any(abs(b["axis_dir"] @ flanges[0]["normal"]) > TOL_NORM for b in paired):
                flanges = None
    if flanges:
        fa, fb = flanges
        thickness = round(float((fa["com"] - fb["com"]) @ fa["normal"]), 3)
        flange_pairs = [flanges]
    else:
        thickness, flange_pairs = detect_sheet_metal_thickness(planes, sig.area, sig.dims)

    if thickness is not None and flange_pairs:
        bends, unmatched = [], []
        if flanges is None and cylinders:
            cut_walls = _through_cut_wall_indices(cylinders, flange_pairs)
            bends, unmatched = find_bend_pairs([c for c in cylinders if c["idx"] not in cut_walls], thickness)
        holes = count_unique_holes(flange_pairs)
        return {
            "category": "sheet_metal",
            "thicknessMm": thickness,
            "bendCount": len(bends),
            "holeCount": holes,
            "flange_pairs": flange_pairs,
            "bends": bends,
            "unmatched_bends": unmatched,
            "prismatic_plate": flanges is not None,
        }

    # The shape is already normalized to its oriented bounding box.
    if L / max(W, 0.1) >= 3.0:
        side_area = 0.0
        for _, surf, stype, area, _ in sig.faces:
            if stype == GeomAbs_Plane and abs(surf.Plane().Axis().Direction().X()) < 0.05:
                side_area += area
            elif stype == GeomAbs_Cylinder and abs(surf.Cylinder().Axis().Direction().X()) > 0.95:
                side_area += area
        if side_area / max(sig.area, 1e-6) >= 0.50:
            return {"category": "profile", **basic, "subtype": "profile_candidate"}

    if len(cylinders) >= 2:
        rings = [c for c in cylinders if c["angle"] >= math.tau - .01]
        if any(a["is_inner"] != b["is_inner"] and _coaxial(a, b)
               for i, a in enumerate(rings) for b in rings[i + 1:]):
            return {"category": "other", **basic, "subtype": "rotational_part"}
    return {"category": "other", **basic}


def _rodrigues_matrix(axis: np.ndarray, angle: float) -> np.ndarray:
    k = _unit(axis)
    c = math.cos(angle)
    s = math.sin(angle)
    kx, ky, kz = k
    K = np.array([[0.0, -kz, ky], [kz, 0.0, -kx], [-ky, kx, 0.0]], dtype=float)
    return np.eye(3) * c + s * K + (1.0 - c) * np.outer(k, k)


def _apply_rigid(mat4: np.ndarray, p: np.ndarray) -> np.ndarray:
    return mat4[:3, :3] @ p + mat4[:3, 3]


def _make_rigid_from_rot_center(R: np.ndarray, center: np.ndarray) -> np.ndarray:
    M = np.eye(4, dtype=float)
    M[:3, :3] = R
    M[:3, 3] = center - R @ center
    return M


def _make_translation(delta: np.ndarray) -> np.ndarray:
    M = np.eye(4, dtype=float)
    M[:3, 3] = delta
    return M


def _wire_to_2d_entities(
    face: TopoDS_Face,
    wire: Any,
    mat4: np.ndarray,
    skip_edges: Optional[TopTools_IndexedMapOfShape] = None,
    deflection: float = 0.05,
) -> List[Dict[str, Any]]:
    """Extract 2D DXF primitives (line, circle, arc) from a topological wire."""
    entities: List[Dict[str, Any]] = []
    wexp = BRepTools_WireExplorer(wire, face)
    while wexp.More():
        edge = wexp.Current()
        if skip_edges is not None and skip_edges.Contains(edge):
            wexp.Next()
            continue

        curve = BRepAdaptor_Curve(edge)
        u0, u1 = float(curve.FirstParameter()), float(curve.LastParameter())
        rev = edge.Orientation() == TopAbs_REVERSED
        ctype = curve.GetType()

        if ctype == GeomAbs_Line:
            p0 = _apply_rigid(mat4, _vec(curve.Value(u1 if rev else u0)))
            p1 = _apply_rigid(mat4, _vec(curve.Value(u0 if rev else u1)))
            if np.linalg.norm(p1[:2] - p0[:2]) > 1e-4:
                entities.append({"kind": "line", "p0": p0[:2].copy(), "p1": p1[:2].copy()})
        elif ctype == GeomAbs_Circle:
            circ = curve.Circle()
            c2 = _apply_rigid(mat4, _vec(circ.Location()))[:2]
            r = float(circ.Radius())
            span = abs(u1 - u0)
            if span >= 2.0 * math.pi - 1e-4:
                entities.append({"kind": "circle", "center": c2.copy(), "radius": r})
            else:
                ps = _apply_rigid(mat4, _vec(curve.Value(u1 if rev else u0)))[:2]
                pm = _apply_rigid(mat4, _vec(curve.Value(0.5 * (u0 + u1))))[:2]
                pe = _apply_rigid(mat4, _vec(curve.Value(u0 if rev else u1)))[:2]
                a0 = math.atan2(ps[1] - c2[1], ps[0] - c2[0]) % (2.0 * math.pi)
                am = math.atan2(pm[1] - c2[1], pm[0] - c2[0]) % (2.0 * math.pi)
                a1 = math.atan2(pe[1] - c2[1], pe[0] - c2[0]) % (2.0 * math.pi)
                ccw_span = (a1 - a0) % (2.0 * math.pi)
                mid_span = (am - a0) % (2.0 * math.pi)
                start_deg = math.degrees(a0 if mid_span <= ccw_span else a1)
                end_deg = math.degrees(a1 if mid_span <= ccw_span else a0)
                entities.append({
                    "kind": "arc",
                    "center": c2.copy(),
                    "radius": r,
                    "start_deg": start_deg,
                    "end_deg": end_deg,
                })
        else:
            algo = GCPnts_UniformDeflection(curve, deflection)
            if not algo.IsDone() or algo.NbPoints() < 2:
                raise BlankingError(f"复杂曲线未达到 {deflection:g} mm 离散公差")
            pts_3d = [_apply_rigid(mat4, _vec(algo.Value(i))) for i in range(1, algo.NbPoints() + 1)]
            if rev:
                pts_3d.reverse()
            for k in range(len(pts_3d) - 1):
                p0 = pts_3d[k][:2]
                p1 = pts_3d[k + 1][:2]
                if np.linalg.norm(p1 - p0) > 1e-4:
                    entities.append({"kind": "line", "p0": p0.copy(), "p1": p1.copy()})

        wexp.Next()
    if len(entities) >= 2 and all(ent["kind"] == "arc" for ent in entities):
        first = entities[0]
        # Some STEP exporters split each through hole into two semicircles.
        if (all(np.linalg.norm(ent["center"] - first["center"]) <= 1e-5 and
                abs(ent["radius"] - first["radius"]) <= 1e-5 for ent in entities)
                and abs(sum((ent["end_deg"] - ent["start_deg"]) % 360 for ent in entities) - 360) <= 1e-5
                and _cut_loop_count(entities) == 1):
            return [{"kind": "circle", "center": first["center"], "radius": first["radius"]}]
    return entities


def _entity_points_2d(ent: Dict[str, Any]) -> List[np.ndarray]:
    if ent["kind"] == "line":
        return [ent["p0"], ent["p1"]]
    if ent["kind"] == "circle":
        c, r = ent["center"], ent["radius"]
        return [c + np.array([-r, -r]), c + np.array([r, r])]
    if ent["kind"] == "arc":
        c, r = ent["center"], ent["radius"]
        a0 = math.radians(ent["start_deg"])
        a1 = math.radians(ent["end_deg"])
        pts = [
            c + r * np.array([math.cos(a0), math.sin(a0)]),
            c + r * np.array([math.cos(a1), math.sin(a1)]),
        ]
        span = (a1 - a0) % (2.0 * math.pi)
        for deg in (0.0, 90.0, 180.0, 270.0):
            rad = math.radians(deg)
            if (rad - a0) % (2.0 * math.pi) <= span:
                pts.append(c + r * np.array([math.cos(rad), math.sin(rad)]))
        return pts
    return []


def _cut_loops(entities: List[Dict[str, Any]], tolerance: float = 0.0001):
    """Recover connected wires without changing their analytic line and arc entities."""
    bins = {}
    points = []
    connections = []
    loops = []

    def point_id(p):
        cell = tuple(math.floor(float(c) / tolerance) for c in p)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in bins.get((cell[0] + dx, cell[1] + dy), ()):
                    if np.linalg.norm(points[idx] - p) <= tolerance:
                        return idx
        idx = len(points)
        bins.setdefault(cell, []).append(idx)
        points.append(p)
        connections.append([])
        return idx

    for i, ent in enumerate(entities):
        pts = _entity_points_2d(ent)
        if len(pts) < 2 or not np.all(np.isfinite(pts)):
            return None
        if ent["kind"] == "circle":
            loops.append([ent])
            continue
        a, b = (point_id(p) for p in pts[:2])
        if a == b:
            return None
        connections[a].append((b, i))
        connections[b].append((a, i))

    if any(len(neighbors) != 2 for neighbors in connections):
        return None
    seen = set()
    for i in range(len(connections)):
        if i in seen:
            continue
        node, previous = i, -1
        loop = []
        while node not in seen:
            seen.add(node)
            a, b = connections[node]
            node, edge = a if a[1] != previous else b
            loop.append(entities[edge])
            previous = edge
        loops.append(loop)
    return loops


def _cut_loop_count(entities: List[Dict[str, Any]]) -> int:
    loops = _cut_loops(entities)
    return -1 if loops is None else len(loops)


def _clean_bend_boundary(loop):
    """Join only exchange noise on a proven degree-two loop, keeping analytic arcs."""
    if len(loop) < 2:
        return loop
    result = list(loop)
    tips = [_entity_points_2d(e)[:2] for e in result]
    for i, current in enumerate(tips):
        previous = tips[i-1]
        if math.dist(previous[1], current[0]) <= 1e-9:
            continue
        gap, left, right = min((math.dist(a, b), j, k) for j, a in enumerate(previous)
                               for k, b in enumerate(current))
        if not 1e-9 < gap <= 1e-5:
            continue
        if result[i]["kind"] == "line":
            current[right] = previous[left]
            result[i] = {**result[i], f"p{right}": current[right]}
        elif result[i-1]["kind"] == "line":
            previous[left] = current[right]
            result[i-1] = {**result[i-1], f"p{left}": previous[left]}
    # Adjacent lines sometimes go out and back along the same tangent.
    # Collapse only their zero-width overlap, never a notch or an arc.
    i = 0
    while i < len(result) and len(result) > 3:
        left, right = result[i-1], result[i]
        i += 1
        if left["kind"] != "line" or right["kind"] != "line":
            continue
        a, b = left["p0"], left["p1"]
        c, d = right["p0"], right["p1"]
        if math.dist(a,c) < 1e-9 or math.dist(a,d) < 1e-9:
            a, b = b, a
        if math.dist(b,d) < 1e-9:
            c, d = d, c
        if math.dist(b,c) > 1e-9 or math.dist(a,d) < 1e-4:
            continue
        u, v = b-a, d-c
        if (u @ v < 0 and max(math.hypot(*u), math.hypot(*v)) <= .55
                and abs(u[0]*v[1]-u[1]*v[0]) <= 1e-9 * min(math.hypot(*u),math.hypot(*v))):
            result[i-2] = {"kind": "line", "p0": a, "p1": d}
            result.pop(i-1)
            i = max(0, i-2)
    return result


def _assign_cut_layers(outer, inner):
    # An opening can cross a fold. Its full wire may include pieces of the
    # outer wires of individual flanges and bend surfaces.
    loops = _cut_loops(outer + inner)
    if not loops:
        return None
    boundary = max(loops, key=lambda loop: np.prod(np.ptp(
        [p for ent in loop for p in _entity_points_2d(ent)], axis=0)))
    return boundary, [ent for loop in loops if loop is not boundary for ent in loop]


def _shift_entity(ent: Dict[str, Any], offset: np.ndarray) -> Dict[str, Any]:
    out = dict(ent)
    if ent["kind"] == "line":
        out["p0"] = ent["p0"] + offset
        out["p1"] = ent["p1"] + offset
    else:
        out["center"] = ent["center"] + offset
    return out


def _flange_2d_triangles(face: TopoDS_Face, mat4: np.ndarray) -> List[np.ndarray]:
    loc = TopLoc_Location()
    tri = BRep_Tool.Triangulation_s(face, loc)
    if tri is None:
        BRepMesh_IncrementalMesh(face, 0.5, False, 0.5)
        tri = BRep_Tool.Triangulation_s(face, loc)
    if tri is None:
        return []
    trsf = loc.Transformation()
    nodes = [
        _apply_rigid(mat4, _vec(tri.Node(i).Transformed(trsf)))[:2]
        for i in range(1, tri.NbNodes() + 1)
    ]
    tris = []
    for ti in range(1, tri.NbTriangles() + 1):
        t = tri.Triangle(ti)
        i1, i2, i3 = t.Get()
        p1, p2, p3 = nodes[i1 - 1], nodes[i2 - 1], nodes[i3 - 1]
        area = 0.5 * abs((p2[0] - p1[0]) * (p3[1] - p1[1]) - (p3[0] - p1[0]) * (p2[1] - p1[1]))
        if area > 1e-4:
            tris.append(np.stack([p1, p2, p3], axis=0))
    return tris


def _tris_overlap(t1: np.ndarray, t2: np.ndarray, eps: float = 0.2) -> bool:
    for tri in (t1, t2):
        for i in range(3):
            edge = tri[(i + 1) % 3] - tri[i]
            n = np.array([-edge[1], edge[0]])
            norm = np.linalg.norm(n)
            if norm < 1e-9:
                continue
            n /= norm
            p1 = t1 @ n
            p2 = t2 @ n
            if p1.max() <= p2.min() + eps or p2.max() <= p1.min() + eps:
                return False
    return True


def _check_flanges_self_intersection(flange_tris: List[List[np.ndarray]]) -> bool:
    bounds = []
    for tris in (np.asarray(tris) for tris in flange_tris if tris):
        low, high = tris.min(axis=1), tris.max(axis=1)
        bounds.append((tris, low, high, low.min(axis=0), high.max(axis=0)))
    for i, (a, low_a, high_a, lo_a, hi_a) in enumerate(bounds):
        for b, low_b, high_b, lo_b, hi_b in bounds[i + 1:]:
            if np.any(hi_a <= lo_b + 0.3) or np.any(hi_b <= lo_a + 0.3):
                continue
            for ta, low, high in zip(a, low_a, high_a):
                candidates = np.all((high > low_b) & (high_b > low), axis=1)
                if any(_tris_overlap(ta, tb, eps=0.25) for tb in b[candidates]):
                    return True
    return False


def _bend_contours(
    cylinder: Dict[str, Any], bend: Dict[str, Any], seam_edges: Sequence[Any],
    flange_frame: np.ndarray, across: np.ndarray, allowance: float,
    deflection: float,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Project the actual boundaries of a cylindrical bend onto its neutral surface."""
    origin = sum(_edge_endpoints_3d(seam_edges[0])) * 0.5
    axis = bend["axis_dir"]
    axis_point = bend["axis_pt"]
    start_radial = origin - axis_point
    start_radial -= (start_radial @ axis) * axis
    start_radial = _unit(start_radial)
    tangent = np.cross(axis, start_radial)
    if float(cylinder["mid_radial"] @ tangent) < 0:
        tangent = -tangent
    origin_2d = _apply_rigid(flange_frame, origin)[:2]
    along_2d = flange_frame[:2, :3] @ axis
    across_2d = flange_frame[:2, :3] @ across
    sweep = bend["angle"]

    def project(point: Any) -> np.ndarray:
        p = _vec(point)
        r = p - axis_point
        angle = math.atan2(float(r @ tangent), float(r @ start_radial))
        if angle < -math.pi / 2 and sweep > math.pi - 0.01:
            angle += 2 * math.pi
        if not -0.002 <= angle <= sweep + 0.002:
            raise BlankingError("圆弧折弯边界超出匹配的折弯角度")
        return origin_2d + float((p - origin) @ axis) * along_2d + angle / sweep * allowance * across_2d

    skipped = TopTools_IndexedMapOfShape()
    for edge in seam_edges:
        skipped.Add(edge)
    face = cylinder["face"]
    outer_wire = BRepTools.OuterWire_s(face)
    wmap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(face, TopAbs_WIRE, wmap)
    outer, inner = [], []
    for wi in range(1, wmap.Extent() + 1):
        wire = TopoDS.Wire_s(wmap.FindKey(wi))
        target = outer if wire.IsSame(outer_wire) else inner
        explorer = BRepTools_WireExplorer(wire, face)
        while explorer.More():
            edge = explorer.Current()
            explorer.Next()
            if skipped.Contains(edge):
                continue
            curve = BRepAdaptor_Curve(edge)
            ctype = curve.GetType()
            if ctype == GeomAbs_Line or (ctype == GeomAbs_Circle and
                    abs(float(_vec(curve.Circle().Axis().Direction()) @ axis)) > TOL_NORM):
                pts = [project(curve.Value(u)) for u in (curve.FirstParameter(), curve.LastParameter())]
            else:
                samples = GCPnts_UniformDeflection(curve, deflection)
                if not samples.IsDone() or samples.NbPoints() < 2:
                    raise BlankingError("折弯区切边无法按公差展开")
                pts = [project(samples.Value(i)) for i in range(1, samples.NbPoints() + 1)]
            target.extend({"kind": "line", "p0": a, "p1": b} for a, b in zip(pts, pts[1:])
                          if np.linalg.norm(b - a) > 1e-4)
    return outer, inner


def _cut_sides_deviation(top: List[Dict[str, Any]], bottom: List[Dict[str, Any]]) -> float:
    if not top or not bottom:
        return math.inf if top or bottom else 0.0
    from shapely import linestrings, points
    from shapely.strtree import STRtree

    a, b = ([_cut_curve_points(e) for e in side] for side in (top, bottom))
    # The discrete Hausdorff check is the largest vertex-to-curve distance in
    # either direction. Index the curves so dense STEP trims need no all-pairs walk.
    deviation = 0.0
    for source, target in ((a, b), (b, a)):
        indices = np.repeat(np.arange(len(target)), [len(trace) for trace in target])
        curves = linestrings(np.concatenate(target), indices=indices)
        _, distances = STRtree(curves).query_nearest(
            points(np.concatenate(source)), return_distance=True, all_matches=False)
        deviation = max(deviation, float(distances.max()))
    return deviation


def _cut_curve_points(ent: Dict[str, Any]) -> np.ndarray:
    if ent["kind"] == "line":
        return np.asarray([ent["p0"], ent["p1"]])
    radius = ent["radius"]
    start = ent.get("start_deg", 0)
    sweep = (ent["end_deg"] - start) % 360 if ent["kind"] == "arc" else 360
    segments = max(4, math.ceil(math.radians(sweep) / (2 * math.acos(max(0.0, 1.0 - 0.01 / radius)))))
    angles = np.radians(np.linspace(start, start + sweep, segments + 1))
    return ent["center"] + radius * np.column_stack((np.cos(angles), np.sin(angles)))


def _cut_traces(entities: List[Dict[str, Any]]) -> List[np.ndarray]:
    traces = [_cut_curve_points(e) for e in entities]
    endpoints = {}
    # Snap endpoints at CAD exchange precision. Retain the original analytic arcs in DXF.
    for trace in traces:
        for index in (0, -1):
            p = trace[index]
            x, y = (math.floor(float(v) * 10000) for v in p)
            other = next((q for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                          for q in endpoints.get((x + dx, y + dy), ())
                          if np.linalg.norm(p - q) <= 0.0001), None)
            if other is None:
                endpoints.setdefault((x, y), []).append(p.copy())
            else:
                trace[index] = other
    return traces


def _cut_polygons(traces):
    from shapely.geometry import LineString
    from shapely.ops import polygonize

    lines = [LineString(trace) for trace in traces]
    regions = list(polygonize(lines))
    if abs(sum(line.length for line in lines) - sum(region.exterior.length for region in regions)) > 0.00001:
        return None
    return regions


def _recover_cut_outline(entities, traces):
    """Remove only sampled tangency spurs within the curve discretization tolerance."""
    from shapely.geometry import LineString
    from shapely.ops import polygonize, unary_union

    noded = unary_union([LineString(t) for t in traces])
    regions = sorted(polygonize(noded), key=lambda region: region.area, reverse=True)
    if not regions:
        return None
    main, *slivers = regions
    distance = noded.hausdorff_distance(main.exterior)
    # At a tangent an edge can double back along itself with zero cut width.
    # A positive-width sliver must also fit within the sampling tolerance.
    retraced = bool(slivers) and all(p.area <= p.length * 1e-7 for p in slivers)
    if (not main.is_valid or sum(p.area for p in slivers) > 0.001
            or distance > (0.55 if retraced else 0.025)):
        return None
    points = list(main.exterior.coords)
    boundary = list(zip(points, points[1:]))

    def edge_key(a, b):
        return tuple(sorted((tuple(a), tuple(b))))

    boundary_keys = {edge_key(a, b) for a, b in boundary}
    arc_keys = set()
    recovered = []
    for entity, trace in zip(entities, traces):
        if entity["kind"] == "line":
            continue
        keys = {edge_key(a, b) for a, b in zip(trace, trace[1:])}
        if not keys <= boundary_keys or keys & arc_keys:
            return None
        arc_keys.update(keys)
        recovered.append(entity)
    recovered.extend({"kind": "line", "p0": np.array(a), "p1": np.array(b)}
                     for a, b in boundary if edge_key(a, b) not in arc_keys)
    return recovered if _cut_loop_count(recovered) == 1 else None


def _validate_bent_cuts(outer, inner, allow_recovery=False):
    """Check the toolpaths and return the verified material polygon."""
    from shapely.geometry import MultiPolygon, Polygon

    outside_trace = _cut_traces(outer)
    outside = _cut_polygons(outside_trace)
    if outside is None and allow_recovery:
        recovered = _recover_cut_outline(outer, outside_trace)
        if recovered is not None:
            return _validate_bent_cuts(recovered, inner)
    if outside is None or len(outside) != 1 or not outside[0].is_valid:
        return None
    holes = _cut_polygons(_cut_traces(inner))
    if holes is None or not MultiPolygon(holes).is_valid:
        return None
    edge = outside[0]
    if not all(edge.contains(hole) and edge.boundary.disjoint(hole) for hole in holes):
        return None
    return outer, Polygon(edge.exterior, [hole.exterior for hole in holes])


def _trim_bend_lines(bends, material):
    from shapely.geometry import LineString

    for bend in bends:
        line = LineString([bend["p0"], bend["p1"]])
        inside = material.intersection(line)
        for portion in getattr(inside, "geoms", (inside,)):
            if portion.geom_type == "LineString" and portion.length > 0.001:
                yield {**bend, "p0": np.array(portion.coords[0]), "p1": np.array(portion.coords[-1])}


def _reference_pattern(record, thickness):
    """Read a verified drawing's actual cut curves and keep its manufacturing dimensions."""
    pattern = record["pattern"]

    def point(values):
        xy = np.asarray(values, dtype=float)
        if xy.shape != (2,) or not np.all(np.isfinite(xy)):
            raise ValueError("invalid drawing coordinate")
        return xy

    def cuts(entities):
        decoded = []
        for e in entities:
            kind = e["kind"]
            if kind == "line":
                decoded.append({"kind": kind, "p0": point(e["p0"]), "p1": point(e["p1"])})
            elif kind in ("circle", "arc"):
                radius = float(e["radius"])
                if not math.isfinite(radius) or radius <= 0:
                    raise ValueError("invalid drawing radius")
                item = {"kind": kind, "center": point(e["center"]), "radius": radius}
                if kind == "arc":
                    start, end = float(e["start_deg"]), float(e["end_deg"])
                    if not (math.isfinite(start) and math.isfinite(end)):
                        raise ValueError("invalid drawing arc")
                    item.update(start_deg=start, end_deg=end)
                decoded.append(item)
            else:
                raise ValueError("unsupported drawing curve")
        return decoded

    try:
        if abs(float(pattern["thicknessMm"]) - thickness) > TOL_LEN:
            raise ValueError("thickness mismatch")
        outer, inner = cuts(pattern["outer"]), cuts(pattern["inner"])
        if _cut_loop_count(outer) != 1 or _cut_loop_count(inner) != pattern["cutoutCount"]:
            raise ValueError("drawing loops mismatch")
        checked = _validate_bent_cuts(outer, inner)
        if checked is None:
            raise ValueError("invalid cut region")
        bends = [{**b, "p0": point(b["p0"]), "p1": point(b["p1"])} for b in pattern["bends"]]
        marks = list(_trim_bend_lines(bends, checked[1]))
        norm = _normalize_2d_drawing(outer, inner, marks)
    except (TypeError, ValueError, KeyError):
        return {"status": "manual_review", "kind": "reference_pattern_mismatch",
                "note": "登记工艺图的板厚、轮廓或折弯数据与此件不符"}
    return {"status": "ok", "kind": "source_pattern", "note": "按同版原工艺图下料",
            "widthMm": norm["width"], "heightMm": norm["height"], "outer": norm["outer"],
            "inner": norm["inner"], "bends": norm["bends"], "bendCount": pattern["bendCount"],
            "cutoutCount": pattern["cutoutCount"]}


def _flat_wire_entities(face: TopoDS_Face, wire: Any, mat: np.ndarray, adjacent_faces: Any) -> List[Dict[str, Any]]:
    """Recover a full circular cut when the imported wire uses spline segments on a cylinder."""
    edges = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(wire, TopAbs_EDGE, edges)
    reference = None
    for index in range(1, edges.Extent() + 1):
        edge = edges.FindKey(index)
        wall = None
        for attached in adjacent_faces.FindFromKey(edge):
            surf = BRepAdaptor_Surface(TopoDS.Face_s(attached))
            if surf.GetType() == GeomAbs_BSplineSurface:
                surf = _spline_cylinder(surf) or surf
            if surf.GetType() == GeomAbs_Cylinder:
                cylinder = surf.Cylinder()
                if abs(float(_vec(cylinder.Axis().Direction()) @ mat[2, :3])) > 1.0 - 1e-9:
                    wall = _apply_rigid(mat, _vec(cylinder.Location()))[:2], float(cylinder.Radius())
                    break
        if wall is None or (reference is not None and
                (np.linalg.norm(wall[0] - reference[0]) > 1e-5 or abs(wall[1] - reference[1]) > 1e-5)):
            return _wire_to_2d_entities(face, wire, mat)
        reference = wall
    if reference is not None:
        center, radius = reference
        length = GProp_GProps()
        BRepGProp.LinearProperties_s(wire, length)
        circumference = math.tau * radius
        if abs(float(length.Mass()) - circumference) <= max(0.002, circumference * 0.0001):
            return [{"kind": "circle", "center": center, "radius": radius}]
    return _wire_to_2d_entities(face, wire, mat)


def _same_segmented_bend(link: Dict[str, Any], segment: Dict[str, Any]) -> bool:
    """Relief slots can divide one fold into several nonoverlapping bend strips."""
    a, b = link["bend"], segment["bend"]
    if (link["in_side"] != segment["in_side"] or link["out_side"] != segment["out_side"]
            or abs(a["angle"] - b["angle"]) > 1e-5
            or abs(a["r_in"] - b["r_in"]) > 0.001 or abs(a["r_out"] - b["r_out"]) > 0.001
            or a["axis_dir"] @ b["axis_dir"] < 1.0 - 1e-9
            or a["inner"]["mid_radial"] @ b["inner"]["mid_radial"] < 1.0 - 1e-9):
        return False
    offset = b["axis_pt"] - a["axis_pt"]
    if np.linalg.norm(offset - (offset @ a["axis_dir"]) * a["axis_dir"]) > 0.001:
        return False
    return all(
        min(p["bend"]["ax_hi"], b["ax_hi"]) - max(p["bend"]["ax_lo"], b["ax_lo"]) <= 0.001
        for p in link["segments"]
    )


def _complex_cut_walls(complex_faces, flange_pairs, bends, edge_faces, face_map) -> bool:
    """Every unmodeled surface must be on a wall joining corresponding sheet sides."""
    patches = [(fa["idx"], fb["idx"]) for fa, fb in flange_pairs]
    patches.extend((b["inner"]["idx"], b["outer"]["idx"]) for b in bends)
    mate = {f: other for a, b in patches for f, other in ((a, b), (b, a))}
    checked = set()
    for idx in complex_faces:
        if idx in checked:
            continue
        checked.add(idx)
        stack, touched = [idx], set()
        while stack:
            face = face_map.FindKey(stack.pop())
            edges = TopTools_IndexedMapOfShape()
            TopExp.MapShapes_s(face, TopAbs_EDGE, edges)
            for i in range(1, edges.Extent() + 1):
                for neighbor in edge_faces.FindFromKey(edges.FindKey(i)):
                    fi = face_map.FindIndex(neighbor)
                    if fi in mate:
                        touched.add(fi)
                    elif fi not in checked:
                        checked.add(fi)
                        stack.append(fi)
        if not touched or any(mate[face] not in touched for face in touched):
            return False
    return True


def unfold_sheet_metal(
    shape: TopoDS_Shape,
    cls_info: Dict[str, Any],
    k_factor: float,
    sig: PartSignature,
    *,
    fine_curves: bool = False,
) -> Dict[str, Any]:
    """Unfold flat_plate or straight-bend bent_sheet into 2D DXF primitives."""
    thickness = cls_info["thicknessMm"]
    flange_pairs = cls_info["flange_pairs"]
    bends = cls_info["bends"]
    unmatched = cls_info["unmatched_bends"]

    complex_faces = {i for i, (_, _, stype, _, _) in enumerate(sig.faces, 1)
                     if stype not in (GeomAbs_Plane, GeomAbs_Cylinder, GeomAbs_Cone)}
    verify_both_sides = bool(complex_faces)
    if complex_faces and not bends and not cls_info["prismatic_plate"]:
        return {"status": "manual_review", "kind": "complex_surface",
                "note": "曲面无法对应为等厚可展板面，需核对成形工艺或提供原始展开"}

    if unmatched:
        return {"status": "manual_review", "kind": "unmatched_bend", "note": "存在非成对或变半径折弯特征，需人工核对展开"}

    # Case 1: 0-bend flat plate
    if not bends:
        if not cls_info["prismatic_plate"]:
            return {"status": "manual_review", "kind": "non_prismatic_plate", "note": "板件表面或两侧轮廓不同，需核对台阶、沉孔等加工结构"}
        fa, fb = max(flange_pairs, key=lambda p: p[0]["area"] + p[1]["area"])
        base_info = fa if fa["area"] >= fb["area"] else fb
        face = base_info["face"]
        outer_wire = BRepTools.OuterWire_s(face)
        mat4 = _flat_plate_frame(base_info, outer_wire)
        adjacent_faces = TopTools_IndexedDataMapOfShapeListOfShape()
        TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, adjacent_faces)
        outer_ents = _flat_wire_entities(face, outer_wire, mat4, adjacent_faces)
        inner_ents: List[Dict[str, Any]] = []
        wmap = TopTools_IndexedMapOfShape()
        TopExp.MapShapes_s(face, TopAbs_WIRE, wmap)
        for wi in range(1, wmap.Extent() + 1):
            w = TopoDS.Wire_s(wmap.FindKey(wi))
            if not w.IsSame(outer_wire):
                inner_ents.extend(_flat_wire_entities(face, w, mat4, adjacent_faces))

        if not outer_ents:
            return {"status": "manual_review", "kind": "empty_contour", "note": "基面轮廓提取失败，需人工核对"}

        norm = _normalize_2d_drawing(outer_ents, inner_ents, [])
        return {
            "status": "ok",
            "kind": "flat_plate",
            "note": "",
            "widthMm": norm["width"],
            "heightMm": norm["height"],
            "outer": norm["outer"],
            "inner": norm["inner"],
            "bends": [],
        }

    # Case 2: Bent sheet metal -> build flange-bend topological graph
    face_to_flange: Dict[int, Tuple[int, int]] = {}
    for fi, (fa, fb) in enumerate(flange_pairs):
        face_to_flange[fa["idx"]] = (fi, 0)
        face_to_flange[fb["idx"]] = (fi, 1)

    # Map every edge -> list of face indices
    edge_face_map = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, edge_face_map)
    fmap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, TopAbs_FACE, fmap)
    # Two-sided contour agreement already checks tiny spline trims. Require
    # paired wall topology as additional evidence for substantial curved patches.
    complex_area = sum(sig.faces[i - 1][3] for i in complex_faces)
    if (complex_area > sig.area * 0.001
            and not _complex_cut_walls(complex_faces, flange_pairs, bends, edge_face_map, fmap)):
        return {"status": "manual_review", "kind": "complex_surface",
                "note": "未能确认复杂曲面只属于贯穿切边，需核对曲面成形或原始展开"}

    def axial_neighbors(cylinder: Dict[str, Any]) -> Dict[int, List[Any]]:
        neighbors: Dict[int, List[Any]] = {}
        emap = TopTools_IndexedMapOfShape()
        TopExp.MapShapes_s(cylinder["face"], TopAbs_EDGE, emap)
        for ei in range(1, emap.Extent() + 1):
            edge = TopoDS.Edge_s(emap.FindKey(ei))
            curve = BRepAdaptor_Curve(edge)
            if (curve.GetType() != GeomAbs_Line
                    or abs(float(_vec(curve.Line().Direction()) @ cylinder["axis_dir"])) < 1.0 - 1e-8):
                continue
            for face in edge_face_map.FindFromKey(edge):
                idx = fmap.FindIndex(face)
                if idx != cylinder["idx"]:
                    neighbors.setdefault(idx, []).append(edge)
        return neighbors

    adj: Dict[int, List[Dict[str, Any]]] = {i: [] for i in range(len(flange_pairs))}
    links: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}
    terminal_bends = []
    for b in bends:
        inside, outside = axial_neighbors(b["inner"]), axial_neighbors(b["outer"])
        in_sides = [(face_to_flange[idx], edges) for idx, edges in inside.items() if idx in face_to_flange]
        out_sides = [(face_to_flange[idx], edges) for idx, edges in outside.items() if idx in face_to_flange]
        in_touches = {fi: (side, edges) for (fi, side), edges in in_sides}
        out_touches = {fi: (side, edges) for (fi, side), edges in out_sides}
        common = sorted(in_touches)
        if (in_touches.keys() != out_touches.keys()
                or len(in_sides) != len(common) or len(out_sides) != len(common)
                or any(in_touches[fi][0] == out_touches[fi][0] for fi in common)
                or len(common) not in (1, 2)):
            return {
                "status": "manual_review",
                "kind": "bent_topology",
                "note": "未能确认折弯两侧与等厚板面或自由边的连接",
            }
        segment = {
            "bend": b,
            "in_side": {fi: in_touches[fi][0] for fi in common},
            "out_side": {fi: out_touches[fi][0] for fi in common},
            "in_edges": {fi: in_touches[fi][1] for fi in common},
            "out_edges": {fi: out_touches[fi][1] for fi in common},
        }
        if len(common) == 1:
            # Both cylinders end at the same planar thickness face. Keep this
            # edge as a cut while consuming the actual flange seam.
            ends = [idx for idx in inside.keys() & outside.keys()
                    if sig.faces[idx - 1][2] == GeomAbs_Plane and idx not in face_to_flange
                    and len(inside[idx]) == len(outside[idx]) == 1]
            if len(ends) != 1:
                return {"status": "manual_review", "kind": "bent_topology",
                        "note": "圆弧段末端未确认有共同的板厚端面"}
            terminal_bends.append((common[0], segment))
            verify_both_sides = True
            continue
        u, v = common
        between = links.setdefault((u, v), [])
        same = next((link for link in between if _same_segmented_bend(link, segment)), None)
        if same:
            same["segments"].append(segment)
            verify_both_sides = True
        else:
            link = {**segment, "u": u, "v": v, "segments": [segment]}
            between.append(link)
            adj[u].append(link)
            adj[v].append(link)

    # Verify connected & acyclic graph
    root = max(range(len(flange_pairs)), key=lambda idx: flange_pairs[idx][0]["area"] + flange_pairs[idx][1]["area"])
    visited_order: List[int] = [root]
    parent_edge: Dict[int, Optional[Dict[str, Any]]] = {root: None}
    q = deque([root])
    while q:
        curr = q.popleft()
        for e in adj[curr]:
            nxt = e["v"] if e["u"] == curr else e["u"]
            if nxt not in parent_edge:
                parent_edge[nxt] = e
                visited_order.append(nxt)
                q.append(nxt)
            elif parent_edge[curr] is not e:
                # Cycle detected (e.g. closed box/tube)
                return {"status": "manual_review", "kind": "cyclic_bends",
                        "note": "成形面闭合成环，缺少明确的展开开缝或拼接位置"}

    if len(visited_order) != len(flange_pairs):
        return {"status": "manual_review", "kind": "disconnected_flanges", "note": "存在未连通法兰，需人工核对展开"}

    # Assign consistent TOP side (0 or 1) for every flange via BFS
    top_side: Dict[int, int] = {root: 0}
    for curr in visited_order:
        if curr == root:
            continue
        e = parent_edge[curr]
        assert e is not None
        prev = e["v"] if e["u"] == curr else e["u"]
        prev_top = top_side[prev]
        if e["in_side"][prev] == prev_top:
            top_side[curr] = e["in_side"][curr]
        else:
            top_side[curr] = e["out_side"][curr]

    # Build 3D -> 2D unfolded transforms for each flange
    root_top = flange_pairs[root][top_side[root]]
    root_wire = BRepTools.OuterWire_s(root_top["face"])
    M_flange: Dict[int, np.ndarray] = {root: _flat_plate_frame(root_top, root_wire)}

    cut_sides = (0, 1) if verify_both_sides else (0,)
    skip_edges_by_flange = {(i, side): TopTools_IndexedMapOfShape()
                            for i in range(len(flange_pairs)) for side in cut_sides}
    bend_lines_2d: List[Dict[str, Any]] = []
    outer_by_side = {side: [] for side in cut_sides}
    inner_by_side = {side: [] for side in cut_sides}

    def development(segment, flange):
        b = segment["bend"]
        inside = segment["in_side"][flange] == top_side[flange]
        seams = segment["in_edges"] if inside else segment["out_edges"]
        mid = sum(_edge_endpoints_3d(seams[flange][0])) * 0.5
        cyl = b["inner"] if inside else b["outer"]
        normal = flange_pairs[flange][top_side[flange]]["normal"]
        perp = _unit(np.cross(normal, b["axis_dir"]))
        across = perp if float((cyl["mid_pt"] - mid) @ perp) >= 0.0 else -perp
        allowance = b["angle"] * (b["r_in"] + k_factor * thickness)
        return inside, across, allowance

    def add_bend_contours(segment, prev, curr, inside, across, allowance):
        b = segment["bend"]
        for side in cut_sides:
            use_inside = inside != bool(side)
            cyl = b["inner"] if use_inside else b["outer"]
            seams = segment["in_edges"] if use_inside else segment["out_edges"]
            prev_edges, curr_edges = seams[prev], seams.get(curr, [])
            for edge in prev_edges:
                skip_edges_by_flange[prev, side].Add(edge)
            for edge in curr_edges:
                skip_edges_by_flange[curr, side].Add(edge)
            outer, inner = _bend_contours(cyl, b, prev_edges + curr_edges, M_flange[prev], across, allowance,
                                          0.0015 if fine_curves else 0.015)
            outer_by_side[side].extend(outer)
            inner_by_side[side].extend(inner)

        seam = (segment["in_edges"] if inside else segment["out_edges"])[prev][0]
        mid = sum(_edge_endpoints_3d(seam)) * 0.5
        axis = b["axis_dir"]
        origin = mid - float(mid @ axis) * axis
        shift = 0.5 * allowance * (M_flange[prev][:2, :3] @ across)
        p0, p1 = (_apply_rigid(M_flange[prev], origin + pos * axis)[:2] + shift
                  for pos in (b["ax_lo"], b["ax_hi"]))
        bend_lines_2d.append({
            "p0": p0,
            "p1": p1,
            "direction": "UP" if inside else "DOWN",
            "angleDeg": round(math.degrees(b["angle"]), 2),
            "radiusMm": round(b["r_in"], 2),
            "baMm": round(allowance, 3),
        })

    for curr in visited_order:
        if curr == root:
            continue
        e = parent_edge[curr]
        assert e is not None
        prev = e["v"] if e["u"] == curr else e["u"]
        b = e["bend"]

        prev_top = flange_pairs[prev][top_side[prev]]
        curr_top = flange_pairs[curr][top_side[curr]]
        n_u = prev_top["normal"]
        n_v = curr_top["normal"]

        # Choose rotation sign around bend axis aligning n_v -> n_u
        ax_dir = b["axis_dir"]
        ax_pt = b["axis_pt"]
        angle = b["angle"]
        R_pos = _rodrigues_matrix(ax_dir, angle)
        R_neg = _rodrigues_matrix(ax_dir, -angle)
        R_bend = R_pos if float(np.dot(R_pos @ n_v, n_u)) >= float(np.dot(R_neg @ n_v, n_u)) else R_neg
        if float(np.dot(R_bend @ n_v, n_u)) < 0.995:
            return {"status": "manual_review", "kind": "non_aligned_bend", "note": "折弯角度与法兰法向不匹配，需人工核对"}

        inside, out_u, ba = development(e, prev)
        M_step = _make_translation(out_u * ba) @ _make_rigid_from_rot_center(R_bend, ax_pt)
        M_flange[curr] = M_flange[prev] @ M_step
        for segment in e["segments"]:
            add_bend_contours(segment, prev, curr, inside, out_u, ba)

    for flange, segment in terminal_bends:
        add_bend_contours(segment, flange, None, *development(segment, flange))

    # Collect outer & inner contours across all flanges + check 2D self-intersection
    flange_tris: List[List[np.ndarray]] = []

    for fi in range(len(flange_pairs)):
        mat4 = M_flange[fi]
        top_face = flange_pairs[fi][top_side[fi]]["face"]
        flange_tris.append(_flange_2d_triangles(top_face, mat4))
        for side in cut_sides:
            face = flange_pairs[fi][top_side[fi] ^ side]["face"]
            outer_wire = BRepTools.OuterWire_s(face)
            outer_by_side[side].extend(_wire_to_2d_entities(
                face, outer_wire, mat4, skip_edges_by_flange[fi, side], 0.005 if fine_curves else 0.05))
            wmap = TopTools_IndexedMapOfShape()
            TopExp.MapShapes_s(face, TopAbs_WIRE, wmap)
            for wi in range(1, wmap.Extent() + 1):
                w = TopoDS.Wire_s(wmap.FindKey(wi))
                if not w.IsSame(outer_wire):
                    inner_by_side[side].extend(_wire_to_2d_entities(
                        face, w, mat4, deflection=0.005 if fine_curves else 0.05))

    if _check_flanges_self_intersection(flange_tris):
        return {"status": "manual_review", "kind": "self_intersection", "note": "展开后法兰区域存在几何干涉重叠，需人工核对工艺"}

    cut_layers = [_assign_cut_layers(outer_by_side[side], inner_by_side[side]) for side in cut_sides]
    if any(layers is None for layers in cut_layers):
        return {"status": "manual_review", "kind": "invalid_cut_contour",
                "note": "展开切割层存在开口、分叉或缺少外轮廓"}
    outer, inner = cut_layers[0]
    if verify_both_sides:
        bottom_outer, bottom_inner = cut_layers[1]
        deviation = max(_cut_sides_deviation(outer, bottom_outer), _cut_sides_deviation(inner, bottom_inner))
        if deviation > 0.08:
            # Distinguish coarse spline sampling from a real difference in the cut on each side.
            if complex_faces and not fine_curves and deviation <= 0.18:
                return unfold_sheet_metal(shape, cls_info, k_factor, sig, fine_curves=True)
            detail = f"最大偏差 {deviation:.3f} mm" if math.isfinite(deviation) else "两面的内外切口数量类型不同"
            return {"status": "manual_review", "kind": "cut_sides_differ",
                    "note": f"板材两面的切割轮廓不一致（{detail}），需确认加工基准"}

    # Compare both original skins first. A zero-width tangent spur can appear on
    # just one skin. The final wire must still pass the complete topology check.
    raw_outer = outer
    outer = _clean_bend_boundary(raw_outer)
    checked = _validate_bent_cuts(outer, inner, allow_recovery=verify_both_sides)
    if checked is None:
        return {"status": "manual_review", "kind": "cut_contour_intersection",
                "note": "展开轮廓存在自交、重边或内轮廓越界"}
    cut_outer, material = checked
    bend_marks = list(_trim_bend_lines(bend_lines_2d, material))
    norm = _normalize_2d_drawing(cut_outer, inner, bend_marks)
    note = ""
    if verify_both_sides:
        note = "已核对板材两面的展开轮廓"
    if fine_curves:
        note += "，曲线已按更细公差重算"
    if cut_outer is not outer or len(cut_outer) != len(raw_outer):
        note += "，已修整折弯切边相切处的微小回线"
    return {
        "status": "ok",
        "kind": "bent_sheet",
        "note": note,
        "widthMm": norm["width"],
        "heightMm": norm["height"],
        "outer": norm["outer"],
        "inner": norm["inner"],
        "bends": norm["bends"],
        # Count completed through contours including openings straddling a bend.
        "cutoutCount": len(material.interiors),
        "bendCount": sum(len(edges) for edges in links.values()) + len(terminal_bends),
    }


def _flat_plate_frame(info: Dict[str, Any], outer_wire: Any) -> np.ndarray:
    """Choose the smallest stock rectangle among the outer-edge directions."""
    normal = info["normal"]
    directions = [info["u_ax"]]
    emap = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(outer_wire, TopAbs_EDGE, emap)
    for i in range(1, emap.Extent() + 1):
        edge = TopoDS.Edge_s(emap.FindKey(i))
        curve = BRepAdaptor_Curve(edge)
        if curve.GetType() != GeomAbs_Line:
            continue
        direction = _vec(curve.Line().Direction())
        if all(abs(float(direction @ u)) < 1.0 - 1e-10 and
               abs(float(direction @ np.cross(normal, u))) < 1.0 - 1e-10 for u in directions):
            directions.append(direction)

    def frame(u: np.ndarray) -> np.ndarray:
        mat = np.eye(4)
        mat[:3, :3] = [u, np.cross(normal, u), normal]
        mat[:3, 3] = -mat[:3, :3] @ info["com"]
        return mat

    best_area = math.inf
    best = frame(directions[0])
    for u in directions:
        mat = frame(u)
        entities = _wire_to_2d_entities(info["face"], outer_wire, mat)
        if not entities:
            continue
        width, height = np.ptp([p for ent in entities for p in _entity_points_2d(ent)], axis=0)
        if width * height < best_area - 1e-6:
            best_area = width * height
            best = mat if width >= height else frame(mat[1, :3])
    return best


def _edge_endpoints_3d(edge: Any) -> Tuple[np.ndarray, np.ndarray]:
    c = BRepAdaptor_Curve(edge)
    return _vec(c.Value(c.FirstParameter())), _vec(c.Value(c.LastParameter()))


def _normalize_2d_drawing(
    outer_ents: List[Dict[str, Any]],
    inner_ents: List[Dict[str, Any]],
    bend_lines: List[Dict[str, Any]],
) -> Dict[str, Any]:
    pts: List[np.ndarray] = []
    for ent in outer_ents:
        pts.extend(_entity_points_2d(ent))
    arr = np.asarray(pts, dtype=float)
    min_x, min_y = float(arr[:, 0].min()), float(arr[:, 1].min())
    max_x, max_y = float(arr[:, 0].max()), float(arr[:, 1].max())
    shift = np.array([-min_x, -min_y], dtype=float)

    norm_outer = [_shift_entity(e, shift) for e in outer_ents]
    norm_inner = [_shift_entity(e, shift) for e in inner_ents]
    norm_bends = []
    for b in bend_lines:
        nb = dict(b)
        nb["p0"] = b["p0"] + shift
        nb["p1"] = b["p1"] + shift
        norm_bends.append(nb)

    return {
        "width": round(max_x - min_x, 3),
        "height": round(max_y - min_y, 3),
        "outer": norm_outer,
        "inner": norm_inner,
        "bends": norm_bends,
    }


def write_dxf(
    dxf_path: Path,
    unfold: Dict[str, Any],
    part_id: str,
    part_name: str,
    thickness: float,
    quantity: int,
) -> None:
    """Write 1:1 DXF (R2010, mm) with CUT_OUTER, CUT_INNER, BEND_UP, BEND_DOWN, TEXT_LABEL."""
    import ezdxf

    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    doc.linetypes.new("DASHED", dxfattribs={"description": "Dashed", "pattern": [9.525, 6.35, -3.175]})

    layers = doc.layers
    if "CUT_OUTER" not in layers:
        layers.add("CUT_OUTER", color=7)
    if "CUT_INNER" not in layers:
        layers.add("CUT_INNER", color=3)
    if "BEND_UP" not in layers:
        layers.add("BEND_UP", color=1, linetype="DASHED")
    if "BEND_DOWN" not in layers:
        layers.add("BEND_DOWN", color=5, linetype="DASHED")
    if "TEXT_LABEL" not in layers:
        layers.add("TEXT_LABEL", color=2)

    msp = doc.modelspace()

    def emit_entities(ents: List[Dict[str, Any]], layer: str) -> None:
        for ent in ents:
            if ent["kind"] == "line":
                msp.add_line(
                    (float(ent["p0"][0]), float(ent["p0"][1])),
                    (float(ent["p1"][0]), float(ent["p1"][1])),
                    dxfattribs={"layer": layer},
                )
            elif ent["kind"] == "circle":
                msp.add_circle(
                    (float(ent["center"][0]), float(ent["center"][1])),
                    float(ent["radius"]),
                    dxfattribs={"layer": layer},
                )
            elif ent["kind"] == "arc":
                msp.add_arc(
                    (float(ent["center"][0]), float(ent["center"][1])),
                    float(ent["radius"]),
                    float(ent["start_deg"]),
                    float(ent["end_deg"]),
                    dxfattribs={"layer": layer},
                )

    emit_entities(unfold["outer"], "CUT_OUTER")
    emit_entities(unfold["inner"], "CUT_INNER")

    w = max(float(unfold["widthMm"]), 1.0)
    h = max(float(unfold["heightMm"]), 1.0)
    text_h = max(1.8, min(5.0, min(w, h) * 0.06))

    for b in unfold["bends"]:
        layer = "BEND_UP" if b["direction"] == "UP" else "BEND_DOWN"
        p0, p1 = b["p0"], b["p1"]
        msp.add_line(
            (float(p0[0]), float(p0[1])),
            (float(p1[0]), float(p1[1])),
            dxfattribs={"layer": layer, "linetype": "DASHED"},
        )
        mid = 0.5 * (p0 + p1)
        label = f"{b['direction']} {b['angleDeg']}deg R{b['radiusMm']}"
        msp.add_text(
            label,
            height=max(1.5, text_h * 0.8),
            dxfattribs={"layer": "TEXT_LABEL", "insert": (float(mid[0]), float(mid[1]))},
        )

    title = f"{part_id} {part_name} T={format_thickness(thickness)}mm x{quantity}"
    msp.add_text(
        title,
        height=text_h,
        dxfattribs={"layer": "TEXT_LABEL", "insert": (0.0, -text_h * 1.8)},
    )

    dxf_path.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(str(dxf_path))


MATERIAL_RULES = [
    (re.compile(r"(?:(?<![a-z0-9])(?:(?:SUS|AISI|SS)\s*)?(?:304L?|316L?|201|321|430)(?![a-z0-9])|不锈钢)", re.I), "不锈钢", 7.93),
    (re.compile(r"(?:(?<![a-z0-9])(?:(?:AL\s*)?(?:6061|5052|6063|7075|2024|1060|3003)(?:[- ]?(?:T\d{1,3}|H\d{1,3}))?|AL)(?![a-z0-9])|铝合金|铝板|铝型材)", re.I), "铝合金", 2.70),
    (re.compile(r"(?:(?<![a-z0-9])(?:T2|T3|TU1|TU2|C1100)(?![a-z0-9])|紫铜|铜排|红铜)", re.I), "紫铜", 8.90),
    (re.compile(r"(?:(?<![a-z0-9])(?:H62|H65|H59|C2680|C3604)(?![a-z0-9])|黄铜)", re.I), "黄铜", 8.50),
    (re.compile(r"(?:Q235[A-D]?|Q345[A-D]?|Q355[A-D]?|SPCC|SECC|SGCC|45#|45号钢|冷轧板|热轧板|镀锌板|碳钢)", re.I), "碳钢", 7.85),
]


def infer_material_and_weight(
    name: str,
    volume_mm3: float,
    area_mm2: float,
    thickness_mm: Optional[float],
    quantity: int,
) -> Dict[str, Any]:
    material_hint = "材质未标注"
    density = 7.85
    weight_source = "按碳钢参考密度（7.85 g/cm³）估重"
    grades = _material_matches(name or "")
    if len(grades) > 1:
        material_hint = "材质标识冲突"
        weight_source = "名称有多种材料，按碳钢参考密度（7.85 g/cm³）估重"
    elif grades:
        material_hint, (density, _) = next(iter(grades.items()))
        weight_source = f"名称识别({material_hint} {density:.2f} g/cm³)"

    eff_vol_mm3 = volume_mm3 if volume_mm3 > 1e-3 else (
        0.5 * area_mm2 * thickness_mm if thickness_mm is not None and area_mm2 > 0 else 0.0
    )
    raw_kg = max(0.0, eff_vol_mm3) * density / 1_000_000
    unit_kg = round(raw_kg, 7)
    total_kg = round(raw_kg * quantity, 7)
    return {
        "materialHint": material_hint,
        "densityGcm3": density,
        "weightSource": weight_source,
        "unitWeightKg": unit_kg,
        "totalWeightKg": total_kg,
    }


def _svg_escape(text: str) -> str:
    return (
        NAME_CONTROL_RE.sub(" ", str(text or ""))
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def write_svg(
    svg_path: Path,
    unfold: Dict[str, Any],
    part_id: str,
    part_name: str,
    thickness: float,
    quantity: int,
) -> None:
    """Write a clean, script-free 2D unfolded preview SVG."""
    w = max(float(unfold["widthMm"]), 1.0)
    h = max(float(unfold["heightMm"]), 1.0)
    pad = max(8.0, min(32.0, max(w, h) * 0.12))
    vx, vy = -pad, -pad
    vw, vh = w + 2.0 * pad, h + 2.0 * pad + max(8.0, pad * 0.6)
    stroke_w = max(0.35, min(1.8, max(w, h) * 0.006))

    def sy(y_val: float) -> float:
        return h - float(y_val)

    def render_entities(ents: List[Dict[str, Any]], stroke: str, dash: str = "") -> List[str]:
        out: List[str] = []
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        for ent in ents:
            if ent["kind"] == "line":
                x1, y1 = float(ent["p0"][0]), sy(ent["p0"][1])
                x2, y2 = float(ent["p1"][0]), sy(ent["p1"][1])
                out.append(
                    f'<line x1="{x1:.3f}" y1="{y1:.3f}" x2="{x2:.3f}" y2="{y2:.3f}" '
                    f'stroke="{stroke}" stroke-width="{stroke_w:.3f}" stroke-linecap="round"{dash_attr}/>'
                )
            elif ent["kind"] == "circle":
                cx, cy = float(ent["center"][0]), sy(ent["center"][1])
                r = float(ent["radius"])
                out.append(
                    f'<circle cx="{cx:.3f}" cy="{cy:.3f}" r="{r:.3f}" fill="none" '
                    f'stroke="{stroke}" stroke-width="{stroke_w:.3f}"{dash_attr}/>'
                )
            elif ent["kind"] == "arc":
                cx, cy_cad = float(ent["center"][0]), float(ent["center"][1])
                r = float(ent["radius"])
                a0 = math.radians(ent["start_deg"])
                a1 = math.radians(ent["end_deg"])
                span = (ent["end_deg"] - ent["start_deg"]) % 360.0
                if span < 0.01 or r <= 1e-4:
                    continue
                sx = cx + r * math.cos(a0)
                sy_pt = sy(cy_cad + r * math.sin(a0))
                ex = cx + r * math.cos(a1)
                ey_pt = sy(cy_cad + r * math.sin(a1))
                large_arc = 1 if span > 180.0 else 0
                out.append(
                    f'<path d="M {sx:.3f} {sy_pt:.3f} A {r:.3f} {r:.3f} 0 {large_arc} 0 {ex:.3f} {ey_pt:.3f}" '
                    f'fill="none" stroke="{stroke}" stroke-width="{stroke_w:.3f}"{dash_attr}/>'
                )
        return out

    lines: List[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vx:.2f} {vy:.2f} {vw:.2f} {vh:.2f}">',
        f'<rect x="{vx:.2f}" y="{vy:.2f}" width="{vw:.2f}" height="{vh:.2f}" fill="#ffffff"/>',
    ]
    lines.extend(render_entities(unfold["outer"], "#111827"))
    lines.extend(render_entities(unfold["inner"], "#16a34a"))

    dash_pat = f"{stroke_w * 3.5:.2f} {stroke_w * 2.5:.2f}"
    for b in unfold["bends"]:
        color = "#dc2626" if b["direction"] == "UP" else "#2563eb"
        x1, y1 = float(b["p0"][0]), sy(b["p0"][1])
        x2, y2 = float(b["p1"][0]), sy(b["p1"][1])
        lines.append(
            f'<line x1="{x1:.3f}" y1="{y1:.3f}" x2="{x2:.3f}" y2="{y2:.3f}" '
            f'stroke="{color}" stroke-width="{stroke_w:.3f}" stroke-dasharray="{dash_pat}"/>'
        )

    font_sz = max(2.2, min(8.0, max(w, h) * 0.045))
    caption = _svg_escape(f"{part_id} {part_name} | T={format_thickness(thickness)}mm x{quantity} | {w:.2f} x {h:.2f} mm")
    lines.append(
        f'<text x="0" y="{h + font_sz * 1.4:.2f}" font-family="sans-serif" font-size="{font_sz:.2f}" fill="#334155">{caption}</text>'
    )
    lines.append("</svg>")

    svg_path.parent.mkdir(parents=True, exist_ok=True)
    svg_path.write_text("\n".join(lines), encoding="utf-8")


def export_step(shape: TopoDS_Shape, step_path: Path, tolerance: Optional[float] = None) -> None:
    step_path.parent.mkdir(parents=True, exist_ok=True)
    writer = STEPControl_Writer()
    if tolerance is not None:
        writer.SetTolerance(tolerance)
    if writer.Transfer(shape, STEPControl_AsIs) != IFSelect_RetDone:
        raise BlankingError("独立零件无法转换为 STEP")
    status = writer.Write(str(step_path))
    if status != IFSelect_RetDone:
        raise BlankingError("导出独立零件 STEP 失败")


def _step_has_valid_solid(step_path: Path) -> bool:
    reader = STEPControl_Reader()
    if reader.ReadFile(str(step_path)) != IFSelect_RetDone or reader.TransferRoots() < 1:
        return False
    shape = reader.OneShape()
    solids = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape, TopAbs_SOLID, solids)
    return solids.Extent() == 1 and _valid_solid(shape, solids.FindKey(1))


def _init_step_readback_worker() -> None:
    silence_ocp_messenger()
    init_step_units()
    OSD_ThreadPool.DefaultPool_s().SetNbDefaultThreadsToLaunch(1)


def _export_part_steps(items: Sequence[Dict[str, Any]], output_dir: Path):
    needs_readback = [
        item["isSolid"] and any(stype not in (GeomAbs_Plane, GeomAbs_Cylinder, GeomAbs_Cone)
                                for _, _, stype, _, _ in item["sig"].faces)
        for item in items
    ]
    # For big assemblies, overlap exchange readback with writing and unfolding
    # other parts. Separate processes keep OCCT's STEP sessions independent.
    parallel = sum(needs_readback) >= 16 and (os.cpu_count() or 1) >= 8
    pool = (ProcessPoolExecutor(max_workers=2, mp_context=get_context("spawn"),
                                initializer=_init_step_readback_worker) if parallel else nullcontext())
    pending = deque()
    window = 6 if parallel else 1

    def finish(prepared):
        item, part_id, safe, relative, verification = prepared
        if isinstance(verification, Future):
            try:
                verification = verification.result()
            except BrokenProcessPool:
                verification = _step_has_valid_solid(output_dir / relative)
        return item, part_id, safe, relative, not verification

    with pool as executor:
        for idx, (item, check) in enumerate(zip(items, needs_readback), 1):
            part_id = f"P{idx:03d}"
            safe = sanitize_filename(item["name"], fallback=part_id)
            relative = f"parts/{part_id}_{safe}.step"
            path = output_dir / relative
            # Exchange complex trimmed surfaces with a 1 μm declared tolerance.
            export_step(item["shape"], path, 0.001 if check else None)
            verification = True
            if check:
                try:
                    verification = executor.submit(_step_has_valid_solid, path) if executor else _step_has_valid_solid(path)
                except BrokenProcessPool:
                    verification = _step_has_valid_solid(path)
            pending.append((item, part_id, safe, relative, verification))
            if len(pending) >= window:
                yield finish(pending.popleft())
        while pending:
            yield finish(pending.popleft())


_DIMENSION_TOKEN = re.compile(
    r"(?:[φøΦR]\s*|\d\s*[x×*]\s*)\d+(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:mm|毫米|[x×*]\s*\d)", re.I)


def _material_matches(name):
    # Preserve explicit alloy grades, exclude drawing dimensions and occurrence IDs.
    text = _DIMENSION_TOKEN.sub(" ", name)
    text = re.sub(r"(?i)(?:^|(?<=\s))(?:part|body|solid|零件)[ _-]*\d+\b", " ", text)
    result = {}
    for pattern, label, dens in MATERIAL_RULES:
        tokens = {re.sub(r"^(?:SUS|AISI|SS)\s*", "", m[0].strip().upper())
                  for m in pattern.finditer(text)}
        if tokens:
            grades = [v for v in tokens if any(c.isdigit() for c in v)]
            result[label] = (dens, tuple(sorted(grades or tokens)))
    return result


def _part_material_key(name: str):
    return tuple((label, codes) for label, (_, codes) in _material_matches(name).items())


def group_instances(instances: Sequence[AssemblyBody], progress=None) -> List[Dict[str, Any]]:
    by_shape = TopTools_IndexedMapOfShape()
    groups_by_shape = {}
    groups_by_solid = {}
    candidates_by_topology = {}
    groups = []
    total_instances = sum(body.quantity for body in instances)
    completed = 0
    for index, body in enumerate(instances):
        if progress and index % 10 == 0:
            progress("split", completed, total_instances)
        completed += body.quantity
        raw_name, local_shape, is_solid = body.name, body.shape, body.is_solid
        drawing_number = DRAWING_PART_NUMBER_RE.match(raw_name)
        fastener = _is_fastener_name(raw_name)
        # Geometry alone cannot distinguish thread pitch, grade or purchase standard.
        designation = " ".join(raw_name.upper().split()) if fastener else ""
        # Explicit drawing numbers and materials identify independently managed BOM items.
        bom_key = (_part_material_key(raw_name), fastener, designation,
                   _named_mechanical_subtype(raw_name), drawing_number[1].upper() if drawing_number else "")
        shape_key = (by_shape.Add(local_shape), local_shape.Orientation(), is_solid, bom_key)
        solid_key = (body.solid_key, bom_key) if body.solid_key is not None else None
        matched = groups_by_shape.get(shape_key) or groups_by_solid.get(solid_key)
        if matched is not None:
            matched["quantity"] += body.quantity
            matched["auxiliaryShells"] += body.quantity * body.auxiliary_shells
            groups_by_shape[shape_key] = matched
            if GENERIC_NAME_RE.match(matched["name"]) and not GENERIC_NAME_RE.match(raw_name):
                matched["name"] = raw_name
            continue

        dims, reset_shape = compute_obb_and_reset_pose(local_shape)
        sig = compute_signature(reset_shape, is_solid, dims)
        group_key = (sig.face_count, sig.plane_count, sig.cyl_count, sig.cone_count, bom_key)
        candidates = None
        matched = None
        if is_solid and 0 < sig.volume < math.inf:
            candidates = candidates_by_topology.setdefault(group_key, [])
            # The upper bound also covers a candidate whose larger volume sets the relative tolerance.
            margin = max(VOLUME_ABS_TOL, VOLUME_REL_TOL * sig.volume / (1 - VOLUME_REL_TOL))
            first = bisect_left(candidates, (math.nextafter(sig.volume - margin, -math.inf), -1))
            last = bisect_right(candidates, (math.nextafter(sig.volume + margin, math.inf), len(groups)))
            for _, group_idx in sorted(candidates[first:last], key=itemgetter(1)):
                candidate = groups[group_idx]
                if signatures_match(candidate["sig"], sig) and same_solid_geometry(
                    candidate["shape"], reset_shape, candidate["sig"], sig
                ):
                    matched = candidate
                    break
        if matched is None:
            matched = {"name": raw_name, "shape": reset_shape, "sig": sig, "isSolid": is_solid,
                       "quantity": 0, "auxiliaryShells": 0}
            if candidates is not None:
                insort_right(candidates, (sig.volume, len(groups)))
            groups.append(matched)
        else:
            # Prefer a clean descriptive name
            if GENERIC_NAME_RE.match(matched["name"]) and not GENERIC_NAME_RE.match(raw_name):
                matched["name"] = raw_name
        matched["quantity"] += body.quantity
        matched["auxiliaryShells"] += body.quantity * body.auxiliary_shells
        groups_by_shape[shape_key] = matched
        if solid_key is not None:
            groups_by_solid[solid_key] = matched
    return groups


def _bom_text(value):
    if not value:
        return "-"
    value = str(value)
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def _sharp_junctions(shape, flange_pairs):
    """Find straight shared edges on both thickness sides of adjoining planar panels."""
    if len(flange_pairs) < 2:
        return []
    faces = TopTools_IndexedMapOfShape()
    edges = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapes_s(shape, TopAbs_FACE, faces)
    TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, edges)
    paired = {a["idx"] for pair in flange_pairs for a in pair}
    joins = {}
    for i in range(1, edges.Extent() + 1):
        attached = sorted({faces.FindIndex(f) for f in edges.FindFromIndex(i)})
        if len(attached) != 2 or not all(i in paired for i in attached):
            continue
        edge = TopoDS.Edge_s(edges.FindKey(i))
        if BRepAdaptor_Curve(edge).GetType() != GeomAbs_Line:
            continue
        p0, p1 = _edge_endpoints_3d(edge)
        length = float(np.linalg.norm(p1 - p0))
        if length > TOL_LEN:
            joins.setdefault(tuple(attached), []).append(length)
    found = []
    for i, (a, b) in enumerate(flange_pairs):
        for j, (c, d) in enumerate(flange_pairs[i + 1:], i + 1):
            for near, far in ((c, d), (d, c)):
                x = joins.get(tuple(sorted((a["idx"], near["idx"]))))
                y = joins.get(tuple(sorted((b["idx"], far["idx"]))))
                cosine = float(a["normal"] @ near["normal"])
                if x and y and abs(cosine) < TOL_NORM:
                    found.append({"panels": [i + 1, j + 1], "turnDeg": round(math.degrees(math.acos(cosine)), 2),
                                  "sideLengthsMm": [round(sum(x), 3), round(sum(y), 3)]})
    return found


def _cyclic_panel_joins(joins):
    parent = {}

    def root(n):
        while n in parent:
            n = parent[n]
        return n

    for join in joins:
        a, b = (root(n) for n in join["panels"])
        if a == b:
            return True
        parent[a] = b
    return False


def _tube_sections(sig):
    """Measure coaxial, opposed cylindrical wall pairs within one connected body."""
    groups = []
    for cylinder in _extract_cylinders(sig):
        group = next((g for g in groups if _coaxial(g[0], cylinder)), None)
        if group is None:
            groups.append([cylinder])
        else:
            group.append(cylinder)
    sections = []
    for group in groups:
        inner = {round(c["radius"], 3) for c in group if c["is_inner"]}
        outer = {round(c["radius"], 3) for c in group if not c["is_inner"]}
        if len(inner) != 1 or len(outer) != 1 or max(inner) >= min(outer):
            continue
        outer_radius, inner_radius = next(iter(outer)), next(iter(inner))
        axis = group[0]["axis_dir"]
        p = group[0]["axis_pt"]
        lo = min(c["ax_lo"] for c in group)
        hi = max(c["ax_hi"] for c in group)
        origin = p - float(p @ axis) * axis
        sections.append({"outerDiameterMm": round(2 * outer_radius, 3),
                         "wallThicknessMm": round(outer_radius - inner_radius, 3),
                         "axisEndpointsMm": [(origin + value * axis).round(3).tolist() for value in (lo, hi)],
                         "cylindricalSpanMm": round(hi - lo, 3)})
    return sections


def _reference_tube_features(signature):
    sections = _tube_sections(signature)
    specs = {(line["outerDiameterMm"], line["wallThicknessMm"]) for line in sections}
    if len(specs) != 1:
        return None
    diameter, wall = specs.pop()
    radii = {round(float(surf.Torus().MajorRadius()), 3)
             for _, surf, stype, _, _ in signature.faces if stype == GeomAbs_Torus
             and abs(float(surf.Torus().MinorRadius()) - diameter / 2) < TOL_LEN}
    return {"tubeSections": sections, "bendCenterlineRadiiMm": sorted(radii),
            "outerDiameterMm": diameter, "wallThicknessMm": wall}


def _has_compound_curvature(sig, thickness):
    for face, surf, stype, area, _ in sig.faces:
        if stype != GeomAbs_SurfaceOfRevolution or area < thickness ** 2:
            continue
        for a, b in product((0.25, 0.5, 0.75), repeat=2):
            u = surf.FirstUParameter() + a * (surf.LastUParameter() - surf.FirstUParameter())
            v = surf.FirstVParameter() + b * (surf.LastVParameter() - surf.FirstVParameter())
            try:
                if BRepClass_FaceClassifier(face, gp_Pnt2d(u, v), 1e-5).State() not in (TopAbs_IN, TopAbs_ON):
                    continue
                p, du, dv, uu, vv, uv = gp_Pnt(), gp_Vec(), gp_Vec(), gp_Vec(), gp_Vec(), gp_Vec()
                surf.D2(u, v, p, du, dv, uu, vv, uv)
            except RuntimeError:
                continue
            cross = np.cross(_vec(du), _vec(dv))
            den = float(cross @ cross)
            if den > 1e-16:
                normal = cross / math.sqrt(den)
                gaussian = ((normal @ _vec(uu)) * (normal @ _vec(vv)) - (normal @ _vec(uv)) ** 2) / den
                if abs(gaussian) * thickness ** 2 > 0.001:
                    return True
    return False


def _review_geometry(shape, sig, classification, kind):
    if kind == "single_body_assembly":
        tubes = _tube_sections(sig)
        if len(tubes) > 1:
            specs = sorted({(line["outerDiameterMm"], line["wallThicknessMm"]) for line in tubes})
            label = "、".join(f"Φ{od:g}×{wall:g} mm" for od, wall in specs)
            return ("tube_frame", "source", f"已测出圆管 {label} 及 {len(tubes)} 段可辨圆柱轴线。"
                    "拆件数量和实际下料端点需原接合面或分件模型。", {"tubeSections": tubes})
        return None
    if kind not in ("non_prismatic_plate", "unmatched_bend", "bent_topology", "disconnected_flanges", "complex_surface"):
        return None
    if kind == "complex_surface" and _has_compound_curvature(sig, classification["thicknessMm"]):
        return ("compound_forming", "source", "已确认复合曲率成形区，生产下料需原始坯料图或成形补偿。",
                {"compoundCurvature": True})
    joins = _sharp_junctions(shape, classification.get("flange_pairs", []))
    if not joins:
        return None
    closed_loop = _cyclic_panel_joins(joins)
    angles = "、".join(f"{value:g}°" for value in sorted({j["turnDeg"] for j in joins}))
    note = f"已识别 {len(joins)} 处双面尖角板面连接（转角 {angles}）。缺尖角处实际内 R 或折弯扣除。"
    if closed_loop:
        note += "板面连接成环，另需开缝或分件位置。"
    if kind == "complex_surface":
        note += "曲面过渡需原始展样或成形补偿。"
    return ("sharp_sheet", "source", note, {"sharpJunctions": joins, "closedJunctionLoop": closed_loop})


def _source_digest(input_path: Path):
    digest = hashlib.sha256()
    with input_path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_process_reference(input_path: Path, reference_file: Optional[Path]):
    if reference_file is None:
        return {}
    data = json.loads(reference_file.read_bytes())
    if data.get("version") != 1 or not isinstance(data.get("parts"), dict):
        raise BlankingError("登记的原工艺资料格式无效")
    if data.get("sourceSha256") != _source_digest(input_path):
        raise BlankingError("原工艺资料与源模型版本不一致")
    return data


def process_assembly(input_path: Path, output_dir: Path, options: Dict[str, Any], progress=None, on_recognized=None,
                     *, reference_file: Optional[Path] = None, split_reference_file: Optional[Path] = None) -> Dict[str, Any]:
    silence_ocp_messenger()
    init_step_units()
    OSD_ThreadPool.DefaultPool_s().SetNbDefaultThreadsToLaunch(min(4, os.cpu_count() or 1))

    k_factor = float(options.get("kFactor", 0.40))
    if not (0 <= k_factor <= 1):
        raise BlankingError("K 因子须在 0 到 1 之间")
    unfold_sheet_metal_flag = bool(options.get("unfoldSheetMetal", True))
    include_fasteners = bool(options.get("includeFasteners", True))
    reference = _load_process_reference(input_path, reference_file)
    records = reference.get("parts", {})
    split_source = reference.get("splitModel")
    if split_source:
        if split_reference_file is None or split_source.get("sha256") != _source_digest(split_reference_file):
            raise BlankingError("原拆分档案缺失或校验失败")

    if progress:
        progress("import")
    instances = load_assembly_instances(split_reference_file if split_source else input_path, progress)
    total_instances = sum(body.quantity for body in instances)
    if split_source and (split_source.get("memberCount") != total_instances or not all(b.is_solid for b in instances)):
        raise BlankingError("原拆分档案的实体数量或闭合状态与验收记录不符")
    groups = group_instances(instances, progress)

    # Classify every unique part
    classified_all: List[Dict[str, Any]] = []
    for index, g in enumerate(groups):
        if progress and index % 5 == 0:
            progress("classify", index, len(groups))
        cls_info = classify_part(g["name"], g["sig"], g["shape"])
        record = records.get(g["name"])
        if record and record.get("quantity") != g["quantity"]:
            record = None
        if record and record.get("role") in ("purchase", "fastener"):
            role = record["role"]
            cls_info.update(category="fastener" if role == "fastener" else "other",
                            subtype="identified_fastener" if role == "fastener" else "purchased_hardware",
                            thicknessMm=None, bendCount=0, holeCount=0)
        tube = _reference_tube_features(g["sig"]) if split_source and split_source.get("type") == "round_tube" else None
        if tube:
            sections = tube["tubeSections"]
            cls_info.update(category="profile", subtype="round_tube_member", thicknessMm=tube["wallThicknessMm"],
                            bendCount=0, holeCount=0,
                            sectionLengthMm=sections[0]["cylindricalSpanMm"] if len(sections) == 1 else None)
        classified_all.append({**g, "cls": cls_info, "reference": record, "tube": tube})

    _match_angle_members(classified_all)
    # Sort deterministically: sheet_metal (by thickness asc), profile, other, fastener
    cat_order = {"sheet_metal": 0, "profile": 1, "other": 2, "fastener": 3}
    classified_all.sort(
        key=lambda item: (
            cat_order.get(item["cls"]["category"], 9),
            item["cls"]["thicknessMm"] if item["cls"]["thicknessMm"] is not None else 9999.0,
            -item["quantity"],
            item["name"],
        )
    )

    # Summary counters across all detected parts
    summary = {
        "totalInstances": total_instances,
        "uniqueParts": len(classified_all),
        "exportedParts": 0,
        "sheetMetalCount": 0,
        "sheetMetalInstances": 0,
        "profileCount": 0,
        "profileInstances": 0,
        "fastenerCount": 0,
        "fastenerInstances": 0,
        "otherCount": 0,
        "otherInstances": 0,
        "unfoldedCount": 0,
        "manualReviewCount": 0,
        "referenceCount": 0,
        "thicknessCount": 0,
    }
    if split_source:
        summary["splitReference"] = split_source["name"]
    auxiliary = sum(item["auxiliaryShells"] for item in classified_all)
    if auxiliary:
        summary["auxiliaryThreadSurfaces"] = auxiliary
    for item in classified_all:
        cat = item["cls"]["category"]
        qty = item["quantity"]
        if cat == "sheet_metal":
            summary["sheetMetalCount"] += 1
            summary["sheetMetalInstances"] += qty
        elif cat == "profile":
            summary["profileCount"] += 1
            summary["profileInstances"] += qty
        elif cat == "fastener":
            summary["fastenerCount"] += 1
            summary["fastenerInstances"] += qty
        else:
            summary["otherCount"] += 1
            summary["otherInstances"] += qty

    exported_items = [
        item for item in classified_all if include_fasteners or item["cls"]["category"] != "fastener"
    ]
    summary["exportedParts"] = len(exported_items)
    if on_recognized:
        on_recognized(summary)

    output_dir.mkdir(parents=True, exist_ok=True)
    parts_dir = output_dir / "parts"
    dxf_dir = output_dir / "dxf"
    svg_dir = output_dir / "svg"
    parts_dir.mkdir(parents=True, exist_ok=True)
    dxf_dir.mkdir(parents=True, exist_ok=True)
    svg_dir.mkdir(parents=True, exist_ok=True)

    parts_out: List[Dict[str, Any]] = []
    thickness_map: Dict[float, Dict[str, Any]] = {}

    if progress:
        progress("export", 0, len(exported_items))
    for idx, (item, part_id, safe, step_rel, exchange_failed) in enumerate(
            _export_part_steps(exported_items, output_dir), 1):
        cls_info = item["cls"]
        source_record = item["reference"]
        cat = cls_info["category"]
        qty = item["quantity"]
        is_solid_part = bool(item.get("isSolid", True))
        sig: PartSignature = item["sig"]
        L, W, H = sig.dims

        is_solid_part = is_solid_part and not exchange_failed
        needs_repair = not is_solid_part

        dxf_rel: Optional[str] = None
        svg_rel: Optional[str] = None
        unfold_status = "not_applicable"
        unfold_kind = ""
        unfold_w: Optional[float] = None
        unfold_h: Optional[float] = None
        unfold_note = ""

        if needs_repair:
            unfold_status = "manual_review"
            unfold_kind = "step_readback_error" if exchange_failed else "needs_repair"
            unfold_note = ("拆件 STEP 回读未形成有效实体，修复后再生成下料图" if exchange_failed else
                           "几何未形成有效实体，修复后再生成下料图")
            summary["manualReviewCount"] += 1
        elif total_instances == 1 and (re.search(r"管架|机架|焊接架|总成|装配体", item["name"])
                                       or cat == "other" and "装配" in item["name"]):
            unfold_status = "manual_review"
            unfold_kind = "single_body_assembly"
            unfold_note = "源文件只识别到一个独立实体，请核对源装配或提供保留零件边界的模型"
            summary["manualReviewCount"] += 1
        elif cat == "sheet_metal":
            t_mm = float(cls_info["thicknessMm"])
            if not unfold_sheet_metal_flag:
                unfold_status = "skipped"
                unfold_note = "已关闭自动钣金展开"
            else:
                try:
                    unfold_res = (_reference_pattern(source_record, t_mm) if source_record and "pattern" in source_record
                                  else unfold_sheet_metal(item["shape"], cls_info, k_factor, sig))
                    if unfold_res["status"] == "ok" and unfold_res["kind"] == "flat_plate" and (
                        _cut_loop_count(unfold_res["outer"]) != 1 or _cut_loop_count(unfold_res["inner"]) < 0
                    ):
                        unfold_res = {"status": "manual_review", "kind": "invalid_cut_contour",
                                      "note": "展开切割层存在开口、分叉或多重外轮廓"}
                except ImportError:
                    unfold_res = {"status": "manual_review", "kind": "contour_check_unavailable",
                                  "note": "当前环境无法校验折弯件展开轮廓"}
                except BlankingError as exc:
                    unfold_res = {"status": "manual_review", "kind": "unresolved_curve", "note": str(exc)}
                except RuntimeError:
                    unfold_res = {"status": "manual_review", "kind": "unfold_geometry_error",
                                  "note": "几何内核未能生成此零件的可靠展开，已保留 STEP"}
                unfold_status = unfold_res["status"]
                unfold_kind = unfold_res.get("kind", "")
                unfold_note = unfold_res.get("note", "")
                if unfold_status == "ok":
                    unfold_w = unfold_res["widthMm"]
                    unfold_h = unfold_res["heightMm"]
                    if unfold_kind == "flat_plate":
                        L, W, H = unfold_w, unfold_h, t_mm
                    cls_info["bendCount"] = unfold_res.get("bendCount", cls_info["bendCount"])
                    cls_info["holeCount"] = unfold_res.get("cutoutCount", cls_info["holeCount"])
                    t_str = format_thickness(t_mm)
                    dxf_rel = f"dxf/{part_id}_{safe}_t{t_str}mm_x{qty}.dxf"
                    svg_rel = f"svg/{part_id}_{safe}.svg"
                    write_dxf(output_dir / dxf_rel, unfold_res, part_id, item["name"], t_mm, qty)
                    write_svg(output_dir / svg_rel, unfold_res, part_id, item["name"], t_mm, qty)
                    summary["unfoldedCount"] += 1
                else:
                    summary["manualReviewCount"] += 1

            t_key = t_mm
            grp = thickness_map.setdefault(
                t_key,
                {
                    "thicknessMm": t_key,
                    "label": f"{format_thickness(t_key)}mm",
                    "partCount": 0,
                    "totalQuantity": 0,
                    "unfoldedCount": 0,
                    "manualReviewCount": 0,
                    "partIds": [],
                },
            )
            grp["partCount"] += 1
            grp["totalQuantity"] += qty
            if unfold_status == "ok":
                grp["unfoldedCount"] += 1
            elif unfold_status == "manual_review":
                grp["manualReviewCount"] += 1
            grp["partIds"].append(part_id)

        mat_info = infer_material_and_weight(
            item["name"], sig.volume, sig.area, cls_info["thicknessMm"], qty
        )

        subtype = cls_info.get("subtype")
        review = REVIEW_SOURCES.get(unfold_kind, "program") if unfold_status == "manual_review" else None
        if unfold_kind == "complex_surface" and any(
                stype == GeomAbs_SurfaceOfRevolution for _, _, stype, _, _ in sig.faces):
            review = "process"
        if cat == "sheet_metal":
            if unfold_kind == "flat_plate":
                subtype = "filter_stock" if source_record and source_record.get("role") == "filter_stock" else "cut_plate"
            elif unfold_kind == "source_pattern":
                subtype = "referenced_sheet"
            elif unfold_kind == "bent_sheet":
                subtype = ("curved_plate" if any(b["r_in"] >= 8 * cls_info["thicknessMm"]
                                                for b in cls_info["bends"]) else "bent_plate")
            elif unfold_kind == "complex_surface":
                subtype = "formed_plate"
            elif unfold_kind in ("non_prismatic_plate", "cut_sides_differ"):
                subtype = "nonprismatic_plate"
        subtype_label, process_hint = PART_DETAILS.get(subtype, ("", ""))
        if item["auxiliaryShells"]:
            process_hint += f"。已识别 {item['auxiliaryShells']} 个螺纹表示曲面，数量按实体计算"
        geometry_evidence = item["tube"] or cls_info.get("geometryEvidence")
        if subtype == "bent_rod":
            process_hint = (f"Φ{geometry_evidence['rodDiameterMm']:g} mm，中心线长 "
                            f"{geometry_evidence['centerlineLengthMm']:g} mm。{process_hint}")
        if geometry_evidence and geometry_evidence.get("endCuts"):
            L, W, H = geometry_evidence["stockSizeMm"]
            process_hint = "按轴向最大长度备料，斜切、端部切口及孔位按 STEP 加工"
        if unfold_status == "manual_review":
            measured = _review_geometry(item["shape"], sig, cls_info, unfold_kind)
            if measured:
                subtype, review, unfold_note, geometry_evidence = measured
                subtype_label, process_hint = PART_DETAILS[subtype]
        blanking_reference = None
        contour_issue = unfold_kind in ("invalid_cut_contour", "cut_contour_intersection", "self_intersection")
        if cat == "sheet_metal" and (contour_issue or unfold_kind in (
            "sharp_sheet", "compound_forming", "non_prismatic_plate", "unmatched_bend",
            "bent_topology", "disconnected_flanges", "complex_surface", "cyclic_bends", "cut_sides_differ",
        )):
            try:
                from unfold_reference import reference_layout, write_reference
                blanking_reference = reference_layout(
                    sys.modules[__name__], item["shape"], sig, cls_info, k_factor,
                    bool((geometry_evidence or {}).get("compoundCurvature")),
                )
            except (ImportError, RuntimeError):
                blanking_reference = None
            if blanking_reference:
                # The failed development is never reused as a cutting contour.
                # The reference solver projects the original paired skins anew.
                if contour_issue:
                    blanking_reference["assumptions"].insert(
                        0, f"正式展开未通过校验（{unfold_note}）。本图从原实体另行投影，仅用于核对。")
                # Features moved to post-form machining are accounted for separately.
                drawings = blanking_reference["drawings"]
                audit = blanking_reference["openingAudit"]
                loops = sum(r["kind"] == "source" for r in audit)
                for kind, message in (
                    ("across_bend", "处跨折弯开口，原实体多个面共同围成，见 REF_CROSS_BEND。"),
                    ("trial_join", "处试算接边空隙，仅标示退距或拼接影响，见 REF_JOIN_GAP，不作独立切孔。"),
                    ("unresolved", "处内边界缺少完整源面依据，见 REF_UNRESOLVED，勿直接切割。"),
                ):
                    count = sum(r["kind"] == kind for r in audit)
                    if count:
                        blanking_reference["assumptions"].append(f"{count}{message}")
                post_form = sum(len(drawing[2]) for drawing in drawings)
                if loops + post_form != cls_info["holeCount"]:
                    blanking_reference["assumptions"].insert(
                        1, f"实体识别孔槽 {cls_info['holeCount']} 处，参考图独立孔槽 {loops} 处，折后加工 {post_form} 处。"
                           "两者计数有差异，孔槽与角部释放须对照原件核对。")
                ref_stem = f"reference/{part_id}_{safe}_REFERENCE"
                blanking_reference.update(dxfFile=ref_stem + ".dxf", svgFile=ref_stem + ".svg")
                write_reference(sys.modules[__name__], output_dir / blanking_reference["dxfFile"],
                                output_dir / blanking_reference["svgFile"], blanking_reference,
                                part_id, item["name"], cls_info["thicknessMm"], qty)
                summary["referenceCount"] += 1
                if contour_issue:
                    unfold_note += "。已从原实体单独生成参考图，详见图内假设。"
                else:
                    review = "source" if blanking_reference["kind"] != "forming" else "process"
                    if blanking_reference["kind"] == "whole":
                        unfold_note = "已生成整件参考图。生产扣除、压边或端部处理按图中假设核对。"
                    elif blanking_reference["kind"] == "sections":
                        unfold_note = "已提供分段参考图。开缝、拼接及加工余量见图中假设。"
        source_evidence = None
        if source_record:
            process_hint = source_record.get("process", process_hint)
            source_evidence = {
                "partNumber": source_record.get("partNumber"),
                "name": source_record.get("name"),
                "source": reference.get("name"),
                "drawing": source_record.get("drawing"),
                "postFormHoles": source_record.get("postFormHoles", []),
                "purchaseQuantity": source_record.get("purchaseQuantity"),
            }
            if source_record.get("role") == "filter_stock":
                mat_info.update(materialHint="滤材（原清单）", densityGcm3=None, weightSource="原清单未列密度",
                                unitWeightKg=None, totalWeightKg=None)
        elif split_source:
            source_evidence = {"source": reference.get("name"), "drawing": split_source["name"]}
            if geometry_evidence and geometry_evidence.get("tubeSections"):
                od = geometry_evidence["outerDiameterMm"]
                t = geometry_evidence["wallThicknessMm"]
                process_hint = f"Φ{od:g}×{t:g} mm，按原拆分档案的成品端口加工"

        parts_out.append({
            "partId": part_id,
            "name": item["name"],
            "safeName": safe,
            "category": cat,
            "categoryLabel": CATEGORY_LABELS.get(cat, cat),
            "subtype": subtype,
            "subtypeLabel": subtype_label,
            "processHint": process_hint,
            "sourceEvidence": source_evidence,
            "geometryEvidence": geometry_evidence,
            "reviewCategory": review,
            "reviewLabel": REVIEW_LABELS.get(review, ""),
            "sectionLengthMm": cls_info.get("sectionLengthMm"),
            "sectionVoidCount": cls_info.get("sectionVoidCount"),
            "quantity": qty,
            "isSolid": is_solid_part,
            "needsRepair": needs_repair,
            "materialHint": mat_info["materialHint"],
            "densityGcm3": mat_info["densityGcm3"],
            "weightSource": mat_info["weightSource"],
            "unitWeightKg": mat_info["unitWeightKg"],
            "totalWeightKg": mat_info["totalWeightKg"],
            "thicknessMm": cls_info["thicknessMm"],
            "bendCount": cls_info["bendCount"],
            "holeCount": cls_info["holeCount"],
            "obb": {
                "lengthMm": round(L, 2),
                "widthMm": round(W, 2),
                "heightMm": round(H, 2),
            },
            "volumeMm3": round(sig.volume, 2),
            "areaMm2": round(sig.area, 2),
            "unfoldStatus": unfold_status,
            "unfoldKind": unfold_kind,
            "unfoldWidthMm": unfold_w,
            "unfoldHeightMm": unfold_h,
            "unfoldNote": unfold_note,
            "unfoldKFactor": k_factor if unfold_kind == "bent_sheet" else None,
            "stepFile": step_rel,
            "dxfFile": dxf_rel,
            "svgFile": svg_rel,
            **({"blankingReference": blanking_reference} if blanking_reference else {}),
            **({"auxiliaryThreadSurfaces": item["auxiliaryShells"]} if item["auxiliaryShells"] else {}),
        })
        if progress and idx % 5 == 0:
            progress("export", idx, len(exported_items))

    thickness_groups = [thickness_map[k] for k in sorted(thickness_map.keys())]
    summary["thicknessCount"] = len(thickness_groups)

    result = {
        "version": 1,
        "options": {
            "kFactor": k_factor,
            "unfoldSheetMetal": unfold_sheet_metal_flag,
            "includeFasteners": include_fasteners,
        },
        "summary": summary,
        "thicknessGroups": thickness_groups,
        "parts": parts_out,
    }

    # Write bom.csv with UTF-8 BOM
    bom_path = output_dir / "bom.csv"
    with bom_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "零件编号",
            "零件名称",
            "工程分类",
            "数量",
            "材质识别",
            "单件参考重(kg)",
            "小计参考重(kg)",
            "实体状态",
            "板厚(mm)",
            "折弯数",
            "孔数",
            "外形尺寸(L×W×H mm)",
            "展开尺寸(W×H mm)",
            "展开状态",
            "STEP文件",
            "DXF文件",
            "型材轴向长度(mm)",
            "结构细类",
            "工艺提示",
            "展开K因子",
            "复核原因类别",
            "展开说明",
            "原图零件号",
            "原图名称",
            "工艺依据",
            "参考图类型",
            "参考 DXF",
            "参考下料假设",
        ])
        status_zh = {
            "ok": "已展开",
            "manual_review": "需人工复核",
            "skipped": "未展开",
            "not_applicable": "非钣金",
        }
        for p in parts_out:
            obb = p["obb"]
            obb_str = f"{obb['lengthMm']}×{obb['widthMm']}×{obb['heightMm']}"
            unfold_str = (
                f"{p['unfoldWidthMm']}×{p['unfoldHeightMm']}"
                if p["unfoldWidthMm"] is not None and p["unfoldHeightMm"] is not None
                else "-"
            )
            evidence = p["sourceEvidence"] or {}
            blanking_reference = p.get("blankingReference", {})
            writer.writerow([
                p["partId"],
                _bom_text(p["name"]),
                p["categoryLabel"],
                p["quantity"],
                p["materialHint"],
                f"{p['unitWeightKg']:.7f}" if p["unitWeightKg"] is not None else "-",
                f"{p['totalWeightKg']:.7f}" if p["totalWeightKg"] is not None else "-",
                "闭合实体" if p["isSolid"] else "开放破面(建议修复)",
                format_thickness(p["thicknessMm"]) if p["thicknessMm"] is not None else "-",
                p["bendCount"],
                p["holeCount"],
                obb_str,
                unfold_str,
                status_zh.get(p["unfoldStatus"], p["unfoldStatus"]),
                p["stepFile"],
                p["dxfFile"] or "-",
                p["sectionLengthMm"] if p["sectionLengthMm"] is not None else "-",
                p["subtypeLabel"] or "-",
                _bom_text(p["processHint"]),
                p["unfoldKFactor"] if p["unfoldKFactor"] is not None else "-",
                p["reviewLabel"] or "-",
                p["unfoldNote"] or "-",
                _bom_text(evidence.get("partNumber")),
                _bom_text(evidence.get("name")),
                _bom_text(evidence.get("drawing") or evidence.get("source")),
                blanking_reference.get("label", "-"),
                blanking_reference.get("dxfFile", "-"),
                _bom_text(" ".join(blanking_reference.get("assumptions", []))),
            ])

    # Write result.json
    (output_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    # Write blanking_pack.zip
    zip_path = output_dir / "blanking_pack.zip"
    if progress:
        progress("package", len(exported_items), len(exported_items))
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        zf.write(bom_path, arcname="BOM下料清单.csv")
        for p in parts_out:
            step_abs = output_dir / p["stepFile"]
            if step_abs.is_file():
                zf.write(step_abs, arcname=f"独立零件STEP/{step_abs.name}")
            if p["dxfFile"]:
                dxf_abs = output_dir / p["dxfFile"]
                if dxf_abs.is_file():
                    t_label = format_thickness(p["thicknessMm"])
                    zf.write(dxf_abs, arcname=f"钣金下料DXF/板厚_{t_label}mm/{dxf_abs.name}")
            if p.get("svgFile"):
                svg_abs = output_dir / p["svgFile"]
                if svg_abs.is_file():
                    zf.write(svg_abs, arcname=f"展开预览SVG/{svg_abs.name}")

    if summary["referenceCount"]:
        with zipfile.ZipFile(output_dir / "reference_blanking.zip", "w", compression=zipfile.ZIP_DEFLATED,
                             compresslevel=1) as zf:
            manifest = []
            for part in parts_out:
                blanking_reference = part.get("blankingReference")
                if blanking_reference:
                    manifest.append({"partId": part["partId"], "name": part["name"], "quantity": part["quantity"],
                                     **blanking_reference})
                    for key in ("dxfFile", "svgFile"):
                        rel = blanking_reference[key]
                        zf.write(output_dir / rel, arcname=rel)
            zf.writestr("参考下料说明.json", json.dumps(manifest, ensure_ascii=False, indent=2))

    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Assembly splitter & sheet-metal blanking generator")
    parser.add_argument("--input", required=True, help="Input STEP/IGES/BREP file")
    parser.add_argument("--output-dir", required=True, help="Output directory")
    parser.add_argument("--options", default="{}", help="JSON options string")
    parser.add_argument("--process-reference", type=Path, help="Server registered process drawing and BOM")
    parser.add_argument("--split-reference", type=Path, help="Verified decomposition for the registered source")
    parser.add_argument("--result-file-only", action="store_true", help="Return a receipt for result.json")
    args = parser.parse_args(argv)

    try:
        options = json.loads(args.options) if args.options else {}
        if not isinstance(options, dict):
            raise BlankingError("options 必须为 JSON 对象")
        def progress(stage, completed=0, total=0):
            print("AB_PROGRESS " + json.dumps({"stage": stage, "completed": completed, "total": total}),
                  file=sys.stderr, flush=True)

        def recognized(summary):
            print("AB_RECOGNIZED " + json.dumps(summary), file=sys.stderr, flush=True)

        result = process_assembly(Path(args.input), Path(args.output_dir), options, progress, recognized,
                                  reference_file=args.process_reference, split_reference_file=args.split_reference)
        print(json.dumps({"resultFile": "result.json"} if args.result_file_only else result, ensure_ascii=False))
        return 0
    except BlankingError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    except Exception as exc:
        # Never expose local filesystem paths in public error payloads
        safe_msg = re.sub(r"[A-Za-z]:\\[^\s\"']+|/[^\s\"']+", "<path>", str(exc))
        print(json.dumps({"error": f"整机拆分处理失败: {safe_msg[:180]}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--wait-for-job"]:
        request = sys.stdin.readline()
        sys.exit(main(json.loads(request)) if request else 0)
    sys.exit(main())
