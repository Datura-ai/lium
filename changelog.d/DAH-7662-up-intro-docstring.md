### Changed
- `Lium.up` docstring, `expected_intro_price_per_gpu_hour`: the API checks the quoted intro price on your first rental of the node only, and refuses with `price_changed` when the intro is gone or is now over one cent higher. If you rented the node before, the quote is not checked and the rent starts at the node's regular price.
