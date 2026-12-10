"""Verdict thresholds, coverage arithmetic and the years gate: the numbers the user is shown."""
import pytest

from ats_check import fields as fd
from ats_check import jd_reqs as jr
from ats_check import match as m
from ats_check import score

G, _ = jr.load_synonyms()


class H:
    checks: list = []


class HFail(H):
    class C:
        status, title = "FAIL", "Contact in header"
    checks = [C()]


def row(i, text, status, level="basic", screenable=True):
    return {"id": i, "text": text, "level": level, "screenable": screenable, "status": status}


def p3(band, *rows):
    return {"band": band, "rows": list(rows)}


AB = p3("A/B band", row("c1", "Python", "met"))
CD = p3("C/D band", row("c1", "Python", "met"), row("c2", "Kubernetes", "not_met"), row("c3", "Terraform", "not_met"),
        row("c4", "Go", "not_met"), row("c5", "Rust", "not_met"), row("c6", "Nice to have", "not_met", level="preferred"))
UNCLEAR = p3("band undecided", row("c1", "Python", "met"), row("c2", "Kubernetes", "partial"), row("c3", "Terraform", "undecided"))
RISK = {"kind": "degree", "status": "risk", "note": "no degree", "requirement": "x"}


def verdict(p, kos=(), h=None):
    return score.verdict(h or H(), list(kos), p, None)


@pytest.mark.parametrize("p,label", [
    (AB, "QUALIFICATIONS SHOWN"),
    (CD, "QUALIFICATIONS MISSING"),
    (UNCLEAR, "QUALIFICATIONS UNCLEAR"),
    ({"skipped": "--no-llm"}, "PARSE OK, NOT GRADED"),
    ({"error": "criteria step failed: x"}, "PARSE OK, NOT GRADED"),
    (None, "PARSE OK, NOT GRADED"),
])
def test_verdict_label_follows_the_p3_band(p, label):
    assert verdict(p)["label"] == label


def test_verdict_names_the_basic_criteria_behind_the_band():
    v = verdict(CD)
    assert v["band"] == "C/D band"
    assert all(t in v["why"] for t in ("Kubernetes", "Terraform", "Go")) and "Rust" not in v["why"] and "Nice to have" not in v["why"]   # up to 3, basic only
    w = verdict(UNCLEAR)["why"]
    assert "Kubernetes" in w and "Terraform" in w and "Python" not in w
    assert "--no-llm" in verdict({"skipped": "--no-llm"})["why"] and "criteria step failed" in verdict({"error": "criteria step failed: x"})["why"]
    assert verdict({"skipped": "--no-llm"})["band"] is None


def test_parse_fail_outranks_a_qualification_band():
    assert verdict(CD, h=HFail())["label"] == "FIX PARSING FIRST" and verdict(AB, h=HFail())["label"] == "FIX PARSING FIRST"


def test_a_knockout_risk_outranks_an_ab_band():
    assert verdict(AB, [RISK])["label"] == "KNOCK-OUT RISK"


@pytest.mark.parametrize("status", ["review", "unknown"])
def test_ab_band_is_held_while_the_years_gate_is_open(status):
    ko = {"kind": "years", "status": status, "requirement": "5+ years software development", "note": "cannot tell"}
    assert verdict(AB, [ko])["label"] == "QUALIFICATIONS SHOWN, YEARS TO CHECK"
    assert verdict(CD, [ko])["label"] == "QUALIFICATIONS MISSING"                      # only the SHOWN label is held back
    assert verdict(AB, [{**ko, "status": "ok"}])["label"] == "QUALIFICATIONS SHOWN"


def test_not_graded_reasons_are_distinct():
    ran = {"band": "no basic screenable criteria", "rows": []}
    assert verdict(ran)["label"] == "PARSE OK, NOT GRADED" and "no basic screenable criterion" in verdict(ran)["why"]
    assert "did not run" not in verdict(ran)["why"] and "failed" in verdict({"error": "boom"})["why"] and "skipped" in verdict({"skipped": "--no-llm"})["why"]


def test_a_qualification_fix_never_certifies_the_claim():
    # a master id on a not_met row comes from a minority partial quote; it does not prove the full criterion
    traced = p3("C/D band", {**row("c1", "Kubernetes", "not_met"), "master_id": "KPE-01"})
    assert score.build_fixes(H(), [], [], traced)[0]["truthful"] is False
    assert score.build_fixes(H(), [], [], CD)[0]["truthful"] is False


