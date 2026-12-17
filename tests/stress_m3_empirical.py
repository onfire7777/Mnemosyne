"""Historical stress entry point. The cases now run as collected regression tests."""

if __package__:
    from .stress_m3_challenger_probes import run_probes
else:
    from stress_m3_challenger_probes import run_probes


def run_tests():
    result = run_probes()
    return {"passed": result["passed"], "defects_found": result["failed"], "findings": []}


if __name__ == "__main__":
    raise SystemExit(bool(run_tests()["defects_found"]))
