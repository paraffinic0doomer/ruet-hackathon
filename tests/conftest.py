import os

# Tests exercise the exact gap_timeout_ms logic, without the production network tolerance.
os.environ.setdefault("NW_GAP_SLACK", "0")
