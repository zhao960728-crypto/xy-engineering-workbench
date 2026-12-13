"""Create native, editable FreeCAD features and verify both saved formats."""

import json
import math
from pathlib import Path
import sys

import FreeCAD as App
import Part
import Sketcher

import drawing_profiles as profiles
import feature_program as program


V = App.Vector
EPS = 1e-6


def line(a, b):
    return Part.LineSegment(a, b)


def polygon(points):
    return [line(a, b) for a, b in zip(points, points[1:] + points[:1])]


def cad_curves(curves):
    def point(p):
        return V(p.real, p.imag, 0)
    result = []
    for curve in curves:
        if isinstance(curve, profiles.Line):
            result.append(line(point(curve.start), point(curve.end)))
        elif isinstance(curve, profiles.Arc):
            result.append(Part.Arc(point(curve.start), point(curve.middle), point(curve.end)))
        else:
            result.append(Part.Circle(point(curve.center), V(0, 0, 1), curve.radius))
    return result


def check_solid(shape, expected, label):
    if shape.isNull() or not shape.isValid() or len(shape.Solids) != 1 or not shape.Solids[0].isClosed():
        raise ValueError(label + '未形成单一有效闭合实体，请检查尺寸、相交轮廓或折弯干涉')
    if not math.isclose(shape.Volume, expected, rel_tol=2e-8, abs_tol=1e-7):
        raise ValueError(label + '的体积与输入几何不一致，请检查孔是否重叠、越界或切入其他直段')


def add_sketch(body, name, label, curves):
    sketch = body.newObject('Sketcher::SketchObject', name)
    sketch.Label = label
    sketch.addGeometry(curves, False)
    if len(curves) > 1:
        endpoints = [(i, end, sketch.getPoint(i, end))
                     for i in range(len(curves)) for end in (1, 2)]
        # Keep the wire closed when shared endpoints are edited in Sketcher.
        while endpoints:
            i, end, point = endpoints.pop()
            matches = [(k, j, other) for k, (j, other, at) in enumerate(endpoints)
                       if i != j and (point - at).Length <= EPS]
            if len(matches) != 1:
                raise ValueError(label + '存在断点或重合的顶点')
            k, j, other = matches[0]
            endpoints.pop(k)
            sketch.addConstraint(Sketcher.Constraint('Coincident', i, end, j, other))
    return sketch


def folded_placement(sketch, flange, thickness):
    position, tangent, normal, _ = flange
    origin = position - normal * (thickness / 2)
    world_tangent = V(tangent.real, 0, tangent.imag)
    world_normal = V(-normal.real, 0, -normal.imag)
    rotation = App.Rotation(world_tangent, V(0, -1, 0), world_normal, 'ZXY')
    sketch.Placement = App.Placement(V(origin.real, 0, origin.imag), rotation)


def contour_document(doc, body, model):
    if model['holes']:
        raise ValueError('截面包含未表达的附加开孔')
    revolve = model['profile'] == 'revolvedContour'
    curves = profiles.contour_curves(model['contour'])
    sketch = add_sketch(body, 'Profile', '回转母线及端面' if revolve else '型材截面', cad_curves(curves))
    if revolve:
        sketch.Placement = App.Placement(V(0,0,0), App.Rotation(V(1,0,0),90))
    doc.recompute()
    wires = sketch.Shape.Wires
    if len(wires) != 1 or not wires[0].isClosed():
        raise ValueError('截面须为一条闭合轮廓')
    face = Part.Face(wires[0])
    if not face.isValid() or face.Area <= EPS:
        raise ValueError('截面自交或面积无效，请核对顶点顺序')
    if revolve:
        if face.optimalBoundingBox(False,False).XMin < -EPS:
            raise ValueError('回转截面须处于轴线同一侧')
        tip = body.newObject('PartDesign::Revolution','Revolution')
        tip.Profile, tip.ReferenceAxis, tip.Angle = sketch, (sketch,['V_Axis']), 360
        tip.Label = '截面整周回转'
        expected = 2*math.pi*face.CenterOfMass.x*face.Area
    else:
        tip = body.newObject('PartDesign::Pad','Pad')
        tip.Profile, tip.Length = sketch, model['extrusionLength']
        tip.Label = '型材截面拉伸'
        expected = face.Area*model['extrusionLength']
    doc.recompute()
    check_solid(tip.Shape, expected, tip.Label)
    if sketch.ViewObject:
        sketch.Visibility = False
    return doc, tip


