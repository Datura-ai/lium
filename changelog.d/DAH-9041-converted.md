### Changed
- `lium ls` shows a card listed as `A100 40GB (converted CMP 170HX)` or `A100 80GB (converted CMP 170HX)` as `A100-CONVERTED`. `--gpu A100` does not pick it; `--gpu A100-CONVERTED` and `--gpu 170HX` do.
