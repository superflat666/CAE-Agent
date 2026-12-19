# Changelog

## v1.0.0

First public release of CAE Agent: one Chinese sentence → one SolidWorks 2025 solid → STEP → optional Abaqus 2020 linear-static solve, with three operator confirmations and local-only execution.

- **Stage 6 Windows integration acceptance: PASS.** F01 (40 × 20 × 10 mm block; xmin face fully fixed; -100 N in Y at the vertex (40, 20, 10) mm; 2 mm seed; C3D10) ran end to end on the real machine: one body, volume 8000.0 mm³, OCCT handover gate `backend=occt` / `valid_brep=true`, STEP SHA-256 `3bee9287…`, Abaqus job COMPLETED with 6917 C3D10 elements, reaction error 0.00019 %, mesh-volume and load-area identities satisfied. The turn's terminal event was `sw.solve.done` at sequence 27, and `sw.finished` did not overwrite it. 45 offline suites, 0 failing. **The peak von Mises in that run sits under a vertex-concentrated load and is therefore stress-singular; it is not a strength conclusion.**
- **Four-state `sw.measure` wording restored.** Ready without warnings, ready with warnings, not ready, and measurement-only now render as four distinct lines (`通过闸门` / `通过闸门（有提醒） · ⚠ 注意：…` / `STEP 交接尚未通过，不能提交 Abaqus` / measurement only). The warning text stays on the same line as the gate verdict, which was the Stage 6 regression.
- **Claude-style workspace upgrade.** `webui/static/workspace.css` replaced as a whole with the owner-supplied stylesheet (warm off-white, Inter system stack fallback, 260 px session rail / centred conversation / collapsible part panel, 22 px composer and 16 px card radii, dark mode, 900 px and 390 px layouts without horizontal scroll, `prefers-reduced-motion` respected). Verified in a real browser: computed body background `rgb(250,249,245)`, 358 rules applied, dark `rgb(38,38,36)` surviving reload, console 0 errors. DOM hooks, the 199-item `selftest_web.py` and the four warning states are unchanged; only the stylesheet cache token moved (`workspace.css?v=20261218v1`), followed by a CSS-only layout pass hiding redundant header/welcome/composer captions and centering the welcome canvas with `:has(#welcome)`.
- **Public-repository scope.** The package ships source, configuration templates, the 20 geometry recipes, the 83 measured facts, the 102-case CAD regression corpus and the CAE benchmark definitions. Historical real-machine run directories, session logs, development probes and private batch outputs are **not** distributed; fact citations that pointed at them now read `historical_unreleased` (retrieval is unaffected — `facts.search()` never scores the evidence field, measured before/after over 20 queries with identical Top-5). Solver products (`.odb`, `.dat`, `.msg`, `.sta`) and caches are excluded, as are all credentials and machine-specific configuration.
- **Honest status kept separate.** Historical real-kernel acceptance is counted per round and not merged: P3 6 PASS / 1 FAIL / 1 BLOCKED, P4 5 PASS / 1 FAIL. Known limits remain open: BUG-04 (incremental deletion falls back to full replay), BUG-06 (automatic face-centroid reference points refused), P4 P01 (one specification-extraction failure, no job submitted). Isolated fixtures (for example the synthetic `runs/batch/out/00000000_000000_fixture/`) are labelled as fixtures in the file itself and are never presented as measurements.

See [publication policy](docs/publication_policy.md) and [SECURITY.md](SECURITY.md) for distribution scope and local execution boundaries.

## Stage 4.4 — targeted acceptance fixes

- Invoke the generated drop kernel, bind it to the verified source document, refuse failed selection before deletion, and recover via a verified discard/full replay when the completed delta cannot be accepted. Do not repeat an operation after an uncertain transport failure.
- Isolate Python builtins in the deterministic force BC template; use scalar force magnitude/distance calculations compatible with the Abaqus Python 2.7 kernel. No load, region, equilibrium or approval thresholds changed.
- Add suffix selection (`--from-case`) to the real-kernel acceptance driver, preserving prior evidence and distinguishing selected-case success from full-suite acceptance. Keep default fail-fast and interactive approvals.
- Stage 4.3 Windows acceptance reports G01–G03, G05 and P01 passed; G04 steps 1–4 passed, step 5 failed; F01 failed and six later force cases were blocked. Stage 4.4 real-kernel retest remains pending.

