### Fixed
- `lium up --gpu "RTX 4090"` with no matching node now suggests `lium request 'RTX 4090'`, which runs as printed. Without
  the quotes the command stopped with "unexpected extra argument (4090)".
- `lium templates WORD` with no match says so and no longer reads as if there were no templates at all.
- `lium cp` that fails now also names the way around when one pod can't reach the other: `lium scp -d`, then `lium scp`.
