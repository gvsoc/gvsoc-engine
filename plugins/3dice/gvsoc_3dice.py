# SPDX-License-Identifier: Apache-2.0
"""Entry point and executable hook for a run-local 3D-ICE solver."""
import argparse
from contextlib import contextmanager
import csv
import json
import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time


def _regions(mapping, names):
    if not isinstance(mapping, dict) or not mapping or len(set(names)) != len(names):
        raise ValueError('Expected a mapping and unique die.element names')
    if mapping.keys() != set(names):
        raise ValueError(f'Floorplan and mapping differ: {sorted(mapping.keys() ^ set(names))}')
    paths = set()
    for key, region in mapping.items():
        if not isinstance(region, dict):
            raise ValueError(f'Expected a region object for {key}')
        if region.keys() == {'power_w'}:
            power = region['power_w']
            if type(power) in (int, float) and math.isfinite(power) and power >= 0:
                continue
            raise ValueError(f'Invalid constant power for {key}')
        path = region.get('path')
        if region.keys() - {'path', 'voltage_v'} or not isinstance(path, str) or \
                not path.startswith('/') or path in paths:
            raise ValueError(f'Expected a unique GVSoC path for {key}')
        paths.add(path)
    if not paths:
        raise ValueError('Map at least one region to GVSoC')
    return [mapping[name] for name in names]


def _prepare(settings, directory, run, interval_ps, target):
    if settings == {'from_target': True}:
        prepare = getattr(target, 'prepare_3dice', None)
        if prepare is None:
            raise ValueError('This target does not provide prepare_3dice. Supply a stack and regions.')
        settings = prepare(work_dir=run, interval_ps=interval_ps)
        directory = run
    if not isinstance(settings, dict) or settings.keys() != {'stack', 'regions'}:
        raise ValueError('Expected stack and regions, or from_target=true')
    stack = (directory / settings['stack']).resolve(strict=True)
    # Relative floorplan references are resolved by the solver in its own cwd.
    if stack.parent != run:
        for floorplan in stack.parent.glob('*.flp'):
            (run / floorplan.name).symlink_to(floorplan)
    return stack, settings['regions']


@contextmanager
def session(*, config, work_dir, interval_ps, target):
    settings = json.loads(config.read_text())
    if not isinstance(settings, dict):
        raise ValueError('Expected a 3D-ICE configuration object')
    driver = settings.pop('driver', None)
    if driver is not None:
        driver = (config.parent / driver).resolve(strict=True)
    else:
        driver = shutil.which('gvsoc-3dice-driver')
    hook = shutil.which('gvsoc-3dice-hook')
    if not driver or not hook:
        raise ValueError('Install gvsoc-3dice and put gvsoc-3dice-driver on PATH')
    run = Path(tempfile.mkdtemp(prefix='3dice-', dir=work_dir))
    stack, mapping = _prepare(settings, config.parent, run, interval_ps, target)
    log = run / 'solver.log'
    info = run / 'regions.txt'
    with log.open('w') as output:
        solver = subprocess.Popen([driver, stack], cwd=run, stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 120
            while not info.exists():
                if solver.poll() is not None:
                    raise RuntimeError(f'3D-ICE failed to start, see {log}')
                if time.monotonic() >= deadline:
                    raise TimeoutError(f'3D-ICE startup timed out, see {log}')
                time.sleep(0.01)
            header, *names = info.read_text().splitlines()
            seconds, kelvin = map(float, header.split())
            if not math.isclose(seconds * 1e12, interval_ps, rel_tol=1e-12):
                raise ValueError(f'3D-ICE slot {seconds:g} s does not match {interval_ps} ps')
            hook_config = run / 'hook.json'
            hook_config.write_text(json.dumps(dict(
                regions=_regions(mapping, names), initial_c=kelvin - 273.15), allow_nan=False))
            yield Path(hook).resolve(), hook_config
            if solver.wait(timeout=10):
                raise RuntimeError(f'3D-ICE failed, see {log}')
        finally:
            if solver.poll() is None:
                solver.terminate()
                try:
                    solver.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    solver.kill()
                    solver.wait()
            (run / 'ice.sock').unlink(missing_ok=True)


def _exchange(request, config):
    regions = config['regions']
    phase = request['phase']
    if phase == 'init':
        return [dict(r, temperature_c=config['initial_c']) for r in regions if 'path' in r]

    samples = {c['path']: c['total_w'] for c in request['components']}
    command = 'F' if phase == 'final' else 'U'
    if not samples and phase == 'final':
        command = 'Q'
        powers = []
    else:
        powers = [samples[r['path']] if 'path' in r else r['power_w'] for r in regions]
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.connect('ice.sock')
        channel.sendall((command + ' '.join(map(str, powers)) + '\n').encode('ascii'))
        channel.shutdown(socket.SHUT_WR)
        with channel.makefile() as results:
            kelvin = [float(line) for line in results]
    if len(kelvin) != len(powers) or any(not math.isfinite(t) or t <= 0 for t in kelvin):
        raise RuntimeError('Invalid 3D-ICE response. Check solver.log')
    return [dict(path=r['path'], temperature_c=t - 273.15)
            for r, t in zip(regions, kelvin) if 'path' in r]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--phase', required=True, choices=['init', 'update', 'final'])
    for name in ('request', 'response', 'config'):
        parser.add_argument('--' + name, required=True, type=Path)
    args = parser.parse_args()
    request = json.loads(args.request.read_text())
    config = json.loads(args.config.read_text())
    response = args.response.absolute()
    if request['protocol'] != {'name': 'gvsoc-power-hook', 'version': 1} or \
            request['phase'] != args.phase or request['temperature_unit'] != 'celsius':
        raise ValueError('Expected the GVSoC v1 power hook protocol in Celsius')
    # Keep the Unix socket address short even under deeply nested work directories.
    # This executable runs in its own process, never in the launcher.
    os.chdir(args.config.absolute().parent)
    updates = _exchange(request, config)
    with open('temperatures.csv', 'a', newline='') as history:
        writer = csv.writer(history)
        if args.phase == 'init':
            writer.writerow(['phase', 'start_ps', 'end_ps', 'component_path', 'temperature_c'])
        window = request['window']
        for item in updates:
            writer.writerow([args.phase, window['start_ps'], window['end_ps'],
                             item['path'], item['temperature_c']])
    response.write_text(json.dumps(dict(protocol=request['protocol'], phase=args.phase,
                                        temperature_unit='celsius', temperatures=updates),
                                   allow_nan=False))
