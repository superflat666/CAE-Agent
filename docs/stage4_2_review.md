# Stage 4.2 review — SolidWorks document identity and activation

Internal repair on the exact stage 4.1 ZIP (SHA-256 `33d0ef625ad58beb74a78cdc86f9eb0ac43d684d0e9cfad1e94d0516486faa1d`). Evidence: `G01_stage41_debug_evidence.zip` (SHA-256 `2cd82e9535b080807674d10f34465bcfdf67490b2ba3d78b116db4c928f32fe5`), 18 entries, all 16 listed file hashes verified. The replay records a correct one-body 8000 mm³ CAD box, `ActivateDoc3` errors 0, `RuntimeError: source document is not active`, no SaveAs3, no STEP. Two prior same-title native docs had different paths; unsaved new part title was unique. The old guard snapshots were measurements of `_built`, not of the real ActiveDoc. The original traceback was never recorded. The later screenshot cannot establish activity at failure time.

## Cause and change

SolidWorks documents `ActiveDoc` as a document-valued property. A dynamic pywin32 proxy may itself be callable (default COM member); the generic old getter could invoke it and silently return None. Also, comparing dispatch wrappers with Python equality was not a reliable sole test of logical document identity. Neither hypothesis is yet confirmed as the sole Windows cause. The old generated export chunk was executed with a fake SW returning fresh callable dispatch wrappers and two unrelated same-title documents: it reproduced errors=0, `source document is not active`, zero SaveAs3 calls. The fixed chunk passes the same mock scenario. This is a regression reproduction, not an actual COM run.

- `agent/step_handover.py`: shared strict property/identity helpers. ActiveDoc returned directly; read title/path without assuming unsaved means missing; check unique live inventory key, and unique title for name-based activation/close. Exact normalized path differentiates unrelated same-title saved documents. Check actual ActiveDoc, activation errors, and returned object when available. Detect an ineffective activation even when error is zero. Require the import result to be the sole new inventory key, with a new unique title, all previous keys preserved. Before CloseDoc revalidate identity, and afterward check inventory; do not close old/ambiguous imports. Revalidate source restoration and source geometry. Record actual active/returned metadata, inventory, and traceback for local diagnostics. Incremental reopen identity uses the same helper.
- `agent/sw_rebuild.py`: shared identity helper before inventory/activation, before/after native save; close only a verified clean exact target document, never a foreign same-basename path; preserve active-document evidence. Before-export failures retain specific cause instead of reporting an empty STEP alone. Legacy recipe and incremental exporters use this shared chunk.
- `agent/step_handover_selftest.py`: preserve nine tests and add seven for callable fresh proxies with old duplicate titles, successful real-state change in simulated activation, ineffective zero-code activation, nonzero/wrong-return activation, ambiguous title, stale existing readback proxy and incremental identity query. The old incremental test's fake dispatch selector was narrowed to distinguish the shared helper now also embedded in export code.
- `agent/context_view_selftest.py`: freeze the clock only for the two complete-card comparisons. The unmodified test intermittently failed when the two `created` timestamps crossed a wall-clock second; both original equality assertions remain unchanged. Production workflow and timestamp generation are untouched. First full run 39 suites exited successfully, six failed on missing `mcp`; second run 38 successful, six missing `mcp`, one intermittent context-view test. Standalone reruns of the original comparison succeeded in both old and new trees. The fixed test passes.
- No new model prompts or knowledge, solver, user approval, numerical thresholds, CAD benchmark, CAE benchmark, or frontend changes. No new external runtime dependency. Logical title/path keys are not proof of raw COM pointer identity; operation assumes no concurrent user edits/rename/close/reopen. The previous aggregate geometric consistency limits remain. Actual LoadFile4 and SolidWorks 2025 compatibility still require Windows retest; no claim of physical or topology proof.

References: SolidWorks 2025 ActiveDoc property, https://help.solidworks.com/2025/English/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.ISldWorks~ActiveDoc.html ; pywin32 dynamic dispatch implementation, https://github.com/mhammond/pywin32/blob/main/com/win32com/client/dynamic.py ; SolidWorks GetPathName method (empty for unsaved docs), https://help.solidworks.com/2023/English/api/sldworksapi/solidworks.interop.sldworks~solidworks.interop.sldworks.imodeldoc2~getpathname.html .

## Verification

The actual generated-script mock tests cover refusal before any save on invalid/ineffective activation, successful active identity across fresh callable proxies, wrong STEP rejection, stale import rejection, preservation of old docs, and solver hash/import refusal. The Windows plan is in `docs/stage4_2_windows_retest.md`. The actual offline summary and release integrity results are appended below. No licensed applications were executed here.

Final run: `python runs/_all_suites.py`: 39 successful exits / 45, six nonzero exits, all blocked by unavailable `mcp` (not treated as passing); historical replay also SKIP. Exit code 6.

| Suite | Result |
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
| `agent/harness_redteam.py` | BLOCKED (missing mcp) |
| `agent/knowledge_selftest.py` | PASS |
| `agent/mesh_levels_selftest.py` | PASS |
| `agent/mesh_quality_selftest.py` | PASS |
| `agent/mesh_study_selftest.py` | PASS |
| `agent/recipes_selftest.py` | PASS |
| `agent/reference_force_selftest.py` | PASS |
| `agent/run_qa_selftest.py` | PASS |
| `agent/selftest.py` | PASS |
| `agent/simulation_spec_selftest.py` | PASS |
| `agent/step_handover_selftest.py` | PASS |
| `agent/sw_incr_ordinal_selftest.py` | PASS |
| `agent/sw_incr_selftest.py` | PASS |
| `agent/sw_planner_selftest.py` | PASS |
| `agent/sw_rebuild_selftest.py` | PASS |
| `agent/sw_script_selftest.py` | PASS |
| `agent/sw_session_selftest.py` | PASS |
| `agent/workflow_selftest.py` | BLOCKED (missing mcp) |
| `runs/_solve_smoke.py` | PASS |
| `runs/batch/selftest_archive.py` | PASS |
| `runs/batch/selftest_batch.py` | PASS |
| `runs/batch/selftest_classify.py` | PASS |
| `runs/batch/selftest_env_needles.py` | BLOCKED (missing mcp) |
| `runs/batch/selftest_exc_text.py` | BLOCKED (missing mcp) |
| `runs/batch/selftest_exec_kind.py` | PASS |
| `runs/batch/selftest_reask_note.py` | PASS |
| `runs/batch/selftest_slow_notice.py` | BLOCKED (missing mcp) |
| `runs/batch/selftest_stale_evidence.py` | PASS |
| `runs/batch/selftest_trend.py` | PASS |
| `scripts/repro_check_selftest.py` | PASS |
| `scripts/run_windows_acceptance_selftest.py` | PASS |
| `scripts/validate_cae_benchmark_selftest.py` | PASS |
| `webui/confirmation_selftest.py` | PASS |
| `webui/local_security_selftest.py` | PASS |
| `webui/selftest_web.py` | BLOCKED (missing mcp) |

Targeted: handover 16/16, CAD stage 99/99, full replay 81/81, incremental 46/46, context view 34/34, solver smoke 189/189, geometry session 80/80. Static: 132 Python ASTs, 289 JSON files, 2 JavaScript syntax checks. All files except the explicitly changed 4 Python/test files, 3 existing docs, and new review/retest docs match the previous package (manifest regenerated). Original baseline and evidence archives not modified. ZIP integrity and every listed release hash verified on generated archive.