def section_document(doc, body, model):
    guide = model['profile'] == 'guideLug'
    wire, area, cavities = profiles.section_geometry(model)
    profile = add_sketch(body, 'Section', '截面外轮廓', cad_curves(wire))
    depth = model['width'] if guide else model['extrusionLength']
    if guide:
        profile.Placement = App.Placement(V(0, 0, 0), App.Rotation(V(1, 0, 0), 90))
    tip = body.newObject('PartDesign::Pad', 'Pad')
    tip.Label = '底座宽度' if guide else '轴向截取长度'
    tip.Profile, tip.Length, tip.Reversed = profile, depth, guide
    doc.recompute()
    expected = area * depth
    check_solid(tip.Shape, expected, '截面拉伸')
    if profile.ViewObject:
        profile.Visibility = False

    def cut(sketch, removed, label, along_pad=True):
        nonlocal tip, expected
        pocket = body.newObject('PartDesign::Pocket', 'Pocket')
        pocket.Label, pocket.Profile = label, sketch
        if along_pad:
            pocket.setExpression('Length', 'Pad.Length')
        else:
            pocket.Length = model['thickness']
        doc.recompute()
        expected -= removed
        check_solid(pocket.Shape, expected, label)
        if sketch.ViewObject:
            sketch.Visibility = tip.Visibility = False
        tip = pocket

    for curves, cavity_area in cavities:
        sketch = add_sketch(body, 'Cavity', '导向孔截面' if guide else '内腔截面', cad_curves(curves))
        if guide:
            sketch.Placement = profile.Placement
        else:
            sketch.setExpression('Placement.Base.z', 'Pad.Length')
        cut(sketch, cavity_area*depth, '导向通孔' if guide else '截面内腔')
    for i, hole in enumerate(model['holes'], 1):
        if not guide or hole['type'] != 'circle':
            raise ValueError('截面含未支持的附加开孔')
        x, y, r = hole['x'], hole['y'], hole['d']/2
        if (min(x-r, model['length']-x-r, y-r, depth-y-r) <= EPS or
                abs(x-model['axisX']) <= model['radius']+r+EPS):
            raise ValueError('安装孔须在底板内并避开耳座')
        curves, hole_area, _, _ = profiles.hole_profile(hole)
        sketch = add_sketch(body, 'MountingHole', f'安装孔 {i} 草图', cad_curves(curves))
        sketch.Placement = App.Placement(V(0, 0, model['thickness']), App.Rotation())
        cut(sketch, hole_area*model['thickness'], f'底板安装通孔 {i}', along_pad=False)
    return doc, tip


def chamfer_hole_rims(body, tip, model):
    chamfer = model['holeChamfer']
    size, side, thickness = chamfer['size'], chamfer['side'], model['thickness']
    levels = {'top': [thickness], 'bottom': [0], 'both': [0, thickness]}[side]
    if not 0 < size * len(levels) < thickness:
        raise ValueError('孔口倒角须保留直孔段')
    circles = [hole for hole in model['holes'] if hole['type'] == 'circle']
    rims = []
    for index, edge in enumerate(tip.Shape.Edges, 1):
        curve = edge.Curve
        if not isinstance(curve, Part.Circle) or abs(abs(curve.Axis.z)-1) > EPS:
            continue
        if abs(edge.Length-2*math.pi*curve.Radius) > EPS or not any(abs(curve.Center.z-z)<EPS for z in levels):
            continue
        if any(math.hypot(curve.Center.x-h['x'], curve.Center.y-h['y']) < EPS
               and abs(curve.Radius-h['d']/2) < EPS for h in circles):
            rims.append('Edge'+str(index))
    if not circles or len(rims) != len(circles)*len(levels):
        raise ValueError('未能逐一定位所选板面的圆通孔边')
    feature = body.newObject('PartDesign::Chamfer', 'HoleChamfer')
    feature.Label = '圆通孔口 45° 倒角'
    feature.Base, feature.Size = (tip, rims), size
    body.Document.recompute()
    # A 45-degree chamfer removes a frustum minus the existing straight bore.
    removed = len(levels)*sum(math.pi*(h['d']/2*size**2+size**3/3) for h in circles)
    check_solid(feature.Shape, tip.Shape.Volume-removed, '孔口倒角')
    if tip.ViewObject:
        tip.Visibility = False
    return feature


