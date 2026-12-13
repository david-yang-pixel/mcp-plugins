from signoz_mcp.settings import Settings


def test_defaults_match_the_design():
    s = Settings()
    assert (s.max_concurrent_runs, s.queue_limit, s.chunk_concurrency) == (8, 32, 4)
    assert (s.timeout_seconds, s.total_timeout_seconds, s.plain_total_timeout_seconds) == (90, 180, 50)
    assert (s.heartbeat_seconds, s.probe_interval_seconds, s.probe_retry_seconds, s.probe_timeout_seconds) == (15, 30, 5, 5)
    assert (s.breaker_failures, s.server_side_limit) == (3, False)
    assert not hasattr(s, "health_timeout_seconds")
