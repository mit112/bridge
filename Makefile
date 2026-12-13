# The named gate. `make check` is what "green" means for this repo -- not a
# subset of the suite, and not "the tests I happened to run".
.PHONY: check mutate mutate-selftest

check:
	uv run --extra dev pytest -q

# The falsification harness: mutate the implementation and confirm the tests
# that claim to guard it actually fail. `tools/mutate.py` runs the
# harness-selftest spec first and asserts its verdicts (one CAUGHT, one
# SURVIVED) -- a harness that can no longer tell the difference fails here
# instead of silently reporting every other spec green. It then loops every
# other spec without stopping at the first survivor, so one unguarded
# behaviour never hides the others.
mutate:
	@uv run python tools/mutate.py

# Just the harness self-check: fast enough to gate CI's required `test` job.
# Exits 0 only when the self-test produces "1 caught / 1 survived".
mutate-selftest:
	@uv run python tools/mutate.py --selftest
