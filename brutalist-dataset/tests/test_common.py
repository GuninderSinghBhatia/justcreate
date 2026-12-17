from src.common import RateLimiter, Robots, State


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.slept = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(round(s, 3))
        self.t += s


def test_rate_limiter_one_per_second_per_host():
    c = FakeClock()
    rl = RateLimiter(clock=c.clock, sleep=c.sleep)
    rl.wait("a.com")
    rl.wait("a.com")
    rl.wait("b.com")  # different host: no wait
    assert c.slept == [1.0]


def test_rate_limiter_honours_crawl_delay_but_never_below_1s():
    c = FakeClock()
    rl = RateLimiter(clock=c.clock, sleep=c.sleep)
    rl.set_interval("slow.com", 3)
    rl.set_interval("fast.com", 0.1)
    rl.wait("slow.com"); rl.wait("slow.com")
    rl.wait("fast.com"); rl.wait("fast.com")
    assert c.slept == [3.0, 1.0]


def test_robots_parse_disallow_and_crawl_delay():
    rp = Robots.parse("User-agent: *\nCrawl-delay: 3\nDisallow: /private\n")
    assert rp.can_fetch("JUSTCREATE-dataset-research", "https://x.com/")
    assert not rp.can_fetch("JUSTCREATE-dataset-research", "https://x.com/private/a")
    assert rp.crawl_delay("JUSTCREATE-dataset-research") == 3


def test_robots_specific_agent_block():
    rp = Robots.parse("User-agent: JUSTCREATE-dataset-research\nDisallow: /\n\nUser-agent: *\nDisallow:\n")
    assert not rp.can_fetch("JUSTCREATE-dataset-research", "https://x.com/")
    assert rp.can_fetch("OtherBot", "https://x.com/")


def test_state_roundtrip(tmp_path):
    s = State(tmp_path / "state.sqlite")
    s.set("fetch", "a.com", "ok")
    s.set("fetch", "b.com", "dead", "ERR_NAME_NOT_RESOLVED")
    s.set("fetch", "a.com", "ok", "again")
    assert s.get("fetch", "a.com") == "ok"
    assert s.get("fetch", "c.com") is None
    assert s.counts("fetch") == {"ok": 1, "dead": 1}
    assert s.counts("fetch", ["b.com"]) == {"dead": 1}