## Stage 4.3 — independent STEP validation

- Remove SolidWorks STEP re-import from the production handover. Measure exact hashed bytes with an isolated OCCT worker and validate B-rep, roots, single-solid shape and all existing geometric tolerances.
- Split export and native save; recheck source, document inventory, native destination and hash before native save, then publish atomically as before. Refuse native save failures without a speculative whole-export retry. Keep the existing bounded empty-STEP retry.
- Add a separate pinned CPython 3.13 verifier setup, doctor probe, CI dependencies, real B-rep regression fixtures and fail-closed tests. No change to model prompts, knowledge, authorization or Abaqus solver contracts. Windows full-chain acceptance remains pending.

## Stage 4.2 — SolidWorks document identity

- Read `ActiveDoc` as a document-valued property without calling its dispatch proxy.
- Validate source, activation, import, cleanup and incremental reopen through unique live document keys; preserve unrelated documents, including legacy duplicate titles with different paths.
- Record actual active and returned document metadata, activation results, inventory changes and local tracebacks; refuse ambiguous or ineffective activation before export.
- Add seven generated-COM-script/identity regression tests; freeze the context-view equality test clock without changing its assertions. No prompt, knowledge, solver, tolerance or authorization changes. Real SolidWorks 2025 acceptance remains pending.

## Stage 4.1 — CAD/CAE handover reliability

- Reject wrong or stale STEP geometry through fresh export, distinct-document readback, and hash-bound publication.
- Share verification across full replay, incremental execution and the legacy recipe exporter. Preserve unrelated open documents and prior verified STEP on failure.
- Verify the selected STEP again before interactive analysis and compare imported Abaqus geometry before mesh.
- Disable measured-value automatic gate re-approval; no model-specific prompt or knowledge changes.
- Windows COM/API compatibility of the new readback still requires retest.

## Stage 4 — reference-point coupling and Windows acceptance preview

- Add strict reference-point force schema, single-face centroid and explicit coordinate selectors, distributing and full kinematic coupling.
- Verify created RP coordinates, reject conflicting selections and retain human approval before submission.
- Add three proposed RP benchmarks and a sequential eight-case Windows acceptance driver.
- Record owner clearance of five complex generic geometry recipes; public evidence review remains pending.
- Target SolidWorks 2025 / Abaqus 2020; live acceptance remains pending.

## Stage 3 — force and region acceptance preview

- Add validated vertex force and distributed resultant force, coordinate/local-curvature selectors, actual entity confirmation, and signed RF checks.
- Keep pressure workflow and pressure refinement; stop remaining levels on selection refusal.
- Replace raw knowledge histories with generalized rules; retain private working recipes pending review.
- Add five proposed CAE benchmarks and Windows acceptance driver. Real software verification pending.


## Unreleased — stage 1 release candidate

- Reject non-finite and malformed geometry-gate numeric evidence and plan values.
- Add local HTTP Host/Origin/Fetch-Metadata request guards and independent tests.
- Use a common offline test entry point in CI, include additional suites, expose missing historical replay as a skip.
- Protect local environment, credential and build artifacts in `.gitignore`; explicitly preserve supplied historical batch evidence.
- Clarify the fixed static-analysis scope, validation limits, historical evidence gaps, and generated-script risks.
- Omit unverified bundled font binaries; retain system font fallbacks.

This candidate is not approved for public distribution. See `docs/release_review.md`.

## Unreleased — stage 2 (internal review)

- Require explicit `--trusted-local` launch authorization for Web execution routes; retain direct trusted local regression entry points.
- Issue a unique single-use token for each CAD or CAE approval card and enforce permitted decisions.
- Add a strict simulation specification extractor and validator. Propose explicit default values and independently confirm the analysis before Abaqus execution.
- Pass material, pressure, opposing axis-aligned planes, mesh seed, family and refinement settings to the solver; record approved settings and projected reaction evidence.
- Reject invalid numeric evidence/options, missing planar faces, and partial failed studies; honor explicit mesh seed in studies and omit duplicate seed levels.
- Add offline unit/mock tests and include solver smoke tests in CI's common entry point.
- Add an English primary README, updated Chinese guide, supported simulation contract and publication policy.
- Real commercial software acceptance, dependency-blocked tests, selected knowledge/evidence export and visual UI redesign remain open.
