# SPDX-License-Identifier: Apache-2.0
"""Optional thermal launcher. The simulator and its children share no plugin libraries."""

import contextlib
from importlib.metadata import entry_points
import json
import math
import os
from pathlib import Path
import signal
import struct
import subprocess
import tempfile
import threading

PROTOCOL = {'name': 'gvsoc-power-hook', 'version': 1}
# Private pipes with ExternalThermalSimulator. Native byte order, no padding.
WINDOW = struct.Struct('=qq')  # elapsed ps, final
POWER = struct.Struct('=ddd')  # dynamic W, leakage W, measured temperature in Celsius


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _validate(response, phase, domains):
    if not isinstance(response, dict) or response.get('protocol') != PROTOCOL or \
            type(response['protocol']['version']) is not int or response.get('phase') != phase:
        raise ValueError(f'Invalid power hook protocol or phase for {phase}')
    if response.get('temperature_unit') != 'celsius':
        raise ValueError('Expected power hook temperature_unit=celsius')
    entries = response.get('temperatures')
    if not isinstance(entries, list) or (phase == 'init' and not entries):
        raise ValueError(f'Invalid temperatures for {phase}')

    updates = {}
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError('Expected a temperature object')
        path = item.get('path')
        if not isinstance(path, str) or not path.startswith('/') or '*' in path or \
                any(x in ('', '.', '..') for x in path.split('/')[1:]) or \
                any(ord(c) < 32 for c in path):
            raise ValueError(f'Expected an exact absolute component path, got {path!r}')
        if path in updates or (phase != 'init' and path not in domains):
            raise ValueError(f'Duplicate or undeclared thermal component {path}')
        value = item.get('temperature_c')
        if not _finite(value) or value <= -273.15:
            raise ValueError(f'Invalid temperature for {path}')
        if 'voltage_v' in item and (phase != 'init' or not _finite(item['voltage_v'])
                or item['voltage_v'] <= 0):
            raise ValueError(f'Invalid initial voltage for {path}')
        updates[path] = item

    if phase == 'init':
        for path in updates:
            parent = path.rpartition('/')[0]
            while parent:
                if parent in updates:
                    raise ValueError(f'Overlapping thermal components {parent} and {path}')
                parent = parent.rpartition('/')[0]
    return updates


@contextlib.contextmanager
def _handle_termination():
    """Give ExitStack and plugin owners a chance to reap children on SIGTERM."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(signum, frame):
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _terminate(process):
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def _read(channel, size):
    data = channel.read(size)
    if len(data) != size:
        raise RuntimeError('Simulator closed the thermal channel before finalization')
    return data


class HookSession:
    """Translate ordered power samples to the executable's versioned JSON exchange."""

    def __init__(self, args, work_dir, executable, config, period):
        self.work_dir = work_dir
        self.period = period
        self.timeout = args.power_hook_timeout if args.power_hook_timeout is not None else 180
        if not _finite(self.timeout) or self.timeout <= 0:
            raise ValueError('Power hook timeout must be positive and finite')
        self.executable = Path(executable).resolve(strict=True)
        self.config = Path(config).resolve(strict=True)
        if not os.access(self.executable, os.X_OK) or not self.executable.is_file():
            raise ValueError(f'Power hook is not executable: {self.executable}')
        if not self.config.is_file():
            raise ValueError(f'Missing power hook configuration: {self.config}')

        def output(value, name):
            path = Path(value) if value else work_dir / name
            if path.is_symlink():
                raise ValueError(f'Power hook output cannot be a symbolic link: {path}')
            return path.resolve()

        self.request = output(args.power_hook_request_file, 'power_hook_request.json')
        self.response = output(args.power_hook_response_file, 'power_hook_response.json')
        self.trace = output(args.power_hook_trace_file, 'power_hook_trace.jsonl')
        paths = [self.request, self.response, self.trace, self.config, self.executable]
        if len(set(paths)) != len(paths):
            raise ValueError('Power hook input and output paths must be distinct')
        self.domains = {}
        self.now = 0

    def exchange(self, phase, duration=0, samples=b''):
        end = self.now + duration
        components = []
        if duration:
            for path, (dynamic, leakage, temperature) in zip(
                    self.domains, POWER.iter_unpack(samples), strict=True):
                if not math.isfinite(temperature) or temperature <= -273.15:
                    raise ValueError(f'Invalid measured temperature for {path}')
                if not math.isfinite(dynamic + leakage) or min(dynamic, leakage) * duration < -1e-9:
                    raise ValueError(f'Invalid energy delta for {path}')
                dynamic, leakage = max(dynamic, 0.0), max(leakage, 0.0)
                components.append(dict(path=path, scope='subtree', dynamic_w=dynamic,
                    leakage_w=leakage, total_w=dynamic + leakage,
                    temperature_c=temperature))
        message = dict(protocol=PROTOCOL, phase=phase, temperature_unit='celsius',
            window=dict(start_ps=self.now, end_ps=end), config_file=str(self.config),
            components=components)
        line = json.dumps(message, allow_nan=False, separators=(',', ':')) + '\n'
        with tempfile.NamedTemporaryFile(mode='w', dir=self.request.parent, delete=False) as f:
            try:
                f.write(line)
                f.flush()
                os.replace(f.name, self.request)
            finally:
                Path(f.name).unlink(missing_ok=True)
        with self.trace.open('w' if phase == 'init' else 'a') as trace:
            trace.write(line)
        self.response.unlink(missing_ok=True)
        command = [self.executable, '--phase', phase, '--request', self.request,
                   '--response', self.response, '--config', self.config]
        process = subprocess.Popen(command, cwd=self.work_dir, start_new_session=True)
        try:
            status = process.wait(timeout=self.timeout)
            if status:
                raise RuntimeError(f'Power hook {phase} exited with status {status} in {self.work_dir}')
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f'Power hook {phase} timed out in {self.work_dir}') from error
        finally:
            _terminate(process)
        try:
            updates = _validate(json.loads(self.response.read_text()), phase, self.domains)
        except (OSError, ValueError) as error:
            raise RuntimeError(f'Invalid {phase} response in {self.response}: {error}') from error
        if phase != 'final':
            self.domains.update(updates)
        self.now = end

    def run(self, command):
        # Close the child ends in the parent so an early simulator exit
        # produces EOF immediately, including on invalid component paths.
        fds = (self.child_samples.fileno(), self.child_feedback.fileno())
        child = subprocess.Popen(command, cwd=self.work_dir, pass_fds=fds, start_new_session=True)
        self.child_samples.close()
        self.child_feedback.close()
        try:
            temperatures = struct.Struct(f'={len(self.domains)}d')
            while True:
                duration, final = WINDOW.unpack(_read(self.samples, WINDOW.size))
                if final not in (0, 1) or not 0 <= duration <= self.period or \
                        (not final and duration != self.period):
                    raise RuntimeError(f'Invalid thermal sampling window of {duration} ps')
                samples = _read(self.samples, POWER.size * len(self.domains)) if duration else b''
                self.exchange('final' if final else 'update', duration, samples)
                values = (d['temperature_c'] for d in self.domains.values())
                self.feedback.write(temperatures.pack(*values))
                self.feedback.flush()
                if final:
                    break
            status = child.wait(timeout=self.timeout)
            if status:
                raise RuntimeError(f'Platform returned an error (exitcode: {status})')
        finally:
            _terminate(child)


