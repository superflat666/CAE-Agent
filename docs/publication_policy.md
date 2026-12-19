# Publication policy — owner-approved scope

The owner has stated that the project was independently developed and authorized publication of general cases and screened engineering knowledge only. The working package is **not** the public repository. Source and evidence remain subject to final review and third-party licensing obligations.

| Category | Proposed publication handling |
| --- | --- |
| Source, configuration templates, test code | Review for credentials, machine paths, internal identifiers and unintended external dependencies; include approved files |
| `cases/` | Review case definitions individually; retain generic geometric cases and public reproducibility examples |
| `knowledge/facts.json` (83 records) | Review each statement and evidence pointer; retain generic API/engineering knowledge only; label missing/unavailable evidence accurately |
| `knowledge/script_samples.json` (20 samples) | Review operation code and geometry requirements; retain only generic samples whose evidence can be disclosed |
| `knowledge/script_failures.jsonl` (605 rows) | Exclude raw logs by default from public release; replace with approved minimal failure patterns rather than fabricate results |
| `knowledge/runs.jsonl`, `knowledge/script_failures.jsonl`, `knowledge/index.json` | Raw histories excluded. `index.json` ships as the empty `{"version": 1, "entries": {}}` skeleton the code expects (it is a derived aggregate), never with the 14 private entries |
| `runs/` dated logs, evidence, captures | Keep private unless individually selected and redacted; separate approved evidence from generated run outputs |
| `sessions/`, API keys, model configuration | Never distribute user session data or credentials; ship only empty/config templates |

A public export must use an explicit file/record allowlist, not a blanket `git add .`. Review source references and evidence paths after filtering. Re-run tests and case retrieval on the sanitized copy; do not disable integrity tests to hide missing evidence. Generate a fresh release checksum manifest after final filtering. Keep unmodified working history in a private backup. Removing a record can change retrieval behavior, so compare representative CAD plans on the filtered knowledge base before final publication.

Stage 3 removes the 605 raw failure rows and 59 raw run rows from the new working knowledge directory, resets the derived index, and supplies seven generalized failure-prevention rules in `knowledge/failure_rules.json`. Rules use overlapping keyword matches; counts are not failure-cause statistics. Originals remain in the preceding private archive. Runtime histories are ignored by Git. `docs/knowledge_screening.json` inventories 83 facts and 20 recipes; 15 recipes are generic candidates, five complex ones require explicit owner clearance. Retained facts, samples and the 102 cases are still in the **private working tree** because tests and case references depend on them. Do not commit this entire working package. Final public evidence allowlist, review of remaining logs, redacted fact citations, and live retrieval comparisons are pending.

Stage 4: the owner explicitly clears the five complex geometries (SC-006, SC-007, SC-009, SC-010 and SC-011) as personal generic cases, subject to redaction and review. All twenty recipes remain in the internal candidate tree. A static inspection parsed all 40 COM steps and found no matched absolute Windows path, UNC, URL or email string literals in their Python AST constants; imports were limited to json, math, win32com.client and pythoncom. This is a narrow static screen, not a security guarantee or authorization to publish attached logs. The final evidence allowlist and private-path redaction remain pending.
