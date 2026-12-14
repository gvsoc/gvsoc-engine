External thermal simulation
===========================

An external solver can exchange temperatures and power with a running
standalone GVSoC simulation on a POSIX host. The launcher discovers a solver
only when selected. Omitting ``--thermal`` or specifying ``--thermal=off``
preserves the target's normal power settings and built-in thermal behavior.
No solver installation is needed for these runs.

Selecting a plugin
------------------

Install the plugin in the Python environment used by ``gvrun``. Use a
separate work directory for each concurrent simulation.

.. code-block:: bash

   gvrun --target="$TARGET" --work-dir=work/coupled \
       --thermal="$PLUGIN" --thermal-config="$CONFIG" \
       --thermal-interval-ps=100000000 run

The ``gvsoc`` compatibility launcher accepts the same options and
``--binary="$ELF"``. The configuration file belongs to the plugin. The
interval is a positive integer in picoseconds and defaults to 100 µs.
Both external modes enable ``--power`` automatically. The built-in RC model
and the external solver share the same sampling event. A selected solver
supplies the complete list of sync points and replaces RC feedback for
that run. GUI, control-script, emulation and RTL runs are unsupported.

Optional 3D-ICE package
-----------------------

The engine source tree contains a separately installed example in
``plugins/3dice``. Its README describes how to build the standalone driver
against EPFL 3D-ICE 4.0 and run a two-memory test. Set ``--thermal=3dice``
and supply a stack and domain mapping through ``--thermal-config``.
A target can also generate these inputs from its configured hardware.
The adapter and solver are optional for both the engine and the models.

Target support
--------------

Place exactly one ``thermal.thermal_model.ThermalModel`` on the platform.
For example, inside a board constructor with a clock domain named ``clock``
use the following code.

.. code-block:: python

   from thermal.thermal_model import ThermalModel

   thermal = ThermalModel(self, 'thermal')
   clock.o_CLOCK(thermal.i_CLOCK())

Without configured sync points the component schedules no events. It can
also use the existing thermal YAML file and the built-in RC solver with
``--power``. A useful external model needs power sources under the selected
component paths. Temperature-dependent tables are required for leakage to
change with temperature.

Writing a plugin
----------------

Register a Python entry point in the group ``gvsoc.thermal`` using the
solver name. For example, a package can declare the following entry.

.. code-block:: toml

   [project.entry-points."gvsoc.thermal"]
   example = "my_solver:session"

The entry point is a context manager factory called with keyword arguments
``config`` and ``work_dir`` (absolute ``pathlib.Path`` objects), ``interval_ps``
and ``target`` (the configured board). Start the solver, wait for readiness
with a timeout, and yield a pair of absolute paths to an executable and
its configuration. Reap the solver in a ``finally`` block, including after a
failed initialization or interrupted run. GVSoC owns the simulator process
and the individual hook calls. A plugin must not launch another simulation.

Direct executable mode
----------------------

Callers that already manage the solver can bypass Python discovery.

.. code-block:: bash

   gvrun --target="$TARGET" --work-dir=work/direct \
       --power-hook-executable="$HOOK" --power-hook-config="$HOOK_CONFIG" \
       --power-hook-interval-ps=100000000 run

Optional ``--power-hook-request-file``, ``--power-hook-response-file`` and
``--power-hook-trace-file`` override ``power_hook_request.json``,
``power_hook_response.json`` and ``power_hook_trace.jsonl`` in the work
directory. Explicit paths resolve from the launch directory. Keep all
input and output paths distinct. Direct hook options and plugin options
are mutually exclusive. In either mode ``--power-hook-timeout`` limits
each hook call and simulator shutdown in host seconds (default 180).

Executable protocol
-------------------

GVSoC invokes the executable directly for each exchange, passing
``--phase PHASE --request FILE --response FILE --config FILE``. The request
is published atomically and appended to the JSON Lines trace. The previous
response is removed before invocation. Write a fresh JSON response and
exit with status zero. Missing or malformed responses, failed processes
and timeouts stop the run. Exchanges are never retried.

An initialization response can look like this.

.. code-block:: json

   {
     "protocol": {"name": "gvsoc-power-hook", "version": 1},
     "phase": "init",
     "temperature_unit": "celsius",
     "temperatures": [
       {"path": "/chip/mem", "temperature_c": 26.85, "voltage_v": 0.7}
     ]
   }

Every response must echo the protocol, phase and unit. At ``init`` the
request window is zero and ``components`` is empty. Return at least one
absolute, exact component path. Duplicate paths and overlapping subtrees
are errors. Voltages are optional, positive and accepted only at ``init``.
Temperatures must be finite and above absolute zero in degrees Celsius.

An example update request follows.

.. code-block:: json

   {
     "protocol": {"name": "gvsoc-power-hook", "version": 1},
     "phase": "update",
     "temperature_unit": "celsius",
     "config_file": "/work/hook.json",
     "window": {"start_ps": 0, "end_ps": 100000000},
     "components": [
       {"path": "/chip/mem", "scope": "subtree", "dynamic_w": 0.01,
        "leakage_w": 0.002, "total_w": 0.012, "temperature_c": 26.85}
     ]
   }

Each sample uses the change in cumulative energy in pJ divided by elapsed
ps. Power report captures do not reset these counters. The sample includes
events executed before the thermal event at the same timestamp. GVSoC
waits for a validated response before continuing. Entries omitted from
``temperatures`` keep their previous values. An empty list supports
recording without feedback.

On normal shutdown, ``final`` carries the actual remaining interval. If
the last update coincided with shutdown, the window is empty and
``components`` contains no samples. A response is still required. Final
temperatures are validated and never applied to the stopped platform.