def program_document(doc, body, model):
    rotations = {'XY': App.Rotation(), 'XZ': App.Rotation(V(1,0,0), 90),
                 'YZ': App.Rotation(V(1,1,1), 120)}
    previous = None
    for index, (label, op, plane, start, depth, curves) in enumerate(program.feature_steps(model), 1):
        sketch = add_sketch(body, 'Profile'+str(index), label+' 草图', cad_curves(curves))
        sketch.Placement = App.Placement(V(*program.world_point(plane, start, 0j)), rotations[plane])
        feature = body.newObject('PartDesign::Pad' if op == 'add' else 'PartDesign::Pocket', 'Feature'+str(index))
        feature.Label, feature.Profile, feature.Length = label, sketch, abs(depth)
        feature.Reversed = (depth < 0) ^ (plane == 'XZ') ^ (op == 'cut')
        doc.recompute()
        shape = feature.Shape
        if shape.isNull() or len(shape.Solids) != 1 or not shape.isValid() or not shape.Solids[0].isClosed():
            raise ValueError(f'第 {index} 步 {label} 未得到一个有效闭合实体，请核对平面、方向和轮廓')
        old = previous.Shape.Volume if previous is not None else 0.
        if (shape.Volume-old) * (1 if op == 'add' else -1) <= EPS:
            raise ValueError(f'第 {index} 步 {label} 未改变实体，请核对起点、方向和深度')
        if sketch.ViewObject:
            sketch.Visibility = False
            if previous is not None:
                previous.Visibility = False
        previous = feature
    program.check_result(model, bounds(previous.Shape), previous.Shape.Volume)
    return doc, previous


