# NBIS deadline reentry experiment

Exploratory offline model only. The accepted V0 source is byte-for-byte retained
in `v0_model.py`. V1 copies only its simulation function, adding a gate after
`SESSION_DEADLINE` flat. Production strategy, collectors and Session DB are untouched.

V1 requires a valid net signal strictly below 6 bp followed by a later valid
signal at least 6 bp. Equality remains high. A valid low at the closing quote
counts; the model's existing no-same-minute-entry rule still applies. Missing
quotes never count as low. Crossing re-enables proposals, and next-minute fills
still need their original revalidation and calendar boundary checks.

The gate checkpoint preserves wait state; it is not a full model/runtime resume
implementation. This CLI always replays the complete frozen timeline into a fresh
directory. A process interruption is not permission to resume mid-window with an
empty gate or position. Partial output is not a finished experiment.

```
python -m tools.nbis_reentry_experiment --market-zip exports/entropy-market-data-20261019-124235-BJT.zip --baseline-results .web/offline-model-review/input/results --output .web/nbis-reentry-experiment/a-fresh-run
python -m pytest tests/test_nbis_reentry_experiment.py -q
```

The market ZIP hash and the two accepted V0 result files are checked. The rules,
implementation hashes and freeze timestamp are written before replay. Hypothetical
capital is fixed at $30 per candidate, not a live funding instruction. No parameter
search, new live/PAPER session, network, secrets or database access.

Blocked proposals are qualified **flat** proposal minutes that V1 rejects before
the model send boundary. They are not independent events or actual orders, and
must not be equated to that many avoided trades. Cycles are recomputed in time;
V1 results are not a profitable subset of V0. Reports retain all cycles, sampled
equity, missing quote periods and open-tail status. Funding-after results remain
unknown. The model retains all original atomic BBO fill and missing risk-limit
assumptions.
