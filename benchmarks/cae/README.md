# Proposed CAE acceptance benchmarks

These are **test definitions, not measured results**. The existing CAD corpus is unchanged (102 cases, 222 turns). This suite tests the new CAD-to-CAE boundary with geometry and signed equilibrium references calculated independently of the solver. It does not establish stress or displacement accuracy or production certification.

Use a licensed Windows machine, a configured local MCP bridge, ASCII-only paths, no production files, and the same source revision throughout. Record SolidWorks, Abaqus and MCP versions and export the test geometry in mm. In SolidWorks use the natural-language browser path to build the box, perforated box and cylinder, and check the actual dimensions and origin. Save their STEP paths. Do not use a centered box when the definition requires x=0..40.

```bat
.venv\Scripts\python scripts\validate_cae_benchmark.py --list
.venv\Scripts\python scripts\validate_cae_benchmark.py --trusted-local --case P01 --step <step-dir>\box.step --out benchmarks\local-results\P01
.venv\Scripts\python scripts\validate_cae_benchmark.py --trusted-local --case F01 --step <step-dir>\box.step --out benchmarks\local-results\F01
.venv\Scripts\python scripts\validate_cae_benchmark.py --trusted-local --case F02 --step <step-dir>\box.step --out benchmarks\local-results\F02
.venv\Scripts\python scripts\validate_cae_benchmark.py --trusted-local --case F03 --step <step-dir>\hole.step --out benchmarks\local-results\F03
.venv\Scripts\python scripts\validate_cae_benchmark.py --trusted-local --case F04 --step <step-dir>\cylinder.step --out benchmarks\local-results\F04
```

Each run requires typing `APPROVE`, then reviewing actual imported geometry and selection in Abaqus and typing `SUBMIT`. Use a fresh output directory for each rerun. A point on a face edge or a STEP seam must be refused; record the refusal, and use a different explicitly specified interior point only in a separately versioned case. Inspect the face/vertex indices in the indicated Abaqus model, not merely the proposed region. Output `acceptance.json` includes solver evidence and an independent 2% signed reaction check. The solver has a separate 0.5% vector balance gate for force loads. The geometry check uses 0.1 mm bbox and 0.5% volume tolerances; these are benchmark tolerances, not design specifications. No Abaqus job should be submitted after rejecting selection.

Also validate the full browser path, with solve enabled and mesh study disabled for force cases. Example F02: “建立 x=0 至 40、y=0 至 20、z=0 至 10 mm 的长方体。采用通用铝，xmin 面完全固定，在面内点 (40,10,5) mm 对应的整张面上施加沿全局 +X 的均布合力 400 N，网格 2 mm，C3D10，单档。” Verify that extracted values, approved geometry, actual selections and ODB agree. Repeat P01, F01, F03 and F04 with their explicit requests. Test cancel at both CAE cards, stale token, wrong vertex, wrong radius, and ambiguous force direction. Keep logs local; share only selected/redacted `acceptance.json` and screenshots after checking paths and contents. No physical results are claimed until these tests run.

## Stage 4 unified Windows acceptance

With the existing two MCP services configured, use a separate local test workspace. Verify the target SolidWorks 2025 and Abaqus 2020 installations and start the Abaqus socket bridge. Export the three STEP geometries described above from SolidWorks. Do not overwrite production files. Run the environment doctor and the offline suites first. The following command runs all eight independent STEP-to-solver cases in sequence (including R01 distributing, R02 kinematic and R03 explicit offset RP):

```bat
.venv\Scripts\python scripts\run_windows_acceptance.py --trusted-local --solidworks-version 2025 --abaqus-version 2020 --cad-mcp-version unknown --abaqus-mcp-version unknown --box <step-dir>\box.step --hole <step-dir>\hole.step --cylinder <step-dir>\cylinder.step --out benchmarks\local-results\stage4
```

Replace `unknown` with the installed MCP revision if known. Use a fresh output directory. Each case still requires `APPROVE` and `SUBMIT`. The batch stops at the first unsuccessful case by default. It writes `summary.json` and per-case `acceptance.json`; versions are operator-reported, not detected. This driver tests the CAE stage without an LLM. Separately exercise the browser with a natural-language CAD request for each load path; cancel at each approval and inspect the coupled region, RP and ODB. No live acceptance is claimed until both paths have been checked. Return the summary and redacted per-case evidence for diagnosis.
