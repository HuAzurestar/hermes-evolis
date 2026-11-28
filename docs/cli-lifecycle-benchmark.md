# Measuring Evolis CLI lifecycle latency

Install the project's dependencies in an isolated Python 3.10+ environment and make `uv` and a compatible Hermes installation available. Compare two clean Git checkouts against the same Hermes build, Python, and filesystem:

```sh
python benchmarks/cli_lifecycle.py /path/to/baseline /path/to/candidate \
  --hermes-bin /path/to/Hermes/runtime/venv/bin \
  --temp-dir /path/to/disposable-scratch --samples 12 --profiles 6 > lifecycle.json
```

`--hermes-bin` takes a directory containing a real Hermes launcher. Omit it to test the normal `PATH` launcher. Some managed launchers bootstrap a full runtime in each new Hermes home; use the installed runtime's console script when measuring only lifecycle latency. State the launcher in any comparison. Keep the scratch directory outside the live Hermes root and create it before running.

The script installs each checkout as a package into a separate temporary directory. Each series uses a new Hermes home and named Profile; no model or gateway is used. It times first install, then installs the bundled `verify-only` Workflow outside the timed section before measuring repeat install, doctor, and uninstall. It compares the installed Workflow and synthetic Run/Evidence sentinel bytes after each of the last three commands. This checks storage retention, not an actual model-driven workflow run.

Report the median of uninstrumented wall-time samples. The separate `cProfile` passes record elapsed time and call counts for individual functions, including time spent waiting for child processes. Rows are cumulative and may overlap (for example, legacy root resolution inside Profile provisioning); don't sum them. A zero call count means that code path did not run. Compare percentages against the corresponding same-host baseline, not against a different machine or launcher.
