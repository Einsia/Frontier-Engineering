# Measured comparisons

The shipped starter returns the supplied feasible legacy layout: 0.6447560241540657. A previously registered offline design scored 0.6936525678753263. Two recorded candidate programs each reached 0.7225937017302877 within 90 seconds on the recorded host; they therefore **exceeded**, rather than failed, that reference. The accompanying paired_router.py is the first candidate, included as a reproducible comparator. Results are continuous optimization measurements, not proof that current models cannot solve the task. An optimistic relaxation gives a mean score ceiling of 0.7581822608658393; it is not a demonstrated feasible optimum.

Run `python verification/evaluator.py baseline/paired_router.py` from the task directory. Hardware-dependent timing may vary.
