# SolidWorks kernel facts, measured 2026-11-06 (SW 33.0.0, this machine)

Every line below was observed, not read from a doc string.  Rule 6 exists
because the doc strings in this version disagree with the kernel.

## What works

| Call | Form | Evidence |
| --- | --- | --- |
| `doc.GetBodies2(0, True)` | type **0** is the only one that returns bodies | 1/2/3 all returned 0 on a part with a solid |
| `body.GetMassProperties(1.0)` | flat tuple, `[3]` = volume in **m^3** | 7310564.6 mm^3 matched the analytic value to 0.0000% |
| `body.GetBodyBox()` | flat 6-tuple in **metres** | bbox `-500,-500,0 .. 500,500,500` mm |
| `doc.FeatureManager.FeatureExtrusion2(...)` | **23** params | 6 boss-extrudes created across two parts |
| `doc.FeatureManager.InsertRefPlane(8, d, 0, 0, 0, 0)` | 8 = distance, `d` in metres | created 基准面1 at z=488 |
| `doc.Extension.SelectByID2(name, type, 0,0,0, False, 0, empty, 0)` | `empty = VARIANT(VT_DISPATCH, None)` | without it: `com_error 类型不匹配` |
| ring sketch | two concentric `CreateCircle` -> one annulus | tube and flange rings both extrude as solids |
| `doc.SaveAs3(path, 0, 0)` | absolute path, `.step` | 28,629 B, `MANIFOLD_SOLID_BREP=1`, `ADVANCED_FACE=12` |

Plane names on this install: `前视基准面` / `上视基准面` / `右视基准面`.

## What does not work, and what it cost

1. **`FeatureRevolve2` is unusable here.** 20 parameters (21..25 all raise
   "invalid number of parameters"), and with 20 it returns `None` -- a silent
   failure -- even though the very same sketch has 5 segments and 10 points and
   extrudes fine.  Five attempts, three argument shapes.  Not pursued: ring
   extrudes plus one reference plane express every axisymmetric feature this
   project needs, and they are proven.

2. **`T0=2` (start offset) is accepted and silently ignored.** The flange that
   should sit at z=488 was created as a normal feature at z=0, overlapping the
   first flange exactly.  Volume came back 5,613,869 mm^3 against an analytic
   7,310,564.6 -- **short by exactly one flange's net volume** (1,696,691).
   This is the single most useful measurement of the session: nothing in the
   per-feature return value said anything was wrong.  Only the volume did.
   -> Every feature tree must carry an expected volume, and the build must check it.

3. **`doc.EditRebuild3` is a bool property, not a method.** `callable()` is
   False and calling it raises `TypeError: 'bool' object is not callable`.
   `ForceRebuild3` and `EditRebuild` are callable.  Same family as
   `sw.GetDocuments`, which is a tuple.

4. **`dir()` on a COM object returns an empty list**, so capability discovery
   has to go through `getattr` probes.

5. **`doc.Extension.CreateMassProperty` does not exist** (`找不到成员`), in
   either its 1- or 2-suffixed form.  Per-body `GetMassProperties` is the way.

## The empty STEP, reproduced

One export in this session came back `ret=0`, **4,459 bytes**,
`MANIFOLD_SOLID_BREP=0` -- byte-for-byte the same size as the knife-15 failure
that took down run `auth4`.  It happened in the same kernel chunk that created
the feature and read the mass properties.  The next export, seconds later, was
fine (22,876 B, brep=1), and three further exports were all fine.

**13 documents were open at the time and the export succeeded**, so knife 15's
standing suspicion -- "documents pile up and SaveAs3 writes a header-only file"
-- is **false as a sufficient cause**.  What is true: the failure is
intermittent, it returns success, and a retry clears it.

Consequence for the CAD stage: the content gate stays, one retry is added, and
every attempt's counts are recorded.  The mechanism is still unknown and this
file says so rather than inventing one.
