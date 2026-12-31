# Gate-loop routing

Joint placement and paired routing on four original, discrete six-layer controller layouts. Each layout has four driver footprints with alternative sites, split routing resources and 24 dedicated gate and return pairs. The starter retains the legal layout supplied by a legacy design. The objective rewards reductions in the largest loop cost and the board-wide mean.

Read [Task.md](Task.md) for the full interface, exclusions and geometric score. The evaluator uses the repository's isolated candidate runner. Linux user namespaces and Bubblewrap are required. The runtime uses the standard Python, NumPy and SciPy environment.

Run from this benchmark directory.

```sh
python verification/evaluator.py scripts/init.py
```

Run from the repository root for the unified evaluation.

```sh
python -m frontier_eval task=unified task.benchmark=ElectronicDesignAutomation/gate_loop_routing algorithm=openevolve algorithm.iterations=0
```

`metrics.json` contains the aggregate score. `measurements.json` contains span, both channel lengths, via counts, separation and loss for every loop.

## Scope and provenance

The geometry, routing masks, pad assignments and incumbent paths are original integer-grid fixtures. Practical scale was informed by measurements of the [OpenESC 20x20 rev3.4](https://github.com/OpenDrone-hw/OpenESC-20x20/tree/rev3.4/hardware) and [OpenESC 30x30](https://github.com/OpenDrone-hw/OpenESC-30x30/tree/08bbc090f69531da435ef746a1d72a723958683f/hardware) designs. Across 24 outputs per board the largest observed planar pin spans were 14.87 and 13.98 mm and the longest gate paths were 19.91 and 22.30 mm, respectively. These are descriptive measurements. Neither design file nor any reference routing from those projects is distributed here.

The fixtures approximate global resource planning. Manufacturing rules, detailed trace widths, the shape of each pad, field extraction, thermal analysis and transient performance remain outside this model.
