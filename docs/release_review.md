# Release review — stage 1

**Status: internal candidate; do not publish before owner approval.**

The original archive is unchanged. This stage fixes narrowly scoped, offline-verifiable issues without replacing the SolidWorks execution architecture or changing the default Abaqus load case.

## Verification

- 119 Python source files parsed successfully with `ast.parse`.
- `agent/sw_session_selftest.py`: 80 passed, 0 failed.
- `agent/sw_script_selftest.py`: 261 passed, 0 failed.
- `webui/local_security_selftest.py`: 10 passed, 0 failed.
- `agent/knowledge_selftest.py`: 11 passed, 0 failed (existing known evidence gaps remain).
- `scripts/repro_check_selftest.py`: 15 passed, 0 failed.
- `runs/batch/selftest_reask_note.py`: 9 passed; `selftest_stale_evidence.py`: 8 passed; `selftest_trend.py`: 13 passed.
- Full 37-suite inventory was not verified end-to-end. A preliminary run stopped before completion; several suites could not import `mcp` (including Web UI integration and workflow). A separate red-team rerun hit the short test timeout. No real SolidWorks, Abaqus, MCP bridge or LLM requests were executed. GitHub Actions has not been run remotely.
- Historical 14-call replay archive is absent. The unified runner explicitly allows skipping only that archive; direct red-team invocation remains strict. Other test failures are not suppressed.
- All 26 supplied `runs/batch/out/` files were confirmed trackable using a temporary local Git index; future run output remains ignored.
- `RELEASE_SHA256SUMS` covers the actual candidate files, not the omitted original run artifacts. Historical manifests are preserved unchanged; their mismatches and missing files are unresolved.

## Owner decisions required

1. Confirm right to publish source, knowledge base, case library and historical evidence, including any employment-related IP. Confirm existing MIT license or select another license. No public upload has occurred.
2. Choose generated-script security model: explicitly enabled trusted local research mode (preserving current functionality), or a substantially redesigned declarative/isolated executor. HTTP request guards are not a sandbox or local user authentication. Current candidate retains unrestricted script execution; do not treat it as safe for untrusted input.
3. Confirm scope: document existing fixed static-analysis workflow for v0.1, or require a validated SimulationSpec with user-specified material, constraints, loads and units before first release. No engineering assumptions were silently changed.
4. Confirm which historical logs, probes, CAD geometry and case data may be publicly included. The current candidate retains the supplied historical files for private review; it is not a privacy-certified release.
5. Supply or approve omission of missing original evidence, and verify the real pipeline on a clean Windows setup. Full dependency lock, benchmark summary, English README and demo remain for later stages.

## Verification commands

With project dependencies installed: `python runs/_all_suites.py`.
To check the distribution hash list without commercial software, use a standard SHA-256 verifier (e.g. `sha256sum -c RELEASE_SHA256SUMS` in Git Bash).
