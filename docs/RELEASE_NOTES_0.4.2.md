# 0.4.2 beta

Projects with adaptive layers now validate against the correct built object,
including objects assembled from shared meshes. Valid adaptive-layer profiles
are preserved byte-for-byte. Invalid or ambiguous links and layer heights
outside the selected nozzle's limits still block export.

Download `S1Optimizer-0.4.2-beta-windows-x64.zip`, extract it, then open
`S1Optimizer-0.4.2-beta.exe`. The portable Windows x64 executable is unsigned.
The ZIP includes `START_HERE.html` with illustrated instructions.

The original vice-jaw project reproduced the bug. The corrected export
retained both adaptive profiles from 0.08 to 0.28 mm and passed static
archive and geometry checks. Confirm the adaptive layers in Anycubic Preview.

Anycubic can restore its last-used build plate when it opens a project.
Check Plate Type before slicing.
