"""Local operations on a single private job directory, with fixed file names."""
from pathlib import Path
from types import SimpleNamespace
import json
import os
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'restore/skills/xy-drawing-restore/scripts'), str(ROOT / 'engine/scripts')]


def draft(folder, factor):
    import ezdxf
    from restoration_geometry import add_cubic_chain
    doc = ezdxf.new('R2010')
    doc.units = 4
    layout = doc.modelspace()
    scale = factor * 25.4 / 72
    offset = 0
    skipped = 0
    manifest = json.loads((folder / 'manifest.json').read_bytes())
    for i, page in enumerate(manifest['pages'], 1):
        data = json.loads((folder / page['native']).read_bytes())
        layer = f'PAGE-{i}'
        doc.layers.add(layer)
        attrs = {'layer': layer}

        def xy(p):
            return offset + p[0] * scale, (data['height_points'] - p[1]) * scale

        for item in data['lines'] + data['rects'] + data['curves']:
            path = item.get('path') or []
            if not path or not item.get('stroke'):
                skipped += 1
                continue
            start = point = None
            for op, *args in path:
                if op == 'm':
                    start = point = xy(args[0])
                elif op in ('l', 'h') and point is not None:
                    end = start if op == 'h' else xy(args[0])
                    if end != point:
                        layout.add_line(point, end, dxfattribs=attrs)
                    point = end
                elif op == 'c' and point is not None and len(args) == 3:
                    controls = [point] + [xy(p) for p in args]
                    try:
                        add_cubic_chain(layout, [controls], .05, dxfattribs=attrs)
                    except ValueError:
                        skipped += 1
                    point = controls[-1]
                else:
                    point = None
                    skipped += 1
        offset += data['width_points'] * scale + 20
    if len(layout):
        doc.saveas('drawing.dxf')
    return len(layout), skipped


def process(kind, ext, factor):
    import restore_tools
    source = Path('source.' + ext)
    if kind == 'restore':
        folder = Path('pageset')
        if ext == 'pdf':
            import pypdfium2
            with pypdfium2.PdfDocument(str(source)) as pdf:
                if len(pdf) > 24:
                    raise ValueError('单次最多 24 页，请先拆分 PDF。')
        else:
            from PIL import Image
            with Image.open(source) as im:
                if getattr(im, 'n_frames', 1) > 24 or im.width * im.height > 50_000_000:
                    raise ValueError('图片超过 24 帧或 5000 万像素，请分批处理。')
        record = restore_tools.prepare(SimpleNamespace(out=folder, inputs=[source], max_pixels=10_000_000))
        shutil.copyfile(folder / 'pages/s1-p1.png', 'preview.png')
        shutil.make_archive('sources', 'zip', folder)
        summary = dict(pages=record['pages'], physical_scale_verified=False, paper_multiplier=factor)
        if ext == 'pdf':
            count, skipped = draft(folder, factor)
            summary.update(entities=count, skipped=skipped)
            if count:
                return dict(**summary, note=f'已提取 {count} 个线条图元，跳过 {skipped} 项。DXF 为纸面线稿，文字、填充、遮挡与比例请逐页复核。')
        return dict(**summary, note='原稿与逐页预览已打包。未提取到可用矢量线，请按已知尺寸重建。')
    if kind == 'inspect':
        info = restore_tools.inspect_dxf(SimpleNamespace(dxf=source, out='inspection.json'))
        restore_tools.preview(SimpleNamespace(dxf=source, out='preview.png', record=None))
        return dict(entities=info['entities'], units=info['units'],
                    note='已回读 DXF 实体与标注。' + ('单位为毫米。' if info['units'] == 4 else '单位未指定或非毫米，报告保留原始数值，请复核。'))
    if kind == 'split':
        from split_assembly import process_assembly
        report = process_assembly(source, Path('parts'), {'kFactor': factor})
        for name in ('blanking_pack.zip', 'reference_blanking.zip', 'bom.csv'):
            path = Path('parts') / name
            if path.is_file():
                path.rename(name)
        count = len(report['parts'])
        quantity = sum(p['quantity'] for p in report['parts'])
        report['note'] = f'识别 {count} 种，共 {quantity} 件。K = {factor:g}。请核对材料、厚度、展开状态和待复核项。'
        return report
    if kind == 'repair':
        import repair_cad as repair
        repair._init_cad_units()
        opts = repair._parse_options('{"fillHoles":false}')
        shape = repair._read_shape(str(source))
        before = repair.diagnose_shape(shape)
        fixed, actions, filled = repair.repair_shape(shape, opts)
        after = repair.diagnose_shape(fixed)
        paths = repair._export_outputs(fixed, '.')
        Path(paths['step']).rename('model.step')
        Path(paths['stl']).rename('model.stl')
        score, warnings = repair._evaluate_health(after, opts)
        return dict(before=before, after=after, actions=actions, options=opts,
                    healthScore=score, warnings=warnings,
                    note=repair._build_summary(before, after, filled) + ' 请对照原模型核对关键面和孔位。')
    if kind == 'verify':
        from verify_modeling import inspect_output
        source.rename('model.step')
        return inspect_output(Path.cwd())
    if kind == 'extrude':
        from model_from_dxf import run
        exe = Path(os.getenv('FREECAD_PYTHON') or os.environ['XYCAD_CAD_PYTHON'])
        result = run(source.resolve(), Path.cwd(), ROOT, exe, True, folded=True, reference_thickness=factor)
        if not result.get('eligible'):
            raise ValueError('无法可靠识别等厚轮廓。请检查单位、闭合外框、孔槽与厚度标注。')
        return result
    raise ValueError('未知任务')


if __name__ == '__main__':
    try:
        result = process(sys.argv[1], sys.argv[2], float(sys.argv[3]))
    except ImportError:
        raise
    except Exception as exc:
        result = {'error': str(exc)[:300] or '文件解析失败'}
    Path('result.json').write_text(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2), 'utf8')
