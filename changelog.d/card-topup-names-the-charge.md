### Fixed
- `lium topup card` names what the card is charged, the 3% card fee included, in the question, the `--json` refusal and the result: `-a 50` charges $51.50.
- `lium up --no-ssh` prints the pod's ssh command once the pod is ready. Before, a script saw only "Pod … ready" and no address.
- Help and docs: `lium topup card` is live on lium.io and no longer called unreleased, a payment through `lium topup link` does not save the card, a billing key can also transfer credit, and `lium audit` no longer blames the server for a refused key.
