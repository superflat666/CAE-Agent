# CAE Agent

**Natural-language-driven SolidWorks modeling and Abaqus finite element analysis.**

English | [简体中文](README_zh.md)

> **v1.0.0 — local research preview.** Stage 6 Windows integration acceptance is complete: F01 ran end to end on the real machine (one solid, 6917 C3D10 elements, handover gate `backend=occt`, terminal event `sw.solve.done`, 45 offline suites with 0 failing). The web workspace uses a refined Claude-style stylesheet. Historical run artifacts are not distributed; see [CHANGELOG.md](CHANGELOG.md) for the exact scope. Real-machine acceptance numbers were measured on one Windows 10 machine with SolidWorks 2025 and Abaqus 2020 — they are not a certification of other geometries.

CAE Agent connects a large language model to licensed desktop engineering software through MCP. The agent plans CAD operations, asks the operator for approval, executes incremental or full-replay modeling, validates geometry, exports STEP, proposes an analysis specification, and separately requests approval before running Abaqus.

## Architecture

```mermaid
flowchart TD
    U[User request] --> P[Knowledge-guided CAD planner]
    P --> C{Approve CAD operations?}
    C -->|Yes| SW[SolidWorks MCP / COM]
    C -->|No| X[Stop without building]
    SW --> V[Source geometry and staged STEP export]
    V --> OC[Independent OCCT validation and publication]
    OC -->|Solve enabled| S[Extract and validate simulation specification]
    S --> A{Approve analysis specification?}
    A -->|Yes| AB[Abaqus MCP: import, mesh, prepare regions]
    AB --> Q{Approve actual selections?}
    Q -->|Yes| J[Submit job]
    Q -->|No| D
    A -->|No| D[Keep CAD result]
    J --> O[ODB extraction and numerical checks]
    O --> R[Results and local evidence]
```

Key capabilities include knowledge-guided planning, multi-turn CAD sessions, incremental modeling with full-replay fallback, explicit operator approval, volume/bounding-box/solid-count checks, STEP transfer, automated linear static pressure and experimental force analysis, and optional mesh refinement studies. These checks provide engineering evidence, not certification of design adequacy.

## Requirements

