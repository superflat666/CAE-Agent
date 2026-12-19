# Third-party components

The following MCP servers are external runtime dependencies, not bundled in this repository. Refer to their respective upstream license notices and installation instructions:

- [solidworks-mcp](https://github.com/alisamsam/solidworks-mcp)
- [CAE-Agent-Hub](https://github.com/Cai-aa/CAE-Agent-Hub)

SolidWorks and Abaqus are separately licensed commercial products. This project does not redistribute them. Python dependencies are installed separately from `requirements.txt`.

The candidate uses system font stacks. `webui/static/fonts/fonts.css` is a single comment stating that no font binaries are bundled; there is no `@font-face` rule and no `.woff2`/`.woff`/`.ttf`/`.otf` file anywhere in this package (checked in the tree and inside the source archive). Because no font binary is redistributed, no SIL OFL 1.1 notice for Inter or Source Serif 4 is required here. If those binaries are added later, their OFL 1.1 notices and reserved font names must be added to this file in the same change.

The existing project LICENSE is retained for review; ownership and permission to distribute must be confirmed by the project owner before publication.

Independent STEP verification uses [CadQuery OCP](https://github.com/CadQuery/OCP) bindings to [Open CASCADE Technology](https://dev.opencascade.org/) and their declared dependencies (including VTK for the selected distribution). They are separately installed from `requirements-step.txt`, not bundled in this ZIP. Consult upstream package and license notices; the project MIT license does not replace upstream terms.