def _models(component):
    if hasattr(component, 'connect_thermal_solver'):
        yield component
    for sub in component.components.values():
        yield from _models(sub)


@contextlib.contextmanager
def thermal_session(args, target):
    """Prepare a solver only for the run command, after target configuration."""
    work_dir = Path(args.work_dir).resolve()
    direct = args.power_hook_executable is not None
    if direct:
        if args.thermal is not None or args.thermal_config or args.thermal_interval_ps is not None:
            raise ValueError('Select a thermal plugin or a direct power hook, not both')
        if not args.power_hook_config:
            raise ValueError('--power-hook-executable requires --power-hook-config')
        period = args.power_hook_interval_ps
        plugin = contextlib.nullcontext((args.power_hook_executable, args.power_hook_config))
    else:
        if args.thermal in (None, 'off') or not args.thermal_config:
            raise ValueError('Thermal simulation needs --thermal=PLUGIN and --thermal-config=FILE')
        if any(k.startswith('power_hook_') and k != 'power_hook_timeout' and v is not None
               for k, v in vars(args).items()):
            raise ValueError('Direct hook options require --power-hook-executable')
        period = args.thermal_interval_ps
        plugins = list(entry_points(group='gvsoc.thermal', name=args.thermal))
        if len(plugins) != 1:
            raise ValueError(f'Expected one installed gvsoc.thermal plugin named {args.thermal!r}, '
                             f'found {len(plugins)}')

    period = 100_000_000 if period is None else period
    if type(period) is not int or not 0 < period < 2**63:
        raise ValueError('Thermal interval must be a positive signed 64-bit integer in ps')
    models = list(_models(target))
    if len(models) != 1:
        raise ValueError(f'Target needs one ThermalModel, found {len(models)}')
    if not direct:
        plugin = plugins[0].load()(config=Path(args.thermal_config).resolve(strict=True),
                                   work_dir=work_dir, interval_ps=period, target=target)
    with _handle_termination(), plugin as (executable, config):
        session = HookSession(args, work_dir, executable, config, period)
        session.exchange('init')
        with contextlib.ExitStack() as stack:
            def pipe():
                read_fd, write_fd = os.pipe()
                return (stack.enter_context(os.fdopen(read_fd, 'rb')),
                        stack.enter_context(os.fdopen(write_fd, 'wb')))

            session.samples, session.child_samples = pipe()
            session.child_feedback, session.feedback = pipe()
            models[0].connect_thermal_solver(session.child_samples.fileno(),
                session.child_feedback.fileno(), period, session.domains.values())
            yield session
