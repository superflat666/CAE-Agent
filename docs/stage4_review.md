# Stage 4 internal review — reference-point coupling and Windows acceptance

**Status: INTERNAL / live acceptance pending. Not the GitHub publication package.**

## Scope and decisions

The owner reports SolidWorks 2025, Abaqus 2020, and both MCP services already configured and operational. These versions are the live acceptance target, not versions independently verified in this environment. The owner authorizes the five complex geometries SC-006, SC-007, SC-009, SC-010 and SC-011 as personal generic cases, subject to review and redaction. The stage-3 archive remains unchanged.

## Implemented changes

- Strict `reference_force` simulation contract with `coupled_reference`, explicit coordinate or single planar extreme-face centroid, and explicit `distributing` or `kinematic` coupling. No direct moment load, mixed loads, uncoupled arbitrary point loads or force mesh studies.
- Deterministic Abaqus kernel creates a reference point, reads back coordinates, creates the selected surface and coupling, and applies the signed force vector. Reject shared vertices or overlapping fixed/load faces conservatively, reject ambiguous split extreme faces for centroid selection, and retain approval before submission. Evidence records RP coordinates and coupling mode. Full kinematic coupling may artificially stiffen the surface; distributing coupling permits relative deformation. These implementations use mocks for offline testing; API compatibility, physical behavior and results need real Abaqus 2020 verification. Off-surface RP introduces a lever arm; resultant force balance alone does not validate moment transfer.
- Three added acceptance case definitions: R01 face-centroid distributing, R02 face-centroid kinematic, R03 explicit offset reference point. Existing P01/F01–F04 cases retained. The sequential Windows driver uses three operator-exported STEP files, records operator-reported versions and STEP hashes, requires each approval, stops by default at the first failure, and emits summary and case evidence. It tests STEP-to-CAE only; the natural-language CAD-to-CAE browser path requires separate live testing.
- All twenty recipe geometries retained as publication candidates. Static review parsed 40 COM steps (18 imports each of json, win32com.client and pythoncom, 10 math); no matched absolute Windows path, UNC, URL or email string literal. This is limited screening, not security or publication clearance for evidence. Original 83 facts and 102 case definitions retained. Historical logs and evidence still require explicit public allowlist and redaction. No final public export or GitHub upload was performed.
- Updated English and Chinese READMEs, simulation contract, acceptance instructions, publication inventory/policy and changelog. UI changes are functional only; final visual redesign deferred.

## Verification

Linux, no commercial engineering software. Entire offline suite executed using eight workers and a 25-second limit per suite. **36 PASS / 44 suites, 8 dependency-blocked (missing `mcp` or `sse_starlette`), zero other failures.** New reference-point suite: seven unittest methods passed, including six mocked submission/refusal scenarios. All 106 files in `cases/` are byte-identical to stage 3 (102 case definitions, 222 turns). Parsed 130 Python files and 289 JSON files; both browser JS files passed `node --check`. No real Windows/COM/Abaqus execution was performed. Offline mocks cannot establish engineering accuracy or actual vendor API compatibility.

| Suite | Status |
|---|---|
| `agent/_step_bbox_selftest.py` | PASS |
| `agent/assess_selftest.py` | PASS |
| `agent/cad_features_selftest.py` | PASS |
| `agent/cad_stage_selftest.py` | PASS |
| `agent/configure_selftest.py` | PASS |
| `agent/context_view_selftest.py` | PASS |
| `agent/doctor_selftest.py` | PASS |
| `agent/failure_modes_selftest.py` | PASS |
| `agent/force_regions_selftest.py` | PASS |
| `agent/geometry_report_selftest.py` | PASS |
| `agent/harness_redteam.py` | DEPENDENCY_BLOCKED |
| `agent/knowledge_selftest.py` | PASS |
| `agent/mesh_levels_selftest.py` | PASS |
| `agent/mesh_quality_selftest.py` | PASS |
| `agent/mesh_study_selftest.py` | PASS |
| `agent/recipes_selftest.py` | PASS |
| `agent/reference_force_selftest.py` | PASS |
| `agent/run_qa_selftest.py` | PASS |
| `agent/selftest.py` | PASS |
| `agent/simulation_spec_selftest.py` | PASS |
| `agent/sw_incr_ordinal_selftest.py` | DEPENDENCY_BLOCKED |
| `agent/sw_incr_selftest.py` | DEPENDENCY_BLOCKED |
| `agent/sw_planner_selftest.py` | PASS |
| `agent/sw_rebuild_selftest.py` | PASS |
| `agent/sw_script_selftest.py` | PASS |
| `agent/sw_session_selftest.py` | PASS |
| `agent/workflow_selftest.py` | DEPENDENCY_BLOCKED |
| `runs/_solve_smoke.py` | PASS |
| `runs/batch/selftest_archive.py` | PASS |
| `runs/batch/selftest_batch.py` | PASS |
| `runs/batch/selftest_classify.py` | PASS |
| `runs/batch/selftest_env_needles.py` | DEPENDENCY_BLOCKED |
| `runs/batch/selftest_exc_text.py` | DEPENDENCY_BLOCKED |
| `runs/batch/selftest_exec_kind.py` | PASS |
| `runs/batch/selftest_reask_note.py` | PASS |
| `runs/batch/selftest_slow_notice.py` | DEPENDENCY_BLOCKED |
| `runs/batch/selftest_stale_evidence.py` | PASS |
| `runs/batch/selftest_trend.py` | PASS |
| `scripts/repro_check_selftest.py` | PASS |
| `scripts/run_windows_acceptance_selftest.py` | PASS |
| `scripts/validate_cae_benchmark_selftest.py` | PASS |
| `webui/confirmation_selftest.py` | PASS |
| `webui/local_security_selftest.py` | PASS |
| `webui/selftest_web.py` | DEPENDENCY_BLOCKED |

## Next steps and blockers

1. Run the target Windows environment doctor and offline suite with all dependencies installed; resolve blocked tests.
2. Export the three STEP geometries and execute the eight-case driver in `benchmarks/cae/README.md`, recording actual selections and RP behavior. Run browser end-to-end requests separately, including denied approvals. Return redacted `summary.json` and case evidence.
3. Verify stress/displacement accuracy against independent reference cases and, for offset force, moment equilibrium before claiming physical validation. Review any Abaqus 2020 API discrepancies.
4. After live verification, finish public evidence allowlist and redaction, dependency/installation verification, code organization and visual UI redesign. This archive contains private working evidence and must not be uploaded as-is.