- Windows 10/11, licensed SolidWorks (historical development: 2025), and licensed Abaqus/CAE (historical development: 2020).
- Host Python 3.10+ and the dependencies in `requirements.txt`. For CAD export, install the independent OCCT verifier using 64-bit CPython 3.13 (`requirements-step.txt`).
- An OpenAI-compatible LLM endpoint with tool calling support; model compatibility and output quality vary.
- Separate, locally installed MCP servers: [SolidWorks MCP](https://github.com/alisamsam/solidworks-mcp) and [CAE-Agent-Hub](https://github.com/Cai-aa/CAE-Agent-Hub) (Abaqus 2020 MCP). Follow each upstream installation guide. In Abaqus/CAE, start its socket bridge (`Plug-ins > Abaqus MCP > Start Socket Bridge`).

Use ASCII-only local working paths for the Abaqus bridge. For detailed setup, including both MCP environments and configuration precedence, see [the Chinese guide](README_zh.md).

## Quick start

Run these commands in Windows Command Prompt from the repository root:

```bat
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
setup-step.cmd
.venv\Scripts\python configure.py
.venv\Scripts\python runs\doctor.py
start.cmd --trusted-local
```

`setup-step.cmd` installs pinned `cadquery-ocp` and dependencies into `.venv-step` only. If `py -3.13` is unavailable, pass the full path to an existing 64-bit Python 3.13 executable to the script. Alternatively set `CAE_AGENT_STEP_PY` to an already prepared independent interpreter; it takes precedence over `.venv-step`, then the host interpreter. Do not change the MCP or Abaqus kernel environments. Doctor probes native OCCT imports; missing/failed validation blocks CAD handover, never silently bypasses it.

**Security warning:** `--trusted-local` enables generated Python/COM execution with your local account privileges. The server defaults to denying CAD/CAE start requests without this launch flag. Use a dedicated non-administrator environment with trusted inputs and endpoints. Review generated operations and never expose the server to a network or untrusted clients. This is not a sandbox. See [SECURITY.md](SECURITY.md).

Open the loopback URL printed by the launcher (default `http://127.0.0.1:8756`). Create a session and approve the CAD plan. The solve switch is off by default. Enable it in model settings to request analysis after successful geometry export. A second approval card displays the actual proposed simulation specification, including defaults, before Abaqus preparation. A further card displays actual selected entities before job submission (each pressure-study level is confirmed separately).

### Example request (F01 reproduction)

```text
Build a 40 × 20 × 10 mm rectangular solid. Use generic aluminum.
Fully fix the global xmin face and apply uniform compressive pressure of 2 MPa
on the opposite xmax face. Use a 2 mm mesh seed and C3D10 elements.
```

The accepted Stage 6 F01 run used the same block with a different load case: generic steel, `xmin` fully fixed, a -100 N force in Y at the vertex (40, 20, 10) mm, 2 mm seed, C3D10. It produced one body, a 15 999-byte STEP (`sha256 3bee9287a398a77508817d30873bd2adf75e460f08c6c185186aad795912341b`), 6917 elements, maximum displacement 0.00551 mm and a reaction error of 0.00019 %. **A concentrated force on a vertex is a stress singularity: the reported peak von Mises (237.8 MPa) is mesh-dependent and is not a strength conclusion.** The request above is a reproducibility example, not a measured result.

Chinese input is also supported; the existing planner and UI primarily use Chinese.

## Simulation scope

| Item | Current implementation |
| --- | --- |
| Analysis | Linear elastic static, one solid part |
| Units | N, mm, MPa, tonne |
| Material | Generic steel/aluminum illustrative presets or explicit isotropic E, nu, density |
| Constraint | Encastre on axis extreme face(s); for force cases, one face located by explicit interior point, optionally with a local radius check |
| Load | Uniform positive compressive pressure on the opposite planar extreme face; experimental concentrated force at one existing vertex uniform general traction specified by total global force vector, or reference-point force at explicit coordinates via distributing/kinematic coupling |
| Mesh | Automatic or explicit seed (minimum 0.5 mm), C3D4 / C3D10 / C3D8R / C3D20R |
| Refinement | Optional pressure-only multi-density study; force studies refused pending live validation |
| Unsupported | Automatic face-centroid reference points, pressure on curved or arbitrary faces, automatic whole-hole identification, uncoupled arbitrary interior point loads, multiple simultaneous loads, moments, gravity, contact, assemblies, nonlinear/dynamic/thermal cases |

The historic default is generic steel, zmin fixed, zmax loaded at 10 MPa. The web path must display any inferred or omitted values before approval. The operator reported real-kernel acceptance for the specific pressure, vertex force, planar/curved traction and explicit-coordinate distributing-coupling benchmarks; this does not certify arbitrary geometries or all coupling modes. Automatic face-centroid reference points are refused. Incremental feature deletion may safely fall back to full replay. One pressure end-to-end attempt failed specification extraction and did not submit a job. Local curvature does not prove a cylindrical feature or distinguish inner/outer walls. See [CAE benchmark and Windows instructions](benchmarks/cae/README.md). See [simulation contract](docs/simulation_contract.md) for exact data fields, units, limitations, and acceptance cases.

## Verified CAD/CAE handover

The interactive full-replay, incremental and legacy recipe paths export a fresh, uniquely named STEP. The Agent invokes a bounded independent OCCT worker that reads the exact hashed bytes, transfers the STEP roots into millimetre B-rep geometry, validates the shape and requires exactly one solid. It compares volume (0.5%), bounding box (0.6 mm), surface area (0.5%) and centroid (0.6 mm) with the SolidWorks source. The original CAD document is checked again before native save. A mismatch, worker failure, changed digest or missing evidence blocks publication and downstream analysis. Both staged and canonical STEP hashes are checked before interactive solving; the Abaqus import checks cell count, volume and bounding box before meshing. Previous verified STEP is preserved on failure but must not be used as the failed turn's result. Native files are backed up before replacement, not committed atomically with STEP. Aggregate measurements do not prove arbitrary geometric/topological equivalence.

Document identity is checked against a live, unique title/path key in the open-document inventory. The `ActiveDoc` property is read without invoking its returned COM proxy. Activation must be corroborated by the actual active document. The independent verifier opens no SolidWorks documents; source identity, inventory and measurements are checked before native save. Ambiguity blocks export. These checks assume the user does not concurrently rename, close or replace documents during an approved operation. See [stage-4.3 review](docs/stage4_3_review.md).

An approved CAD gate is never automatically revised from the measured volume. Explicit user revisions can initiate a new plan. Cross-session references such as “same as G01” require explicit geometry in the request; the agent does not currently resolve arbitrary prior-session aliases. See [stage-4.1 review](docs/stage4_1_review.md).

## Verification

```bat
python runs\_all_suites.py
python agent\step_handover_selftest.py
python agent\simulation_spec_selftest.py
python agent\force_regions_selftest.py
python agent\reference_force_selftest.py
python scripts\run_windows_acceptance_selftest.py
python scripts\validate_cae_benchmark_selftest.py
python webui\confirmation_selftest.py
python runs\_solve_smoke.py
```

The offline suites test planning contracts, validation, geometry logic, numerical helpers and simulated interfaces; they do not launch licensed engineering applications. The workflow is configured in `.github/workflows/offline-suites.yml`. Real application tests need a configured Windows machine. The historical regression corpus contains 102 CAD case definitions (222 turns); no new success-rate claim is made here. See [stage-4 review](docs/stage4_review.md) for current verification status. Eight CAE acceptance cases are definitions, not measured results.

## Repository layout

| Path | Purpose |
| --- | --- |
| `agent/` | Planning, execution, sessions, simulation specification, solver and validation |
| `webui/` | Local Starlette/SSE backend and browser client |
| `knowledge/` | Domain facts, capability notes and operation recipes (working copy) |
| `cases/` | CAD regression case definitions |
| `benchmarks/cae/` | Proposed real-kernel acceptance cases and instructions |
| `runs/` | Offline test entry points, diagnostics and the fixtures the suites load |
| `scripts/` | Capability and reproducibility utilities |
| `docs/` | Simulation contract, security/release review and publication policy |

## Limitations and release status

- Generated scripts are not isolated. Approval and validation reduce mistakes but do not establish a security boundary.
- An LLM can misinterpret a request. Review the CAD operations and simulation specification independently; unsupported or ambiguous extracted specifications are refused, but extraction is not guaranteed to detect every unsupported request.
- Volume and bounding-box agreement do not uniquely determine geometry. Reaction balance does not independently prove correct load location or physical model validity. Mesh seed, element shape and result convergence require engineering judgment.
- Commercial applications, exact bridge versions, fresh-machine installation, and the new workflow have not been revalidated in the current Linux review environment.
- Historical real-machine run directories and their solver products are not part of this package. Fact and capability citations that pointed at them read `historical_unreleased`; the conclusion and the numbers stay in the text, the original artifact is not distributed. See [publication policy](docs/publication_policy.md).

## License and acknowledgments

The project is licensed under [MIT](LICENSE). The independent MCP servers retain their respective licenses and attribution; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). SolidWorks and Abaqus are proprietary applications and are not distributed by this project.
