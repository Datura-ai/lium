### Fixed
- `lium up --gpu "RTX 4090"` with no matching node now suggests `lium request 'NVIDIA GeForce RTX 4090'`, which runs as
  printed. Before, the command stopped at the space in the name, and a short name that covers several GPU types was refused.
- `lium templates WORD` with no match says so and no longer reads as if there were no templates at all.
- `lium cp` that fails now also names the way around when one pod can't reach the other: `lium scp -d`, then `lium scp`.