def test_a_basic_not_met_criterion_becomes_a_qualification_fix():
    fixes = score.build_fixes(H(), [], [], CD)
    q = [f for f in fixes if f["kind"] == "qualification"]
    assert [f["term"] for f in q] == ["c2", "c3", "c4", "c5"]                           # basic only; the preferred one is not a fix
    assert q[0]["value"] == 300 and q[0]["truthful"] is False                  # no master evidence on the row
    assert q[0]["action"] == 'Show "Kubernetes" in a role bullet if the master supports it'
    assert not [f for f in score.build_fixes(H(), [], [], {"skipped": "--no-llm"}) if f["kind"] == "qualification"]


# ---- coverage counts
RESUME = "Jane Q. Example\nEngineer\nSan Francisco, CA · j@example.com\nEXPERIENCE\nEngineer, Acme  Jan 2022 – Present\n• Built pgvector search.\nSKILLS\nPython, Go, Docker\n"


def results(reqs, master=None):
    from ats_check.master import load
    return list(m.match(jr.JD(requirements=reqs), fd.parse(RESUME), load(master) if master else None, G))


def test_coverage_counts_found_and_achievable():
    from mk import bank
    reqs = [jr.Requirement("pgvector", [], "tool", "required"), jr.Requirement("Terraform", [], "tool", "required")]
    c = m.coverage(results(reqs))
    assert (c["required_found"], c["required_total"]) == (1, 2) and c["required_achievable"] == c["required"]
    c = m.coverage(results(reqs, bank("Led Terraform migrations.")))
    assert c["required_found"] == 1 and c["required_achievable"] > c["required"]     # one true addition


# ---- years gate (audit M4)
YEARS_RESUME = ("Jane Q. Example\nEngineer\nSan Francisco, CA · j@example.com\nEXPERIENCE\n"
                "Engineer, Acme  Jan 2025 – Present\n• Built web applications.\n"
                "Event Producer, Fest  Jan 2009 – Dec 2025\n• Produced festivals and events.\nSKILLS\nPython, Go, Docker\n")


def gate(area, mn=5):
    return m.knockouts(jr.JD(knockouts={"years": [{"min": mn, "area": area}]}), fd.parse(YEARS_RESUME), YEARS_RESUME, None, G)[0]


def test_years_of_an_area_are_not_resolved_from_the_career_span():
    k = gate("software development")
    assert k["status"] == "review" and "cannot tell" in k["note"]      # 2009 events job must not count as software development


def test_years_are_measured_on_the_entries_about_the_area():
    assert gate("events")["status"] == "ok"                            # 2009-2025 entries are about events
    k = gate("web applications")
    assert k["status"] == "risk" and "2025" in k["note"]               # only the 2025 role names it


def test_years_without_an_area_use_the_whole_career_and_stay_a_human_call():
    assert gate("", 5)["status"] == "review" and gate("", 30)["status"] == "risk"


def test_no_dates_means_unknown():
    P = fd.parse("Jane Q. Example\nEngineer\nSan Francisco, CA · j@example.com\nSKILLS\nPython, Go, Docker\n")
    assert m.knockouts(jr.JD(knockouts={"years": [{"min": 5, "area": "x"}]}), P, "", None, G)[0]["status"] == "unknown"


def test_degree_regex_needs_word_boundaries():
    assert jr._knockouts("We build distributed systems. Engineers must own delivery.")["degree"] is None
    assert jr._knockouts("Latency under 100 ms; our teams move fast.")["degree"] is None
    assert jr._knockouts("BS in Computer Science required.")["degree"]["required"] is True


def test_years_come_from_bullets_not_from_a_header_that_names_the_area():
    k = m.knockouts(jr.JD(knockouts={"years": [{"min": 5, "area": "Acme"}]}), fd.parse(YEARS_RESUME), YEARS_RESUME, None, G)[0]
    assert k["status"] == "review"                                     # 'Acme' is only in a role header


def test_a_compound_area_is_a_list_of_alternatives():
    assert gate("quantum physics, events or yoga")["status"] == "ok"   # only 'events' is in a bullet; 2009-2025
