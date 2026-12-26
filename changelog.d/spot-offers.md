### Added
- `lium ls --tier spot` also lists Secure nodes that their provider offers as Spot too, at the Spot price, as lium.io's Spot tab does. Their id ends in `:spot`; `lium up <id>` (or the row number) rents them as Spot at that price. The plain id still rents them as Secure.
- SDK: `ExecutorInfo.spot_price_per_gpu` and `ExecutorInfo.spot_offer()`; `Lium.up(executor_id="<id>:spot")` rents the offer.
