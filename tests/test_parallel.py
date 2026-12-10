"""Wall time: the n extraction samples and the three LLM branches of cli.analyze run together, not one after another.
Every LLM layer is mocked; the runners sleep so that overlap is measurable."""
import hashlib
import json
import subprocess
import threading
import time
import types

import pytest

from ats_check import cli, jd_reqs, llm
from test_samples import AI_JSON, G, JD_TEXT, SAMPLES, V, cache, fake_claude, go  # noqa: F401  (fixtures)

NAP = 0.2


class Gauge:
    """In-flight call counter that remembers the peak and which kinds ran at the same moment."""

    def __init__(self):
        self.lock, self.now, self.peak, self.pairs, self.first, self.last = threading.Lock(), {}, 0, set(), None, None

    def enter(self, kind):
        with self.lock:
            self.first = self.first or time.monotonic()
            self.now[kind] = self.now.get(kind, 0) + 1
            self.peak = max(self.peak, sum(self.now.values()))
            live = sorted(k for k, v in self.now.items() if v)
            self.pairs |= {(a, b) for a in live for b in live if a < b}

    def leave(self, kind):
        with self.lock:
            self.now[kind] -= 1
            self.last = time.monotonic()


def sample_key(text, i):
    key = hashlib.sha256("\x00".join(["jd", "haiku", jd_reqs.PROMPT_VERSION, text, f"sample={i}"]).encode()).hexdigest()
    return llm.CACHE / "llm" / f"jd-{key[:24]}.json"


# Mutation: ats_check/jd_reqs.py:318-319 replace the ThreadPoolExecutor block with a plain `map(one, range(n))` loop;
#           ats_check/jd_reqs.py:319 collect with as_completed instead of ex.map.
def test_extraction_samples_run_concurrently_and_keep_index_order(cache, monkeypatch):
    g, real = Gauge(), llm.cached_json

    def by_sample(kind, key_parts, prompt, model, refresh=False, runner=None):
        i = int(key_parts[-1].split("=")[1])      # the runner cannot see which sample it serves; the cache key can

        def run(p, m, timeout=300):
            g.enter("jd")
            time.sleep(NAP * (3 - i) / 3)         # sample 0 finishes last: completion order is the reverse of index order, every time
            g.leave("jd")
            return json.dumps(SAMPLES[i])
        return real(kind, key_parts, prompt, model, refresh, run)
    monkeypatch.setattr(llm, "cached_json", by_sample)
    runner = None
    jd = jd_reqs.extract(JD_TEXT, True, G, V, runner=runner, safe=True, samples=3)
    assert g.peak == 3                                                        # all three were in flight together
    by_index = [json.loads(sample_key(JD_TEXT, i).read_text()) for i in range(3)]
    stored = json.loads(next((llm.CACHE / "jdset").glob("*.json")).read_text())
    terms = lambda ds: [sorted(r["term"] for r in d["requirements"]) for d in ds]
    assert terms(stored["samples"]) == terms(by_index)                        # results sit at their sample index, not in completion order
    assert terms(by_index) != terms(by_index[::-1])                           # (the draws differ, so the check can see an order swap)
    seq = jd_reqs.consensus([jd_reqs.from_llm_json(d, G) for d in by_index])  # the consensus a sequential run of those draws gives
    assert stored["consensus"]["requirements"] == seq["requirements"]
    assert [r.term for r in jd.requirements] == [r["term"] for r in seq["requirements"]]
    assert jd.n_samples == 3


# Mutation: ats_check/llm.py:88 drop `with _SELF_CHECK_LOCK:` (call _self_check directly).
def test_selfcheck_runs_the_canary_once_for_concurrent_callers(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "CACHE", tmp_path)
    monkeypatch.setattr(llm, "cli_version", lambda: "9.9.9")
    calls = []

    def runner(prompt, model, timeout=300):
        calls.append(1)
        time.sleep(NAP)
        return '{"fruit": null}'
    out = []
    ts = [threading.Thread(target=lambda: out.append(llm.self_check(runner))) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == [True] * 4 and len(calls) == 1


@pytest.fixture()
def slow_claude(fake_claude, monkeypatch):
    """fake_claude's shim, with each call sleeping and counted by kind (jd / ai / criteria / grade)."""
    g, inner = Gauge(), llm.subprocess.run

    def run(argv, input=None, **kw):
        kind = ("jd" if "extract hiring requirements" in input else "criteria" if "screening criteria" in input
                else "grade" if "qualification grader" in input else "ai")
        g.enter(kind)
        try:
            time.sleep(NAP)
            return inner(argv, input=input, **kw)
        finally:
            g.leave(kind)
    monkeypatch.setattr(llm, "subprocess", types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    return g


# Mutation: ats_check/cli.py:116 ThreadPoolExecutor(max_workers=3) -> max_workers=1.
def test_the_screener_overlaps_extraction_and_the_grader_in_analyze(tmp_path, slow_claude):
    d, _ = go(tmp_path)
    g = slow_claude
    assert d["ai"]["grade"] == "B" and d["jd"]["source"] == "llm" and d["p3"].get("criteria_file")
    assert {("ai", "jd"), ("criteria", "jd"), ("ai", "criteria")} <= g.pairs      # the three branches were in flight together
    assert g.last - g.first < 0.7 * 4 * NAP       # jd, criteria -> grade chain and ai in parallel: ~2 naps, not the 4 of a sequential run


def test_a_failing_extraction_still_lets_the_other_branches_report(tmp_path, fake_claude, monkeypatch):
    """Parity test (not a speed test): an extraction that fails with an LLMError reports as it did sequentially."""
    inner = llm.subprocess.run

    def run(argv, input=None, **kw):
        if "extract hiring requirements" in input:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")
        return inner(argv, input=input, **kw)
    monkeypatch.setattr(llm, "subprocess", types.SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    d, _ = go(tmp_path)
    assert d["jd"]["source"] == "deterministic" and "LLM extraction unavailable" in d["jd"]["warnings"][0]
    assert d["ai"]["grade"] == "B" and d["p3"].get("criteria_file")


# Mutation: ats_check/cli.py:118 `overlap_p3 = not args.recriteria` -> `overlap_p3 = True`.
def test_recriteria_leaves_the_pinned_file_alone_when_another_branch_raises(tmp_path, fake_claude, monkeypatch):
    go(tmp_path)                                                    # pins criteria-<sha>.yaml next to the JD
    pins = sorted(tmp_path.glob("criteria-*.yaml"))
    assert len(pins) == 1
    before = pins[0].read_bytes()

    def boom(*a, **k):
        raise RuntimeError("screener crashed")
    monkeypatch.setattr(cli.ai_mod, "screen", boom)
    with pytest.raises(RuntimeError, match="screener crashed"):
        go(tmp_path, "--recriteria")
    assert pins[0].read_bytes() == before and not list(tmp_path.glob("*.bak"))      # on main the crash came before P3 touched the pin


# Mutation: ats_check/jd_reqs.py:320 `if not ok:` -> `if data is None:`.
def test_a_null_answer_is_not_a_failed_draw(cache):
    """On main a decoded JSON `null` reached from_llm_json and raised there; it was never counted as a failed sample."""
    with pytest.raises(AttributeError):
        jd_reqs.extract(JD_TEXT, True, G, V, runner=lambda p, m, t=300: "null", safe=True, samples=3)
