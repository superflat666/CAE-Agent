# Stage 3 internal review — force loads, actual regions, publication screening

**Release status: INTERNAL / live Windows acceptance pending. Do not upload this archive to GitHub.**

## Implemented and reviewed

- Stage 2 is the baseline; original archives remain unchanged. Existing CAD cases and test assertions are unchanged.
- Pressure remains the opposite-plane linear static path. Explicit force specification supports a single existing geometric vertex (concentrated force) or uniform general traction using a total signed global force vector. The deterministic kernel computes force norm divided by selected geometric area. It does not generate Abaqus code from LLM output.
- Face regions can be global extreme faces, an explicitly supplied interior point, or a point and expected cylindrical radius. Reject points near edges/seams, missing vertices, overlaps and incompatible local curvature. The local curvature check is not a proof of full cylindrical geometry or hole-versus-outer-wall classification. Split wall faces are not expanded automatically. Arbitrary interior point loads, curved pressure, mixed loads and force mesh studies are unsupported. Curved mesh/geometry area error may cause balance refusal.
- Browser path has separate CAD approval, proposed simulation approval, and actual Abaqus selection approval before each submission. The latter shows imported bounding box, volume, selected indices and available area/point metadata. It is a text-based preview; no 3D highlighting has been implemented. Denying selection stops the job and later pressure refinement levels. Trusted regression auto-approval is not the normal browser path.
- Signed three-component RF balance (0.5% relative tolerance) is used for force and current pressure vector evidence. Legacy pressure scalar compatibility is retained for noninteractive older evidence. It is a necessary equilibrium check, not proof of load placement, moment balance or design strength. Force reports omit unrelated legacy plane metrics. Peak stresses at point loads/clamps can be singular.
- `knowledge/failure_rules.json`: seven generalized rules extracted from 605 historical error rows (overlapping regex matches, not root-cause labels). Removed the raw failure and 59 run rows from the new working knowledge directory; reset the index. Local runtime histories are ignored. Original raw records remain in the private stage-2 archive. The rules enter the planning prompt; all 261 script selftest checks pass. No claim of unchanged real LLM behavior without live tests.
- All 102 CAD case files and metadata (222 turns) are byte-identical to stage 2. Added five proposed CAE acceptance cases, independent geometry/resultant references and an interactive Windows STEP-to-CAE driver. These are definitions, not physical results. The full CAD-to-CAE browser chain requires separate live checks.
- `docs/knowledge_screening.json` inventories 83 facts and 20 successful recipes. Fifteen recipes are generic candidates, five complex examples need explicit clearance. No obvious file/network execution pattern was found by the limited recipe scan, which is not a security proof. Remaining original facts/recipes and historical artifacts stay in the private working tree until final public evidence allowlisting. Some historical claims are version-specific and must be narrowed and backed by evidence. No GitHub upload performed.
- Both READMEs, contract, publication policy and changelog were updated. The UI has functional selection cards and force-result display changes; final visual redesign is deferred until interface stability.

## Verification (Linux, no commercial software)

The whole offline suite was executed with the active Python, 8 workers, and a 25 s limit per entry. It produced **34 PASS / 42 suites, 8 dependency-blocked**; no other suite failed. The 8 suites stop with missing `mcp`, including tests requiring import of the Web/Agent modules. This is not a claim of full test pass. The affected pressure/spec/force suites were rerun after the final selection-preview metadata change: 189/189 smoke checks, 10/10 specification unittest methods, 10/10 new force-region unittest methods. The new benchmark test passed (one unittest with five case subtests). These tests use mocks, not installed Abaqus APIs. Python source syntax, JSON parsing, browser JavaScript syntax, README/contract/benchmark local links, case byte identity, and release checksums were checked. See the table below for full-suite status (before the last selection-preview metadata refinement; affected suites rerun afterward).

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
| `scripts/validate_cae_benchmark_selftest.py` | PASS |
| `webui/confirmation_selftest.py` | PASS |
| `webui/local_security_selftest.py` | PASS |
| `webui/selftest_web.py` | DEPENDENCY_BLOCKED |

## Remaining blockers and next decisions

1. Owner to supply Windows/SolidWorks/Abaqus and MCP versions, and run the five proposed tests documented in `benchmarks/cae/README.md`. Review the actual imported model and selection, then send redacted `acceptance.json` and any failure reason; no production files. The current environment cannot verify the vendor API behavior, install/bridge setup, real meshing, job submission, force distribution or ODB numbers.
2. Confirm whether five complex generic recipes SC-006/007/009/010/011 are safe to publish. Keep or redact evidence individually; compare planner retrieval and CAD behavior before changing the public sample set. The existing 102 case definitions are retained per owner preference. The internal archive contains dated artifacts and raw evidence that are not yet approved for public release.
3. After live acceptance, decide whether to extend to face-center reference-point/coupling loads and full feature recognition or retain the narrower safe scope for v0.1. No claim of these features in this release. Finish release allowlist, dependency locking, fresh install, code organization, front-end redesign, and final public release checks.

Abaqus API references consulted: [SurfaceTraction](https://docs.software.vt.edu/abaqusv2025/English/SIMACAEKERRefMap/simaker-c-surfacetractionpyc.htm) and [Face](https://docs.software.vt.edu/abaqusv2026/English/SIMACAEKERRefMap/simaker-c-facepyc.htm). These references are not validation against Abaqus 2020 or the owner's version.
