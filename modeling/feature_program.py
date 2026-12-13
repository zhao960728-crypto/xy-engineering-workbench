"""Evaluate dimensioned CAD features in millimetres for both geometry kernels."""
import ast
import math
import operator
import re

import drawing_profiles as geo

NAME = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,31}\Z')
OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
FUNCTIONS = {'sqrt': math.sqrt, 'abs': abs, 'sin': lambda d: math.sin(math.radians(d)),
             'cos': lambda d: math.cos(math.radians(d)), 'tan': lambda d: math.tan(math.radians(d))}
FRAMES = {'XY': ((0, 1), 2), 'XZ': ((0, 2), 1), 'YZ': ((1, 2), 0)}


def number(value, variables):
    def visit(node):
        if isinstance(node, ast.Constant) and type(node.value) in (float, int):
            return float(node.value)
        if isinstance(node, ast.Name) and node.id in variables:
            return variables[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return visit(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
        if isinstance(node, ast.BinOp) and type(node.op) in OPS:
            return OPS[type(node.op)](visit(node.left), visit(node.right))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCTIONS
                and len(node.args) == 1 and not node.keywords):
            return FUNCTIONS[node.func.id](visit(node.args[0]))
        raise ValueError('尺寸表达式含未定义参数或运算')

    if type(value) in (int, float):
        result = float(value)
    elif isinstance(value, str) and 0 < len(value) <= 160:
        try:
            tree = ast.parse(value.strip(), mode='eval')
            if sum(1 for _ in ast.walk(tree)) > 80:
                raise ValueError('尺寸表达式过长')
            result = visit(tree.body)
        except (ArithmeticError, SyntaxError, ValueError) as exc:
            raise ValueError('尺寸表达式无法计算：' + value) from exc
    else:
        raise ValueError('缺少尺寸或算式')
    if not math.isfinite(result) or abs(result) > 1e14:
        raise ValueError('尺寸计算超出有效范围')
    return result


def feature_steps(model, *, direct_extrusion=False):
    plan, variables = model['program'], model['dimensions']
    steps = plan['steps']
    if not isinstance(steps, list) or not 1 <= len(steps) <= (1536 if direct_extrusion else 120) or steps[0].get('op') != 'add':
        raise ValueError('轮廓数量超限或缺少外轮廓' if direct_extrusion else '组合特征须由实体拉伸开始，共 1 至 120 步')
    for i, s in enumerate(steps, 1):
        try:
            op, plane, label, shape = s['op'], s['plane'], s['label'], s['shape']
            if op not in ('add', 'cut') or plane not in FRAMES or not isinstance(label, str) or not label.strip():
                raise ValueError('缺少特征名称、操作或平面')
            def n(v):
                result = number(v, variables)
                if abs(result) > 100000:
                    raise ValueError('建模坐标或尺寸超过范围')
                return result
            start, depth = n(s['at']), n(s['depth'])
            if direct_extrusion and (plane != 'XY' or start != 0 or depth != variables['thickness']
                                     or op != ('add' if i == 1 else 'cut')):
                raise ValueError('仅支持同一平面的等厚实体和贯通孔')
            if abs(depth) < 1e-6:
                raise ValueError('拉伸深度为零')
            seq = s['coords']
            if not isinstance(seq, list) or not 1 <= len(seq) <= (2048 if direct_extrusion else 400):
                raise ValueError('草图坐标组无效')
            if shape == 'rect':
                x, y, width, height = map(n, seq)
                if min(width, height) <= 0:
                    raise ValueError('矩形的长、宽必须为正')
                curves = geo.rect(x, y, width, height)
            elif shape == 'circle':
                x, y, diameter = map(n, seq)
                if diameter <= 0:
                    raise ValueError('圆直径必须为正')
                curves = [geo.Circle(complex(x, y), diameter / 2)]
            elif shape == 'path':
                def pt(pair):
                    x, y = map(n, pair)
                    return complex(x, y)
                first = last = pt(seq[0])
                curves = []
                for segment in seq[1:]:
                    dest = pt(segment[-2:])
                    if len(segment) == 2:
                        curves.append(geo.Line(last, dest))
                    elif len(segment) == 4:
                        curves.append(geo.Arc(last, pt(segment[:2]), dest))
                    else:
                        raise ValueError('轮廓段需要端点或圆弧中点、端点')
                    if abs(dest-last) < geo.EPS:
                        raise ValueError('轮廓有零长度边')
                    last = dest
                if abs(first-last) > geo.EPS:
                    curves.append(geo.Line(last, first))
                if len(curves) < 2:
                    raise ValueError('轮廓未闭合')
            else:
                raise ValueError('草图类型无效')
            yield label[:80], op, plane, start, depth, curves
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f'组合特征第 {i} 步（{s.get("label","")}）无效：{exc}') from exc


def world_point(plane, at, point):
    axes, normal = FRAMES[plane]
    xyz = [0., 0., 0.]
    xyz[axes[0]], xyz[axes[1]], xyz[normal] = point.real, point.imag, at
    return tuple(xyz)


def check_result(model, box, volume):
    check, values = model['program']['check'], model['dimensions']
    if not isinstance(check.get('source'), str) or not check['source'].strip() or len(check['size']) != 3:
        raise ValueError('缺少图纸的三向包络核对依据')
    expected = [number(v, values) for v in check['size']]
    for axis, lo, hi, required in zip('XYZ', box[:3], box[3:], expected):
        if required <= 0 or not math.isclose(hi-lo, required, rel_tol=1e-7, abs_tol=1e-4):
            raise ValueError(f'{axis} 方向回读 {hi-lo:.6g} mm，图纸尺寸链为 {required:.6g} mm')
    if check.get('volume') is not None:
        expected_volume = number(check['volume'], values)
        if not math.isclose(volume, expected_volume, rel_tol=1e-6, abs_tol=1e-4):
            raise ValueError(f'回读体积 {volume:.8g}，图纸独立计算 {expected_volume:.8g} mm³')