def model_document(model):
    doc = App.newDocument('DrawingModel')
    body = doc.addObject('PartDesign::Body', 'Body')
    if model['profile'] == 'featureProgram':
        return program_document(doc, body, model)
    if model['profile'] in ('extrudedContour', 'revolvedContour'):
        return contour_document(doc, body, model)
    if model['profile'] in ('rectangularTube', 'slottedRound', 'archedTube', 'guideLug'):
        return section_document(doc, body, model)
    thickness = model['thickness']
    folded = model['profile'] == 'folded'
    if folded:
        curves, flanges, area = profiles.folded_profile(model)
        profile = add_sketch(body, 'Section', '折弯截面', cad_curves(curves))
        profile.Placement = App.Placement(V(0, 0, 0), App.Rotation(V(1, 0, 0), 90))
        depth = model['width']
    else:
        if model['profile'] == 'rounded':
            curves = cad_curves(profiles.rounded_rectangle(model['length'], model['width'], model['cornerRadius']))
        else:
            points = model.get('outline')
            if points is None:
                length, width = model['length'], model['width']
                points = [(0, 0), (length, 0), (length, width), (0, width)]
            curves = polygon([V(x, y, 0) for x, y in points])
        profile = add_sketch(body, 'Outline', '板料轮廓', curves)
        if model['profile'] == 'rectangle':
            for i in range(4):
                direction = 'Horizontal' if i % 2 == 0 else 'Vertical'
                profile.addConstraint(Sketcher.Constraint(direction, i))
            profile.addConstraint(Sketcher.Constraint('Coincident', 0, 1, -1, 1))
            profile.addConstraint(Sketcher.Constraint('Distance', 0, model['length']))
            profile.addConstraint(Sketcher.Constraint('Distance', 1, model['width']))
        depth = thickness
    doc.recompute()
    if not folded:
        wire = profile.Shape.Wires
        if len(wire) != 1 or not wire[0].isClosed():
            raise ValueError('外轮廓须为单一闭合边界')
        face = Part.Face(wire[0])
        if not face.isValid() or face.Area <= EPS:
            raise ValueError('外轮廓无效或自交')
        area = face.Area
    pad = body.newObject('PartDesign::Pad', 'Pad')
    pad.Label = '板宽拉伸' if folded else '板厚拉伸'
    pad.Profile = profile
    pad.Length = depth
    doc.recompute()
    check_solid(pad.Shape, area * depth, '板料')
    if profile.ViewObject:
        profile.Visibility = False
    tip = pad
    for i, hole in enumerate(model['holes'], 1):
        curves, hole_area, rx, ry = profiles.hole_profile(hole)
        sketch = add_sketch(body, 'HoleSketch' + str(i), '孔 ' + str(i) + ' 草图', cad_curves(curves))
        if hole['type'] == 'circle':
            sketch.addConstraint(Sketcher.Constraint('Diameter', 0, hole['d']))
        if folded:
            flange = flanges[hole['face']]
            if (hole['x'] - rx <= EPS or hole['x'] + rx >= flange[3] - EPS
                    or hole['y'] - ry <= EPS or hole['y'] + ry >= depth - EPS):
                raise ValueError(f'孔 {i} 接触或跨过所选直段的边缘/折弯切点')
            folded_placement(sketch, flange, thickness)
        else:
            sketch.setExpression('Placement.Base.z', 'Pad.Length')
        doc.recompute()
        expected = tip.Shape.Volume - hole_area * thickness
        pocket = body.newObject('PartDesign::Pocket', 'Pocket' + str(i))
        pocket.Label = '圆通孔 ' + str(i) if hole['type'] == 'circle' else '腰形通孔 ' + str(i)
        pocket.Profile = sketch
        if folded:
            pocket.Length = thickness
        else:
            pocket.setExpression('Length', 'Pad.Length')
        doc.recompute()
        check_solid(pocket.Shape, expected, '孔 ' + str(i))
        if sketch.ViewObject:
            sketch.Visibility = False
            tip.Visibility = False
        tip = pocket
    if model.get('holeChamfer'):
        tip = chamfer_hole_rims(body, tip, model)
    return doc, tip


def bounds(shape):
    # The conservative box of a revolved fillet can exceed the physical diameter.
    b = shape.optimalBoundingBox(False, False)
    return [b.XMin, b.YMin, b.ZMin, b.XMax, b.YMax, b.ZMax]


def main(output, model):
    doc, feature = model_document(model)
    before = feature.Shape
    expected = before.Volume
    box = bounds(before)
    step = output / 'model.step'
    project = output / 'model.FCStd'
    before.exportStep(str(step))
    doc.saveAs(str(project))
    App.closeDocument(doc.Name)
    from_step = Part.Shape()
    from_step.read(str(step))
    doc = App.openDocument(str(project))
    doc.recompute()
    for label, shape in [('STEP 回读', from_step), ('FreeCAD 工程回读', doc.Body.Shape)]:
        check_solid(shape, expected, label)
        if not all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip(box, bounds(shape))):
            raise ValueError(label + '的外廓与生成实体不一致')
    App.closeDocument(doc.Name)
    return {'volume': expected, 'bounds': box, 'solids': 1}


if __name__ == '__main__':
    folder = Path(sys.argv[1])
    try:
        output = main(folder, json.loads((folder / 'input.json').read_text(encoding='utf-8')))
    except Exception as error:
        output = {'error': str(error)}
    (folder / 'result.json').write_text(json.dumps(output, ensure_ascii=False, allow_nan=False), encoding='utf-8')
