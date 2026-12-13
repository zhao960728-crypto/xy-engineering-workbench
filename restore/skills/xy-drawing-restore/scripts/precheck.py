# Copyright 2026 XY (GitHub: zhao960728-crypto)
# SPDX-License-Identifier: LicenseRef-XY-Source
"""Bind selected original-page features to a subsequent saved DXF."""
from pathlib import Path

from PIL import Image

from restore_tools import asset_path, finite_number, protect_output, read_json, sha, source_assets, source_findings, write_json


SCHEMA = 'xy-restoration-source-precheck-v1'
GEOMETRY_ANCHORS = {'line_length', 'circle_diameter', 'arc_radius', 'bbox_width', 'bbox_height'}
SOURCE_FIELDS = ('kind', 'expected_mm', 'tolerance_mm', 'source_basis', 'source_text', 'derivation')


def source_plan(record):
    """Use the same page/region/anchor records before and after adding CAD handles."""
    plan = {key: record[key] for key in ('manifest_sha256', 'scope', 'scope_description', 'tolerance_mm')}
    plan['pages'] = []
    for page in record['pages']:
        regions = []
        for region in page['regions']:
            source = {key: region[key] for key in ('id', 'source_box_px', 'scale_status')}
            if 'reason' in region:
                source['reason'] = region['reason']
            source['anchors'] = [{key: anchor[key] for key in SOURCE_FIELDS if key in anchor}
                                 for anchor in region.get('anchors', [])]
            regions.append(source)
        plan['pages'].append({'id': page['id'], 'regions': regions})
    return plan


def verify_plan(manifest_path, manifest, plan, manifest_sha):
    if (plan['manifest_sha256'] != manifest_sha or plan['scope'] not in {'entire_source', 'selected_region'}
            or not str(plan['scope_description']).strip()):
        raise ValueError('Precheck must bind the current source manifest and restoration scope.')
    tolerance = finite_number(plan['tolerance_mm'], positive=True)
    index = {p['id']: p for p in manifest['pages']}
    pages = plan['pages']
    if len(pages) != len(index) or {p['id'] for p in pages} != index.keys():
        raise ValueError('Precheck must cover each source page once.')
    for page in pages:
        regions = page['regions']
        ids = [region['id'] for region in regions]
        if not ids or len(ids) != len(set(ids)) or any(not isinstance(key, str) or not key.strip() for key in ids):
            raise ValueError('Each prechecked page needs distinct regions.')
        image_path = asset_path(manifest_path.parent, index[page['id']]['preview'])
        with Image.open(image_path) as image:
            width, height = image.size
        for region in regions:
            box, anchors = region['source_box_px'], region['anchors']
            if (not isinstance(box, list) or len(box) != 4 or any(type(value) is not int for value in box)
                    or not (0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height)):
                raise ValueError('Locate the prechecked feature on the actual source page: ' + region['id'])
            if region['scale_status'] == 'no_geometric_content' and not anchors and str(region.get('reason', '')).strip():
                continue
            if region['scale_status'] != 'verified' or not any(a.get('kind') in GEOMETRY_ANCHORS for a in anchors):
                raise ValueError('A prechecked scale needs a measurable original feature: ' + region['id'])
            for anchor in anchors:
                if (anchor['kind'] not in GEOMETRY_ANCHORS | {'dimension_measurement'}
                        or anchor.get('source_basis') not in {'dimension', 'explicit_scale', 'user_reference'}
                        or not str(anchor.get('source_text', '')).strip() or not str(anchor.get('derivation', '')).strip()):
                    raise ValueError('Record the original annotation, location and scale derivation: ' + region['id'])
                finite_number(anchor['expected_mm'], positive=True)
                if finite_number(anchor.get('tolerance_mm', tolerance)) > tolerance:
                    raise ValueError('Anchor tolerance exceeds task tolerance.')


def precheck(args):
    manifest_path = Path(args.manifest).resolve()
    manifest = read_json(manifest_path)
    protect_output(args.out, [manifest_path, args.record, *source_assets(manifest_path, manifest)])
    digest = sha(manifest_path)
    findings = source_findings(manifest_path, manifest)
    if findings:
        raise ValueError('; '.join(findings))
    plan = source_plan(read_json(args.record))
    verify_plan(manifest_path, manifest, plan, digest)
    if sha(manifest_path) != digest:
        raise ValueError('Source manifest changed during precheck.')
    write_json(args.out, {'schema': SCHEMA, 'source_plan': plan})
    return {'status': 'prechecked', 'precheck': str(Path(args.out).resolve()), 'sha256': sha(args.out)}
