# SPDX-License-Identifier: Apache-2.0
"""Launcher contract tests. Run with python -m unittest discover -s tests."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from gvsoc import thermal


class Model:
    components = {}

    def connect_thermal_solver(self, write_fd, read_fd, period, domains):
        self.fds = write_fd, read_fd
        self.period = period
        self.domains = list(domains)


class TestThermal(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.model = Model()
        self.config = self.work / 'test.json'
        self.config.write_text('{}')
        self.hook = self.work / 'mock solver'
        self.args = SimpleNamespace(
            work_dir=self.work, thermal=None, thermal_interval_ps=None, thermal_config=None,
            power_hook_executable=self.hook, power_hook_config=self.config,
            power_hook_interval_ps=10, power_hook_timeout=5, power_hook_request_file=None,
            power_hook_response_file=None, power_hook_trace_file=None)
        self.write_hook("""
import json, sys
phase, request, response, config = sys.argv[2::2]
with open(request) as stream:
    message = json.load(stream)
assert message['phase'] == phase and message['config_file'] == config
message['temperatures'] = [
    dict(path='/a', temperature_c=25, voltage_v=0.7), dict(path='/b', temperature_c=30)
] if phase == 'init' else []
with open(response, 'w') as stream:
    json.dump(message, stream)
""")

    def write_hook(self, body):
        self.hook.write_text('#!/usr/bin/env python3\n' + body)
        self.hook.chmod(0o755)

    def plugin_args(self):
        self.args.thermal = 'test-solver'
        self.args.thermal_config = self.config
        self.args.power_hook_executable = None
        self.args.power_hook_config = None
        self.args.power_hook_interval_ps = None

    def test_protocol(self):
        def validate(points, phase='init', **changes):
            reply = dict(protocol=thermal.PROTOCOL, temperature_unit='celsius',
                         temperatures=points, phase=phase)
            reply.update(changes)
            return thermal._validate(reply, phase, {'/a': {}})

        valid = dict(path='/a', temperature_c=25)
        self.assertEqual(validate([], 'update'), {})
        for changes in [dict(temperature_unit='K'), dict(protocol={}),
                        dict(protocol={'name': 'gvsoc-power-hook', 'version': True})]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate([valid], **changes)
        for points in [[], [valid, valid], [valid, dict(valid, path='/a/b')]]:
            with self.assertRaises(ValueError):
                validate(points)
        for prop, values in dict(
            path=['a', '/a/', '/a/../b', '/', '/a//b', '/*'],
            temperature_c=[float('nan'), float('inf'), -273.15, False],
            voltage_v=[-1, 0, float('nan'), True],
        ).items():
            for value in values:
                with self.subTest(prop=prop, value=value), self.assertRaises(ValueError):
                    validate([{**valid, prop: value}])
        with self.assertRaises(ValueError):
            validate([dict(valid, voltage_v=0.5)], 'update')
        with self.assertRaises(ValueError):
            validate([dict(valid, path='/b')], 'final')

    def test_direct_hook_and_empty_final(self):
        with thermal.thermal_session(self.args, self.model) as session:
            self.assertEqual(self.model.period, 10)
            writer, reader = self.model.fds
            session.run([sys.executable, '-c', f"""
import os, struct
os.write({writer}, struct.pack('=qqdddddd', 10, 0, 0.25, 0.5, 25, 0, 1, 30))
assert struct.unpack('=dd', os.read({reader}, 16)) == (25, 30)
os.write({writer}, struct.pack('=qq', 0, 1))
assert len(os.read({reader}, 16)) == 16
"""])
        messages = [json.loads(line) for line in session.trace.read_text().splitlines()]
        self.assertEqual([m['phase'] for m in messages], ['init', 'update', 'final'])
        self.assertEqual(messages[1]['components'][0]['total_w'], 0.75)
        self.assertEqual(messages[2]['window'], {'start_ps': 10, 'end_ps': 10})
        self.assertEqual(messages[2]['components'], [])

    def test_reject_stale_response(self):
        path = self.work / 'power_hook_response.json'
        path.write_text('stale')
        self.write_hook('pass')
        with self.assertRaisesRegex(RuntimeError, 'Invalid init response'):
            with thermal.thermal_session(self.args, self.model):
                self.fail()
        self.assertFalse(path.exists())

    def test_hung_or_failed_hook(self):
        for body, error in [('import time\ntime.sleep(20)', 'timed out'),
                            ('raise SystemExit(7)', 'status 7')]:
            self.args.power_hook_timeout = 0.5
            self.write_hook(body)
            with self.assertRaisesRegex(RuntimeError, error):
                with thermal.thermal_session(self.args, self.model):
                    self.fail()

    def test_options_and_target(self):
        for key, value in [('power_hook_interval_ps', 0), ('power_hook_interval_ps', 2**63),
                           ('thermal', 'off'), ('power_hook_response_file', self.config),
                           ('power_hook_timeout', float('nan'))]:
            with self.subTest(key=key), patch.object(self.args, key, value):
                with self.assertRaises(ValueError), thermal.thermal_session(self.args, self.model):
                    self.fail()
        with self.assertRaisesRegex(ValueError, 'one ThermalModel'):
            with thermal.thermal_session(self.args, SimpleNamespace(components={})):
                self.fail()
        self.plugin_args()
        for entries in ([], [None, None]):
            with patch.object(thermal, 'entry_points', return_value=entries):
                with self.assertRaisesRegex(ValueError, 'Expected one installed'):
                    with thermal.thermal_session(self.args, self.model):
                        self.fail()

    def test_plugin_cleanup(self):
        self.plugin_args()
        closed = []

        @contextmanager
        def plugin(*, config, work_dir, interval_ps, target):
            self.assertEqual((config, work_dir, interval_ps, target),
                             (self.config, self.work, 100_000_000, self.model))
            try:
                yield self.hook, self.config
            finally:
                closed.append(True)

        old = signal.getsignal(signal.SIGTERM)
        entry = SimpleNamespace(load=lambda: plugin)
        with patch.object(thermal, 'entry_points', return_value=[entry]):
            with self.assertRaisesRegex(RuntimeError, 'before finalization'):
                with thermal.thermal_session(self.args, self.model) as session:
                    session.run([sys.executable, '-c', 'raise SystemExit(1)'])
            with self.assertRaises(SystemExit):
                with thermal.thermal_session(self.args, self.model):
                    os.kill(os.getpid(), signal.SIGTERM)
        self.assertEqual(signal.getsignal(signal.SIGTERM), old)
        self.assertEqual(closed, [True, True])


if __name__ == '__main__':
    unittest.main()
