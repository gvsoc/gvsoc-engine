# SPDX-License-Identifier: Apache-2.0
"""Run from plugins/3dice with python -m unittest discover -s tests."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import gvsoc_3dice as ice


EXAMPLE = Path(__file__).resolve().parents[1] / 'examples' / 'two-memory' / 'config.json'


class MappingTests(unittest.TestCase):
    def test_order_and_fixed_power(self):
        mapping = {'A.cache': {'path': '/cache', 'voltage_v': 0.8}, 'B.pad': {'power_w': 0}}
        regions = ice._regions(mapping, ['B.pad', 'A.cache'])
        self.assertEqual(regions[0], {'power_w': 0})
        initial = ice._exchange({'phase': 'init'}, dict(regions=regions, initial_c=30))
        self.assertEqual(initial, [dict(path='/cache', voltage_v=0.8, temperature_c=30)])

    def test_invalid_mappings(self):
        a = {'path': '/cache'}
        for mapping in ({'A': a}, {'A': a, 'B': a}, {'A': a, 'B': {'power_w': -1}},
                        {'A': a, 'B': {'power_w': float('nan')}},
                        {'A': a, 'B': {'power_w': 0, 'path': '/pad'}},
                        {'A': {'power_w': 0}, 'B': {'power_w': 0}}):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                ice._regions(mapping, ['A', 'B'])

    def test_target_is_optional(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            stack, mapping = ice._prepare(json.loads(EXAMPLE.read_text()), EXAMPLE.parent,
                                          run, 1000000, None)
            self.assertTrue(stack.is_file())
            self.assertTrue((run / 'memory.flp').is_file())
            self.assertEqual(len(mapping), 2)
            with self.assertRaisesRegex(ValueError, 'prepare_3dice'):
                ice._prepare({'from_target': True}, EXAMPLE.parent, run, 1000000, None)


@unittest.skipUnless(shutil.which('gvsoc-3dice-driver') and shutil.which('gvsoc-3dice-hook'),
                     'Build the 3D-ICE driver and install the Python package for solver tests')
class DriverTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def session(self, interval=1000000):
        return ice.session(config=EXAMPLE, work_dir=self.work, interval_ps=interval, target=None)

    def exchange(self, pair, phase, components, start, end):
        hook, config = pair
        request, response = self.work / 'request.json', self.work / 'response.json'
        request.write_text(json.dumps(dict(
            protocol=dict(name='gvsoc-power-hook', version=1), phase=phase,
            window=dict(start_ps=start, end_ps=end), components=components,
            temperature_unit='celsius')))
        response.unlink(missing_ok=True)
        subprocess.run([hook, '--config', config, '--request', request, '--response', response,
                        '--phase', phase], check=True, timeout=10)
        return {v['path']: v['temperature_c'] for v in json.loads(response.read_text())['temperatures']}

    def test_named_feedback_and_empty_final(self):
        with self.session() as pair:
            self.assertEqual(self.exchange(pair, 'init', [], 0, 0), {'/mem0': 25, '/mem1': 25})
            powers = [dict(path='/mem1', total_w=0), dict(path='/mem0', total_w=0.25)]
            result = self.exchange(pair, 'update', powers, 0, 1000000)
            self.assertGreater(result['/mem0'], result['/mem1'])
            self.assertGreater(result['/mem0'], 25)
            self.assertEqual(self.exchange(pair, 'final', [], 1000000, 1000000), {})
        self.assertFalse(list(self.work.glob('*/ice.sock')))

    def test_wrong_slot_reaps_driver(self):
        with self.assertRaisesRegex(ValueError, 'does not match'), self.session(2000000):
            self.fail('Interval mismatch should stop the launch')
        self.assertFalse(list(self.work.glob('*/ice.sock')))

    def test_interrupted_session(self):
        with self.assertRaises(KeyboardInterrupt), self.session():
            raise KeyboardInterrupt
        self.assertFalse(list(self.work.glob('*/ice.sock')))


if __name__ == '__main__':
    unittest.main()
