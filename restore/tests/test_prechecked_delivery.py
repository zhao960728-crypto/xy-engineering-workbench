"""Run the precheck and delivery commands against synthetic original pages."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import ezdxf
from PIL import Image, ImageDraw

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/xy-drawing-restore/scripts'
sys.path.insert(0, str(SCRIPTS))
from restoration_geometry import add_native_linear_dimension


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def invoke(*args, expected=0):
    result = subprocess.run([sys.executable, '-B', str(SCRIPTS / 'restore_tools.py'), *map(str, args)],
                            capture_output=True, encoding='utf-8', check=False)
    data = json.loads(result.stdout)
    if result.returncode != expected:
        raise AssertionError((args[0], result.returncode, data, result.stderr))
    return data


class PrecheckedDeliveryTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def prepare(self, page_count):
        source_files = []
        for index in range(page_count):
            path = self.root / f'source-{index + 1}.png'
            image = Image.new('RGB', (220, 100), 'white')
            draw = ImageDraw.Draw(image)
            draw.line((50, 55, 170, 55), fill='black', width=2)
            draw.text((100, 30), '120', fill='black')
            image.save(path)
            source_files.append(path)
        prepared = invoke('prepare', '--out', self.root / 'source', *source_files)
        self.manifest = Path(prepared['manifest'])
        pages = json.loads(self.manifest.read_bytes())['pages']
        self.record = {'manifest_sha256': prepared['sha256'], 'scope': 'entire_source',
                       'scope_description': 'Synthetic original pages', 'tolerance_mm': .05,
                       'pages': [{'id': p['id'], 'regions': [{'id': 'view', 'source_box_px': [40, 15, 180, 65],
                                'scale_status': 'verified', 'anchors': [{'kind': 'line_length',
                                'expected_mm': 120, 'source_basis': 'dimension',
                                'source_text': '120 above the horizontal line',
                                'derivation': 'The visible readout spans the line.'}]}]} for p in pages]}
        self.plan_path = self.root / 'source-plan.json'
        self.precheck_path = self.root / 'precheck.json'
        self.dxf = self.root / 'candidate.dxf'
        self.record_path = self.root / 'record.json'
        save(self.plan_path, self.record)

    def precheck(self, expected=0):
        return invoke('precheck', '--manifest', self.manifest, '--record', self.plan_path,
                      '--out', self.precheck_path, expected=expected)

    def draw(self, width=120):
        doc = ezdxf.new('R2010')
        doc.units = 4
        model = doc.modelspace()
        for index, page in enumerate(self.record['pages']):
            y = 100 * index
            line = model.add_line((0, y), (width, y))
            dim = add_native_linear_dimension(model, (0, y), (width, y), (0, y + 18), width)
            region = page['regions'][0]
            region['handles'] = [line.dxf.handle, dim.dxf.handle]
            region['anchors'][0]['handles'] = [line.dxf.handle]
            page['source_dimension_count'] = 1
            page['dimensions'] = [{'handle': dim.dxf.handle, 'source_text': '120',
                                   'source_reading': 120, 'unit': 'mm'}]
        doc.saveas(self.dxf)
        self.record['precheck_sha256'] = sha(self.precheck_path)
        save(self.record_path, self.record)

    def deliver(self, expected=0):
        return invoke('deliver', '--manifest', self.manifest, '--dxf', self.dxf,
                      '--record', self.record_path, '--precheck', self.precheck_path,
                      '--out', self.root / 'delivery', expected=expected)

    def test_single_page_is_delivered_without_reserializing_dxf(self):
        self.prepare(1)
        self.assertEqual(self.precheck()['status'], 'prechecked')
        self.draw()
        result = self.deliver()
        self.assertEqual(result['validation_mode'], 'xy-restoration-source-precheck-v1')
        self.assertEqual(result['checks']['anchors'][0]['actual_mm'], 120)
        row = result['pages'][0]
        self.assertEqual(sha(self.root / 'delivery' / row['dxf']['path']), sha(self.dxf))
        self.assertEqual(sha(self.root / 'delivery' / row['preview']['path']), row['preview']['sha256'])

    def test_multiple_pages_are_split_from_the_checked_model(self):
        self.prepare(2)
        self.precheck()
        self.draw()
        result = self.deliver()
        self.assertEqual(len(result['pages']), 2)
        for row in result['pages']:
            delivered = ezdxf.readfile(self.root / 'delivery' / row['dxf']['path']).modelspace()
            self.assertEqual(len(delivered.query('LINE')), 1)
            self.assertEqual(len(delivered.query('DIMENSION')), 1)

    def test_a_dimension_without_a_geometry_anchor_is_rejected_before_drawing(self):
        self.prepare(1)
        self.record['pages'][0]['regions'][0]['anchors'][0]['kind'] = 'dimension_measurement'
        save(self.plan_path, self.record)
        self.assertIn('measurable original feature', self.precheck(expected=2)['message'])
        self.assertFalse(self.precheck_path.exists())

    def test_dimension_handle_cannot_stand_in_for_a_prechecked_outline(self):
        self.prepare(1)
        page = self.record['pages'][0]
        anchor = page['regions'][0]['anchors'][0]
        anchor['kind'] = 'bbox_width'
        save(self.plan_path, self.record)
        self.precheck()
        self.draw()
        anchor['handles'] = [page['dimensions'][0]['handle']]
        save(self.record_path, self.record)
        self.assertIn('must use actual geometry handles', self.deliver(expected=2)['message'])

    def test_block_changed_source_expectation_or_wrong_dxf(self):
        self.prepare(1)
        self.precheck()
        self.draw(width=121)
        self.assertIn('does not match', self.deliver(expected=2)['message'])
        self.record['pages'][0]['regions'][0]['anchors'][0]['expected_mm'] = 121
        save(self.record_path, self.record)
        self.assertIn('preserve the original precheck', self.deliver(expected=2)['message'])
        self.assertFalse((self.root / 'delivery').exists())


if __name__ == '__main__':
    unittest.main()
