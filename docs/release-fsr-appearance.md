# FSR appearance and portable render replay

Records effective materials, stable mesh bindings, directional/environment lighting and embedded PNG textures once. Replay restores them from FSR before state application. Particle RGBA and deformable topology/state retain exact float32 values. Historical v1/v2 render frames remain readable; new recordings retain lossless non-image compression. Includes the coordinated control-publication-clock prerequisite without changing command replay timing.

Record appearance policy is auto / required / off. Unsupported or incomplete capture is explicit; required rejects it. Static appearance changes during recording are rejected rather than silently recorded stale. Render compatibility remains strict by default; explicit structural cross-backend mode requires native matching geometry hashes, identities, DOF and particle counts. Unknown/missing geometry evidence is rejected. This is not arbitrary shader or general dynamic-material support.

Validation: real Genesis Application Record required output retained 75 frames and embedded PNG/material/light assets; real Application Replay completed 76/76 frames with no lifecycle failures and an appearance_restored provenance event. Independent SDK replay verified 121 mixed frames, per-particle colors, soft topology and texture portability.

Known limits: public camera query during render-only Application replay can report Runtime tick inconsistent (native physics tick stays zero while replay clock advances); this auxiliary query is not claimed fixed. Independent SDK camera/video validation passed. Static world-transform differences are not fully captured by the appearance/1 structural hash gate; the validated source/target case uses identical static transforms. gamma22 to native sRGB conversion is explicitly reported in conversion_notes; fatal limitations remain fatal. No Mission/cuRobo or Genesis engine changes are included.

Distribution: GitHub release wheel/sdist with SHA256SUMS, no PyPI upload. Install coordinated SDK 0.10.10, Isaac adapter 0.10.25, Genesis adapter 0.1.1, FastSim 0.1.0a50, Record 0.3.22, Replay 0.2.25 and recording-format 0.3.6 where needed.
