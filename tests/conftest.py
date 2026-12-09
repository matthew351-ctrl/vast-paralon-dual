"""Every Controller in the tests waits on no real clock: the spot pause's
wait (v0.11.0) sleeps through engine.DEFAULT_SLEEP, a no-op here; tests
that time it pass their own `sleep`."""

from vpdual import engine

engine.DEFAULT_SLEEP = lambda _s: None
