# Security policy and execution model

CAE Agent is a local research preview, not a sandboxed or multi-tenant service.

- The Web server binds to `127.0.0.1`. The loopback request guard rejects non-local Host headers and cross-origin browser requests. It does not authenticate native local clients. Do not expose or proxy the service to other users or networks.
- By default, the Web CAD/CAE start endpoints refuse execution. The operator must launch with `start.cmd --trusted-local` (or `python webui/server.py --trusted-local`) after reviewing this document. The flag is a startup decision, not a browser request field. Explicit CLI/acceptance scripts retain their direct local execution paths and must be run only by a trusted operator.
- The SolidWorks script planner generates Python/COM code. It runs with the privileges of the local process. Static validation, tool permissions, and approvals are safeguards against mistakes, **not** a security boundary. The Abaqus scripting path also requires a trusted environment. Arbitrary generated code can access files and other local resources.
- The browser requires approval of each modeling plan and separate approval of the proposed simulation specification. Each card has a unique one-use token; reissued plans invalidate earlier tokens. The approved values must be reviewed for correctness. Regression-only automatic approval is not exposed by the modeling HTTP endpoint.
- Use only trusted model endpoints and inputs; review generated operations before approval. Run under a non-administrator account in a dedicated, disposable environment without confidential files or unnecessary credentials. Do not allow other local users to access this service.
- Local model settings and API keys are stored in ignored configuration files, not an operating-system credential vault. Do not commit them or share raw session logs.
- CAD/CAE results require independent engineering review; automated checks are not certification.

The launch/confirmation flow has been exercised end to end on one Windows 10 machine (Stage 6 F01) and offline for the default-deny guard: with no `--trusted-local` flag, `POST /api/chat` and `POST /api/sw/turn` return HTTP 403 before any SolidWorks call. That is a tested default, not a production security claim; a full penetration test has not been performed. For security reports, contact the repository owner privately; a public reporting channel can be configured when the repository is created.
