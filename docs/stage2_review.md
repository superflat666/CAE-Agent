# Stage 2 — private review and verification record

Status: INTERNAL REVIEW / NOT FOR PUBLIC DISTRIBUTION.

## Implemented

- Web execution requires explicit trusted-local startup opt-in; CAD and CAE use separate approval cards and one-use tokens.
- Strict typed simulation specification; configurable generic or explicit isotropic material, positive pressure, opposing X/Y/Z extreme planes, seed, element family and refinement.
- The solver records the approved spec, adjusts extraction and balance checks to the selected direction, fixes hex integration function ordering, rejects non-finite numeric evidence and partial failed mesh studies.
- English primary README, synchronized Chinese guide, security and publication policies, and real-kernel acceptance checklist.

## Verification performed

Final run: 40 offline suites attempted in separate subprocesses, 32 passed, 8 dependency-blocked, 0 other failures, 0 timeouts (25-second limit per subprocess, up to 8 concurrent workers). This is the same suite selection as the common runner, not an actual GitHub Actions run. Python static parsing: 123/123. JSON parsing: 286/286. Node syntax check: model.js and app.js both passed. Solver smoke: 189 passed, 0 failed. New simulation tests: 10 passed (including mock direction tests and rendered hexahedral ODB extraction in a fresh namespace); approval gate: 2 passed.

| Suite | Status |
| --- | --- |
| `agent/_step_bbox_selftest.py` | PASS |
| `agent/assess_selftest.py` | PASS |
| `agent/cad_features_selftest.py` | PASS |
| `agent/cad_stage_selftest.py` | PASS |
| `agent/configure_selftest.py` | PASS |
| `agent/context_view_selftest.py` | PASS |
| `agent/doctor_selftest.py` | PASS |
| `agent/failure_modes_selftest.py` | PASS |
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
| `webui/confirmation_selftest.py` | PASS |
| `webui/local_security_selftest.py` | PASS |
| `webui/selftest_web.py` | DEPENDENCY_BLOCKED |

All eight blocked suites encounter missing `mcp`; `sse_starlette` is also unavailable locally. Package installation could not resolve MCP. Some blocked suites completed partial assertions before the import failure; they are not classified as passing. No real SolidWorks, Abaqus, vendor MCP, live LLM, full Web HTTP integration or GitHub CI acceptance has been executed in this Linux environment. Mocked kernel tests validate host logic and rendered Python with test doubles, not the vendor API. No new measured CAD/CAE success rate is claimed.

## Remaining release gates

- Run complete offline suites with installed dependencies on Windows; then execute S01–S10 in `simulation_contract.md` and verify the real LLM extraction and UI confirmation behavior.
- Current implementation is deliberately bounded to uniform compressive pressure on opposite extreme faces; arbitrary surfaces, force, moment and other physics are not implemented. Generated code is not sandboxed.
- The working copy retains all original history and knowledge records to avoid unreviewed changes to planner behavior. `publication_policy.md` defines a proposed conservative filter; no public export or complete privacy review has been done. Do not publish this bundle.
- Resolve outstanding historical evidence gaps; curate and revalidate the public knowledge base, check third-party notices, test fresh installation, then redesign the UI and complete release acceptance.
- Owner identified project as independently developed; this statement is not independent verification of rights in every third-party asset.

## Packaging

Original Stage 1 archive is unchanged. Stage 2 checksum manifest covers every included file except the manifest itself. Python bytecode/cache files and transient test outputs are excluded. Historical artifact indexes are not regenerated or represented as current hashes.
