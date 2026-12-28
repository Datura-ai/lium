### Added
- `lium provider node add --tier secure|flex|spot` picks the tier of a new node, and `lium provider node set-tier NODE_ID TIER`
  changes it later. Without `--tier` nothing changes: a new node starts on Spot.
