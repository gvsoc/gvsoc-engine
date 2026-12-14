# Optional 3D-ICE plugin for GVSoC

This package registers `3dice` in the `gvsoc.thermal` group. It runs EPFL's
3D-ICE library in a separate process. The normal engine build never compiles
the driver, imports the adapter or links a solver library.

## Install

Use a POSIX host with Python 3.10 or newer and the Python environment used
by `gvrun`. Build [EPFL 3D-ICE 4.0](https://github.com/esl-epfl/3d-ice/tree/4.0)
separately, following its installation and citation guidance. The driver
uses that release's headers, static library and SuperLU_MT build. Set
`ICE_ROOT` to its build tree. From the top-level GVSoC checkout run

```sh
export PLUGIN="$PWD/engine/plugins/3dice"
make -C "$PLUGIN" ICE_ROOT="$ICE_ROOT"
python -m pip install "$PLUGIN"
export PATH="$PLUGIN:$PATH"
cd "$PLUGIN"
python -m unittest discover -s tests
```

The three solver tests require both executables on `PATH`. The driver
can also be selected with a `"driver"` path in the JSON configuration.
Relative paths are resolved from the configuration file.

## Run the two-memory example

The [example files](examples/two-memory) describe an active memory and
an idle memory. The target is in `gvsoc-core`. It needs no chip SDK or
application binary. With the engine and core changes installed, start
at the top-level GVSoC checkout and run

```sh
source sourceme.sh
export GVSOC_CORE="$PWD/core"
cd "$GVSOC_CORE/tests/power/thermal"
make build CASE=heating
gvrun --target-dir="$PWD" --target=test:case=heating --work-dir=work/ice \
    --thermal=3dice --thermal-config="$PLUGIN/examples/two-memory/config.json" \
    --thermal-interval-ps=1000000 run
```

The first temperature update should be higher for `/mem0` than for `/mem1`.
Inspect `work/ice/3dice-*/temperatures.csv` for results in Celsius and
`work/ice/power_hook_trace.jsonl` for the matching power samples in watts.
Use a separate working directory per run. Omit `--thermal` and its options
to run without the plugin.

## Connect another target

Add one `ThermalModel` and power sources to the target as described in the
[launcher manual](../../docs/user_manual/thermal.rst). Provide a transient
stack, its floorplan files and a mapping. A minimal configuration looks
like this.

```json
{
  "stack": "memory.stk",
  "regions": {
    "LOGIC.active": {"path": "/mem0"},
    "LOGIC.idle": {"path": "/mem1"}
  }
}
```

- Match every `die.element` from the stack and floorplan by name. Map a
  region to one absolute GVSoC subtree path, optionally with `voltage_v`
  for initialization. Use `{"power_w": 0.0}` for an unmapped passive region
  or a nonnegative constant for a fixed heat source. At least one region
  must be sampled. Paths must be unique and disjoint.
- Keep relative `.flp` files beside the stack and reference them by file
  name. Omit embedded power traces. The driver uses the stack's initial
  temperature, injects power for each slot and returns the mean temperature
  of each mapped element. The stack's slot duration in seconds must match
  `--thermal-interval-ps` and contain a whole number of steps.
- A board with a generated layout can instead supply
  `{"from_target": true}`. The plugin calls
  `target.prepare_3dice(work_dir=..., interval_ps=...)` once. The method
  writes the input files to that private run directory and returns the
  same `stack` and `regions` dictionary shown above. Explicit configurations
  work without this method.

The native driver maintains thermal state across hook calls on a private
Unix socket. The launcher waits for each update before resuming simulation.
A final window of zero duration closes the driver immediately. A nonempty
final window uses the measured average power for a full solver slot, so
the last CSV row for a partial window is a projection to the slot boundary.
GVSoC has already stopped and does not apply that projection.
