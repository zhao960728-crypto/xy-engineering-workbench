"""Build linked product definitions and check the saved assembly STEP in world coordinates."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile
from collections import Counter
import json
import math
import sys
import FreeCAD as App
import Import
import Part

spec = spec_from_file_location('drawing_part', Path(__file__).with_name('build-drawing-model.py'))
cad = module_from_spec(spec)
spec.loader.exec_module(cad)

def placement(item):
    rx, ry, rz = item['rotation']
    return App.Placement(App.Vector(*item['origin']), App.Rotation(rz, ry, rx))

def signature(shape):
    solids = shape.Solids
    if len(solids) != 1:
        raise ValueError('装配回读的单个构件必须含一个实体')
    return [shape.Volume, *cad.bounds(shape), *tuple(solids[0].CenterOfMass)]

def readback(file, expected, groups=False):
    shape = Part.read(str(file))
    actual = list(shape.Solids)
    if not shape.isValid() or len(actual) != len(expected):
        raise ValueError('STEP 回读实体数或有效性不符：'+file.name)
    unmatched = [signature(s) for s in actual]
    for source in expected:
        pred = signature(source)
        i = next((i for i,v in enumerate(unmatched) if all(math.isclose(a,b,rel_tol=1e-7,abs_tol=.0001)
                                                          for a,b in zip(v,pred))), None)
        if i is None:
            raise ValueError('STEP 实例位置、体积或包络发生变化：'+file.name)
        unmatched.pop(i)
    if groups and 'NEXT_ASSEMBLY_USAGE_OCCURRENCE' not in file.read_text('ascii',errors='ignore'):
        raise ValueError('STEP 遗失装配引用：'+file.name)

def build(folder, model):
    defs = {}
    meta = []
    asm = App.newDocument('Product')
    for part in model['parts']:
        geometry = part['geometry']
        doc = None
        if geometry['profile'] == 'preparedPart':
            shape = Part.read(str(folder/'prepared'/(str(int(geometry['index']))+'.step')))
            # This file is the generated STEP. The native SLDPRT has its own mass-properties receipt.
            step_measurement = geometry.get('stepMeasurement', geometry['receipt'])
            cad.check_solid(shape, step_measurement['volume'], part['name'])
        else:
            doc, tip = cad.model_document(geometry)
            doc.recompute()
            shape = tip.Shape.copy()
        cad.check_solid(shape, shape.Volume, part['name'])
        name = 'parts/'+part['id']+'.step'
        (folder/'parts').mkdir(exist_ok=True)
        shape.exportStep(str(folder/name))
        readback(folder/name,[shape])
        if doc is not None:
            App.closeDocument(doc.Name)
        body = asm.addObject('Part::Feature','PartDefinition')
        body.Label, body.Shape = part['name'],shape
        defs[part['id']] = body
        meta.append({'id':part['id'],'name':part['name'],'file':name})
    groups = {g['id']:g for g in model['layout']['groups']}
    group_files = {}
    def construct(key):
        if key in defs:
            return defs[key]
        group = groups[key]
        obj = asm.addObject('App::Part','Subassembly')
        obj.Label = group['name']
        for item in group['children']:
            child = construct(item['ref'])
            link = asm.addObject('App::Link','Occurrence')
            link.LinkedObject = child
            obj.addObject(link)
            link.LinkPlacement = placement(item)
            link.Label = item['name']
        asm.recompute()
        defs[key] = obj
        return obj
    root = model['layout']['root']
    product = construct(root)
    leaves = []
    def expand(ref, frame, label):
        if ref not in groups:
            s = defs[ref].Shape.copy()
            s.Placement = frame.multiply(s.Placement)
            leaves.append((ref,label,s))
            return
        for item in groups[ref]['children']:
            expand(item['ref'],frame.multiply(placement(item)),label+'/'+item['name'])
    expand(root,App.Placement(),product.Label)
    if len(leaves) != model['layout']['count']:
        raise ValueError('总装实例展开数不一致')
    for i,(_,name,s) in enumerate(leaves):
        for _,other,t in leaves[:i]:
            if s.BoundBox.intersect(t.BoundBox) and s.common(t).Volume > .00001:
                raise ValueError('装配实体干涉：'+name+' / '+other)
    (folder/'assemblies').mkdir()
    for key,group in groups.items():
        target = 'model.step' if key == root else 'assemblies/'+key+'.step'
        Import.export([defs[key]],str(folder/target))
        group_files[key] = target
        local = list(defs[key].Shape.Solids) if key != root else [s for _,_,s in leaves]
        readback(folder/target,local,True)
    # Each distinct parent-child edge must survive STEP assembly export, even when
    # several occurrences reference the same subassembly definition.
    uses = (folder/'model.step').read_text('ascii',errors='ignore').count('NEXT_ASSEMBLY_USAGE_OCCURRENCE')
    if uses < sum(len(g['children']) for g in groups.values()):
        raise ValueError('总装 STEP 缺少子装配或实例记录')
    shapes = [s for _,_,s in leaves]
    summary = {'backend':'freecad','solids':len(leaves),'definitions':len(meta),'groups':len(groups),
               'volume':sum(s.Volume for s in shapes),'bounds':cad.bounds(Part.makeCompound(shapes)),
               'assemblyOccurrences':uses}
    manifest = {'name':model['name'],'units':'mm','rotation':'degrees, Rz * Ry * Rx','root':root,'parts':meta,
                'groups':[{**g,'file':group_files[k]} for k,g in groups.items()],
                'installedQuantities':dict(Counter(k for k,_,_ in leaves)), 'summary':summary}
    with ZipFile(folder/'structure.zip','w',ZIP_DEFLATED) as z:
        for name in [*group_files.values(),*(p['file'] for p in meta)]:
            z.write(folder/name,name)
        z.writestr('装配明细.json',json.dumps(manifest,ensure_ascii=False,indent=2))
    App.closeDocument(asm.Name)
    return summary

if __name__ == '__main__':
    folder=Path(sys.argv[1])
    try:
        result=build(folder,json.loads((folder/'input.json').read_bytes()))
    except Exception as exc:
        result={'error':str(exc)}
    (folder/'result.json').write_text(json.dumps(result,ensure_ascii=False,allow_nan=False),encoding='utf8')
