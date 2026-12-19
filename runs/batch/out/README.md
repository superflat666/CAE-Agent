# runs/batch/out

This directory is where `runs/batch/run_cases.py` writes corpus runs.
It ships with ONE synthetic fixture and no measured runs:

- `00000000_000000_fixture/` -- hand-written, marked `_note` inside
  `results.json`. It exists because `runs/batch/selftest_trend.py`
  asserts a parseable `results.json` is found under `out/`; using a
  real historical run would ship a private session id and machine path.

The numbers in the fixture are illustrative, not measurements.

