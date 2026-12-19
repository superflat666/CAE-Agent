<h1 align="center">CAE Agent</h1>

<p align="center">Build parts in <strong>SolidWorks</strong> and run <strong>Abaqus</strong> simulations from a natural language description.</p>

<p align="center">
  <strong>English</strong> · <a href="README_zh.md">简体中文</a> &nbsp; · &nbsp;
  <a href="#quick-start">Quick start</a> · <a href="docs/simulation_contract.md">Simulation guide</a> · <a href="CHANGELOG.md">Changelog</a>
</p>

![Illustration of a plate with a through-hole transitioning from CAD geometry to a finite element mesh. The colors do not represent solver output.](docs/assets/cae-agent.webp)

CAE Agent connects a language model to SolidWorks and Abaqus through two local MCP servers. Refine a part over several turns, export it as STEP, or continue to a linear static analysis. The workflow pauses for your approval at three points — the CAD plan, the load case and the actual Abaqus selections.

## Example · Plate with a through-hole

Start a new task and leave **Solve** (求解) off.

> Create a 40 × 20 × 10 mm block with opposite corners at (0, 0, 0) and (40, 20, 10) mm. Cut a Ø8 mm through-hole parallel to Z, centered at X = 20 mm and Y = 10 mm.

**Expected geometry** · One solid, **7,497.35 mm³** (8,000 − π × 4² × 10). Check the hole location separately. An off-center hole can give the same volume.

## Quick start

Use Windows 10/11, Python 3.10+, 64-bit CPython 3.13 for STEP verification, and an OpenAI-compatible endpoint with tool calling. The [v1.0.0 integration run](CHANGELOG.md) used licensed copies of SolidWorks 2025 and Abaqus/CAE 2020 on Windows 10.

<details>
<summary><strong>1. Install the two MCP servers</strong></summary>

Clone [SolidWorks MCP](https://github.com/alisamsam/solidworks-mcp) and [CAE-Agent-Hub](https://github.com/Cai-aa/CAE-Agent-Hub) separately. Use ASCII-only working paths for Abaqus. Create a separate environment in each server directory.

**SolidWorks MCP** · Run these commands next to `solidworks_mcp_server.py`.

```bat
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

**Abaqus MCP** · Run these commands in [MCP/Abaqus（2020）](https://github.com/Cai-aa/CAE-Agent-Hub/tree/main/MCP/Abaqus（2020）).

```bat
py -m venv .venv
.venv\Scripts\python -m pip install -e .
```

Follow the upstream instructions to install the Abaqus plug-in. Before solving, select **Plug-ins → Abaqus MCP → Start Socket Bridge** in Abaqus/CAE.

</details>

**2. Configure CAE Agent in Windows Command Prompt**

```bat
git clone https://github.com/superflat666/CAE-Agent.git
cd CAE-Agent
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
setup-step.cmd
.venv\Scripts\python configure.py
```

Enter the endpoint URL, model, API key and both repository paths. The wizard saves them in `config.local.json`, which Git ignores. Keep this file private.

**3. Start the local workspace**

> [!WARNING]
> Read [SECURITY.md](SECURITY.md) first. Generated Python/COM scripts run with your account privileges **without a sandbox**. Use a dedicated non-administrator account, trusted inputs and a trusted endpoint. Keep the server on localhost. Without `--trusted-local`, the web interface blocks modeling and analysis.

```bat
start.cmd --trusted-local
```

Open the URL printed by the launcher (usually `http://127.0.0.1:8756`). The interface is primarily in Chinese. Select **新建任务** to start a new task.

<details>
<summary>Configuration and startup checks</summary>

- `setup-step.cmd` installs OCCT in `.venv-step`. If `py -3.13` is unavailable, pass the full path to a 64-bit Python 3.13 executable. To reuse a prepared environment, point `CAE_AGENT_STEP_PY` to its interpreter. STEP export requires a working verifier.
- For model settings, saved UI values take precedence over environment variables, then `config.local.json`, then built-in defaults.
- `start.cmd` runs diagnostics automatically. Run the first command below to repeat them offline. The second sends a test request to your model endpoint.

```bat
.venv\Scripts\python runs\doctor.py
.venv\Scripts\python configure.py --check --test
```

</details>

## From CAD to analysis

Enable **设置 → 求解** before sending a request that includes loads and constraints. You can cancel analysis and keep the CAD model.

| Review | What to check | After approval |
| --- | --- | --- |
| CAD plan | Dimensions, feature order and generated code | SolidWorks builds the part. OCCT independently checks the STEP file. |
| Analysis settings | Material, units, constraints, loads, mesh and inferred defaults | Abaqus imports the STEP file, checks the geometry, meshes the part and selects regions. |
| Selected entities | Actual faces, vertices or coupled regions in Abaqus | Abaqus runs the job. CAE Agent reads the ODB and checks element types, mesh volume and reaction balance. |

For edits, the [SolidWorks executor](agent/sw_incr.py) applies only the changed steps when possible and can replay the full plan if an update fails. The language model extracts [analysis parameters](agent/simulation_spec.py) as JSON. The [solver](agent/solve_stage.py) uses them to prepare the Abaqus job.

The [STEP verifier](agent/step_handover.py) requires one valid solid. It compares volume and surface area with SolidWorks to within **0.5%**, and bounding box and centroid coordinates to within **0.6 mm**. A failed check stops the transfer.

### F01 · Cantilever under a point load

Start a **new task**. Select **四面体10** (`C3D10`) and leave **收敛曲线** off.

> Create a solid block of generic steel spanning X = 0–40, Y = 0–20 and Z = 0–10 mm. Fully fix the X = 0 face. Apply a 100 N force in the global −Y direction at vertex (40, 20, 10) mm. Use a 2 mm mesh seed and C3D10 elements for a single linear static analysis.

| [Recorded Windows run](CHANGELOG.md) | Mesh | Maximum displacement | Reaction force error |
| --- | --- | --- | --- |
| F01 | 6,917 C3D10 elements | 0.00551 mm | 0.00019% |

The point load creates a stress singularity at the vertex. The peak stress varies with mesh size, so it cannot be used to assess strength. The [release](docs/publication_policy.md) excludes the original solver files.

## Analysis scope

- **Model** · One isotropic, linear elastic solid. Units are N, mm, MPa and tonne. Use the example steel or aluminum presets, or specify elastic modulus, Poisson’s ratio and density.
- **Loads** · Fix one axis-aligned end face and apply uniform compressive pressure to the opposite face. Experimental options include a vertex force, a total force distributed over a face and a force at an explicitly located reference point coupled to a face.
- **Mesh** · Automatic sizing or a seed of at least 0.5 mm. Supported elements are `C3D4`, `C3D10`, `C3D8R` and `C3D20R`. Mesh refinement studies support pressure only.
- **Excluded** · Assemblies, contact, simultaneous loads, curved-face pressure, automatic hole-wall selection, moments, gravity, nonlinear, dynamic and thermal analyses.

See the [simulation specification](docs/simulation_contract.md) for selection rules and defaults. Verify load placement and mesh convergence independently.

## Tests

Run the [offline suites](.github/workflows/offline-suites.yml) without starting SolidWorks, Abaqus or a model endpoint.

```bat
.venv\Scripts\python runs\_all_suites.py
```

[102 CAD cases · 222 turns](cases/) · [8 CAE benchmarks with Windows instructions](benchmarks/cae/README.md)

[MIT License](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md) · SolidWorks and Abaqus require separate licenses.
