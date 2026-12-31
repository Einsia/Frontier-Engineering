# Gate-loop routing across four controller revisions

A four-motor drive has a new connector arrangement, split reference copper and fixed power modules. Place the four drivers and allocate 24 gate and Kelvin return paths on every board. Reduce the worst loop while keeping the other loops short. A short gate connection with no nearby path to its own source can still be a poor layout.

This is a global routing problem. Tile capacities account for spacing in advance. The model does not resolve individual traces inside a tile or predict an electrical waveform.

## Interface

Change the decision procedure in `scripts/init.py`. The evaluator runs the file once in a fresh directory with `boards.json` containing an array of board objects. Python, NumPy and SciPy are available. Use one CPU, with 85 CPU seconds and 90 wall seconds for all boards combined, 3 GiB of address space and 2 MiB for the output. The process has no network or persistent state. Read only the supplied input. Compute the layouts from their geometry. Precomputed answers or lookups by board identifier are out of scope.

Return a single JSON object in `submission.json`, keyed by board name. Each value has exactly three keys.

- `sites` is a list of four zero-based indices into the respective module's `sites`.
- `signal` is a list of 24 tile paths in link order, each from the selected pin to that link's `sink`.
- `return` is a list of 24 tile paths in the same order, each from the same pin position to that link's `source`. The lists use driver-first order on both channels. Return current flows back toward the driver.

A tile path includes both ends and every intervening tile, using JSON integers. Each board includes a feasible `legacy` object with this exact schema. It may be modified or replaced. A missing board, any illegal route or invalid process output gives zero for the entire set.

## Board data

Each paired track tile has a signal lane and a return lane. The two faces represent L1 over L2 and L6 over L5. The two interior power layers are unavailable. At board width `W`, address `i = x + W*y + W*W*z` denotes column `x`, row `y` and face `z`. Columns and rows range from 0 to `W-1`. Faces are 0 and 1. All boards have `W=65` and a pitch of 0.4 mm.

- `modules` is ordered by driver. A site contains a filled `body` and six escape `pins` on one face. Both occupy footprint tiles. Chosen footprints cannot overlap one another or the `locked` set.
- `links` lists six consecutive outputs per module, in pin order. A gate termination (`sink`) includes its series resistor breakout. The source breakout (`source`) uses that switch's `return_net`. High-side sources go to the corresponding phase. Each low-side source has a dedicated Kelvin branch before the ground join, even when the net names match.
- `locked` includes fixed keepouts and all gate terminations. For routing, subtract the gate terminations from this set on both channels. The termination occupies a signal pad only. The source occupies a return pad only. The corresponding pad is private to its link in its channel. Each chosen escape pin is private on both channels. Unchosen sites have no effect.
- `signal_block` and `return_block` are channel-specific unavailable tiles. The remaining fixed keepouts and chosen bodies block both channels.

A legal step changes one coordinate by one. Changing face at fixed column and row consumes a via, reserving both face tiles of that lane. Each tile can accommodate separate bores in its two lanes. Paths on the same channel may neither intersect nor revisit a tile. Opposite channels may overlap. Same-face crossing of two routes on the same channel is prohibited even on ground. The two terminal positions may differ laterally, so a return cannot in general just copy the outgoing path.

## Objective

For each link compute four quantities.

1. `D` is the straight planar span from pin to gate termination in mm, ignoring face.
2. `L` is the mean of the two planar route lengths in mm. A planar step costs one pitch. Vias enter separately.
3. `H` is the symmetric Hausdorff distance between the two sets of visited tile centers for this link alone. Map `(x,y,z)` to `(0.4x,0.4y,1.2z)` in mm. For every center on either path find its closest center on the other path and take the largest of these distances. Via endpoints are included. The two lanes on one face have zero modeled vertical separation.
4. `V` is the mean of the two via counts.

The dimensionless link cost is `(D/15 + L/22.5 + H/1.2 + V/2)/4`. Board loss is `0.6 * max(costs) + 0.4 * mean(costs)` across all 24 links. Board score is `1/(1+loss)`. Maximize `combined_score`, the arithmetic mean of all board scores. There is no rounding or pass threshold. Geometry and costs are independently recomputed. No score field is accepted from the program.

The 15 mm span and 22.5 mm route scales are round values near upper measurements in two compact controllers. Two layer changes correspond to one excursion and return. The 1.2 mm distance represents one face change. These normalizers and weights are design preferences in this abstraction. They do not certify hardware or signal integrity.
