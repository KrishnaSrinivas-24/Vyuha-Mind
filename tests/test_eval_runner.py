from evals.run import _ok_llm_calls


def test_ok_llm_calls_counts_across_suites():
    out = {"suites": {
        "prd": {"llm": {"outcomes": {"ok": 3, "rate_limited": 1}}},
        "latency": {"llm_outcomes": {"ok": 5, "skipped_breaker_open": 2}},
    }}
    assert _ok_llm_calls(out) == 8


def test_all_rate_limited_counts_as_zero():
    out = {"suites": {"prd": {"llm": {"outcomes": {"rate_limited": 40}}}, "latency": {"llm_outcomes": {"rate_limited": 24}}}}
    assert _ok_llm_calls(out) == 0
