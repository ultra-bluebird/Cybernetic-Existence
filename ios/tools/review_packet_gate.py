#!/usr/bin/env python3
"""Claim-evidence closure gate for the App Store review packet. Python 3.12, standard library only.

The review packet tool has separate commands (render, lint, checklist) whose exit codes can disagree. This gate joins them
into one verdict and adds the checks none of them make:

  vocabulary   every status, severity and flag comes from a closed set, so a typo cannot slip through as "not missing".
  references   every template field, waiver, checklist need and source link points at something that exists.
  waivers      a lint waiver is legitimate only while its scope fact is confirmed and its needed checklist items are done;
               a waiver may not cover the phrases listed in its must_not_waive probes.
  negations    a hit that the lint downgrades because of a nearby "no" or "not" must be accepted by a person, by the full
               sentence. A negation separated from the hit by "and", "but" or similar is counted from the start (it is the
               pattern behind "does not hold funds and lets people swap tokens").
  evidence     a done checklist item resting on guideline text that is only a secondary quote or unconfirmed needs an
               accepted_risk note; a done item with no linked guideline needs no_guideline; a confirmed fact needs evidence
               and a confirmed_on date; a source not checked recently, or never dated, counts against readiness.

Distance to ready:   D = T + B + W + N + V + X          (draft)
                     D = ... + E + A + U + S + K        (final)
  T template facts not confirmed         B open blockers                       W waivers resting on an unconfirmed scope fact
  N open non-blocking items a waiver needs                V lint violations outside the declared scope
  X negations that cross a clause and are not accepted    E other negations not accepted
  A done items on weak guideline text without accepted_risk     U done items with no linked guideline and no no_guideline
  S sources undated or older than the allowed age         K confirmed facts without evidence or confirmed_on
Ready means D = 0 and no structural errors.

Optional packet fields: guideline_sources[].checked_on (YYYY-MM-DD) and basis, checklist[].sources (list of source ids; an
empty list is allowed with no_guideline true), checklist[].accepted_risk, facts[].evidence and confirmed_on,
lint_rules[].must_not_waive (list of texts), accepted_phrases [{"rule", "sentence", "reason"}].
Without checklist[].sources an item is linked to every source id that appears as a whole token in its guideline text.

Exit codes: 0 distance is zero, 1 obligations remain, 2 the packet is structurally invalid.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import pathlib
import re
import sys
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
try:
    import review_packet_tool as base
except ImportError as exc:
    raise SystemExit("review_packet_tool.py must be in the same folder as this script") from exc

FACT_STATUSES = {"missing", "design_intent", "confirmed"}
SOURCE_STATUSES = {"verified_primary", "verified_primary_snippet", "verified_primary_summary", "secondary_quote", "unverified_current"}
WEAK_SOURCES = {"secondary_quote", "unverified_current"}
CHECK_STATUSES = {"open", "done"}
SEVERITIES = {"high", "medium", "low"}
BOUNDARY = r"(?<![0-9A-Za-z.]){}(?![0-9A-Za-z])"


def issue(level: str, code: str, subject: str, message: str) -> dict[str, str]:
    return {"level": level, "code": code, "subject": subject, "message": message}


def parse_date(text: Any) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(text))
    except ValueError:
        return None


def structural_issues(packet: dict[str, Any]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    facts, checklist = packet["facts"], packet["checklist"]
    source_ids = [s["id"] for s in packet["guideline_sources"]]
    check_ids = [c["id"] for c in checklist]
    for name, fact in facts.items():
        if fact.get("status") not in FACT_STATUSES:
            found.append(issue("error", "bad_fact_status", name, f"status {fact.get('status')!r} is not one of {sorted(FACT_STATUSES)}"))
        if "value" not in fact:
            found.append(issue("error", "fact_without_value", name, "no value key"))
        elif fact.get("status") == "confirmed" and fact["value"] in (None, ""):
            found.append(issue("error", "confirmed_without_value", name, "confirmed facts need a value"))
        if name.startswith("scope_") and not isinstance(fact.get("value"), bool):
            found.append(issue("error", "scope_not_boolean", name, "scope facts must be true or false"))
        if "confirmed_on" in fact and parse_date(fact["confirmed_on"]) is None:
            found.append(issue("error", "bad_date", name, "confirmed_on must be YYYY-MM-DD"))
    for source in packet["guideline_sources"]:
        if source.get("status") not in SOURCE_STATUSES:
            found.append(issue("error", "bad_source_status", source["id"], f"status {source.get('status')!r} is not recognised"))
        if "checked_on" in source and parse_date(source["checked_on"]) is None:
            found.append(issue("error", "bad_date", source["id"], "checked_on must be YYYY-MM-DD"))
    for label, ids in (("source", source_ids), ("checklist", check_ids)):
        for value in sorted({v for v in ids if ids.count(v) > 1}):
            found.append(issue("error", "duplicate_id", value, f"duplicate {label} id"))
    for item in checklist:
        if item.get("status") not in CHECK_STATUSES:
            found.append(issue("error", "bad_check_status", item["id"], f"status {item.get('status')!r} is not open or done"))
        if not isinstance(item.get("blocker"), bool):
            found.append(issue("error", "blocker_not_boolean", item["id"], "blocker must be true or false"))
        for ref in item.get("sources", []):
            if ref not in source_ids:
                found.append(issue("error", "dangling_source", item["id"], f"source {ref!r} does not exist"))
    rule_ids = [r["id"] for r in packet["lint_rules"]]
    for rule in packet["lint_rules"]:
        if rule.get("severity") not in SEVERITIES:
            found.append(issue("error", "bad_severity", rule["id"], f"severity {rule.get('severity')!r} is not high, medium or low"))
        try:
            re.compile(rule["pattern"])
        except re.error as exc:
            found.append(issue("error", "bad_pattern", rule["id"], str(exc)))
        scope = rule.get("scope_fact")
        if scope and scope not in facts:
            found.append(issue("error", "dangling_scope_fact", rule["id"], f"scope fact {scope!r} does not exist"))
        if scope and not scope.startswith("scope_"):
            found.append(issue("error", "bad_scope_name", rule["id"], "scope fact names must start with scope_"))
        for need in rule.get("needs", []):
            if need not in check_ids:
                found.append(issue("error", "dangling_need", rule["id"], f"needs {need!r}, which is not a checklist item"))
    for name in base.template_fields(packet["notes_template"]):
        if name not in facts:
            found.append(issue("error", "undefined_template_fact", name, "the template uses a fact the packet does not define"))
    for entry in packet.get("accepted_phrases", []):
        if entry.get("rule") not in rule_ids:
            found.append(issue("error", "dangling_accepted_rule", str(entry.get("rule")), "accepted phrase names a rule that does not exist"))
        if not entry.get("sentence") or not entry.get("reason"):
            found.append(issue("error", "accepted_phrase_incomplete", str(entry.get("rule")), "an accepted phrase needs the full sentence and a reason"))
    for rule in packet["lint_rules"]:
        if not rule.get("scope_fact") or not rule.get("must_not_waive"):
            continue
        for probe in rule["must_not_waive"]:
            for hit in base.lint_packet(packet, {"notes": probe, "description": probe}):
                if hit["rule"] == rule["id"] and hit["state"] == "in_scope":
                    found.append(issue("error", "waiver_too_broad", rule["id"], f"the waiver would cover {probe!r}, which must stay a finding"))
    return found


def link_sources(item: dict[str, Any], source_ids: list[str]) -> tuple[list[str], str]:
    if "sources" in item:
        return list(item["sources"]), "explicit"
    text = item["guideline"]
    return [s for s in source_ids if re.search(BOUNDARY.format(re.escape(s)), text, re.I)], "inferred"


STRUCTURAL_CODES = {"bad_fact_status", "fact_without_value", "confirmed_without_value", "scope_not_boolean", "bad_date", "bad_source_status",
                    "duplicate_id", "bad_check_status", "blocker_not_boolean", "dangling_source", "bad_severity", "bad_pattern",
                    "dangling_scope_fact", "bad_scope_name", "dangling_need", "undefined_template_fact", "dangling_accepted_rule",
                    "accepted_phrase_incomplete", "waiver_too_broad"}


def evaluate(packet: dict[str, Any], stage: str, today: dt.date, max_age_days: int) -> dict[str, Any]:
    final = stage == "final"
    level = "error" if final else "warning"
    issues = structural_issues(packet)
    facts, checklist = packet["facts"], {c["id"]: c for c in packet["checklist"]}
    fields = base.template_fields(packet["notes_template"])
    scope_names = {r["scope_fact"] for r in packet["lint_rules"] if r.get("scope_fact")}
    used = set(fields) | scope_names
    for name in facts:
        if name not in used:
            issues.append(issue("warning", "orphan_fact", name, "no template field or waiver uses this fact, so nothing ever requires it"))
    template_unconfirmed = [n for n in fields if n in facts and (facts[n].get("status") != "confirmed" or facts[n].get("value") in (None, ""))]
    open_blockers = [c for c in checklist.values() if c["blocker"] and c["status"] != "done"]
    illegitimate, needs_open = [], set()
    for rule in packet["lint_rules"]:
        fact = facts.get(rule.get("scope_fact", ""))
        if fact and fact.get("value") is True:
            if fact.get("status") != "confirmed":
                illegitimate.append(rule["id"])
                issues.append(issue(level, "waiver_unconfirmed", rule["id"], f"waiver rests on scope fact {rule['scope_fact']!r} whose status is {fact.get('status')!r}"))
            for need in rule.get("needs", []):
                item = checklist.get(need)
                if item and item["status"] != "done" and not item["blocker"]:
                    needs_open.add(need)
    notes, _ = base.render(packet, False)
    found = base.lint_packet(packet, {"notes": notes or "", **packet.get("metadata_drafts", {})})
    violations = [f for f in found if f["state"] == "violation"]
    accepted = {(a["rule"], base.normalize_sentence(a["sentence"])) for a in packet.get("accepted_phrases", []) if a.get("rule") and a.get("sentence") and a.get("reason")}
    negated = [f for f in found if f["state"] == "negated"]
    unaccepted = [f for f in negated if (f["rule"], f["sentence"]) not in accepted]
    seen = {(f["rule"], f["sentence"]) for f in negated}
    for key in sorted(accepted - seen):
        issues.append(issue("warning", "accepted_phrase_unused", key[0], f"no current finding matches the accepted sentence {key[1]!r}; remove it or re-check the text"))
    crossing = [f for f in unaccepted if f["crosses_clause"]]
    plain = [f for f in unaccepted if not f["crosses_clause"]]
    for f in crossing:
        issues.append(issue("error", "negation_crosses_clause", f["rule"], f"'{f['text']}' in {f['field']}: the negation is in an earlier clause; read the sentence: {f['sentence']!r}"))
    for f in plain:
        issues.append(issue(level, "negation_unreviewed", f["rule"], f"'{f['text']}' in {f['field']} was downgraded by a nearby negation; a person must accept the full sentence"))
    source_status = {s["id"]: s["status"] for s in packet["guideline_sources"]}
    weak_done, unlinked_done, unlinked = [], [], []
    for item in checklist.values():
        refs, _ = link_sources(item, list(source_status))
        if not refs:
            unlinked.append(item["id"])
        if item["status"] == "done":
            if not refs and not item.get("no_guideline"):
                unlinked_done.append(item["id"])
                issues.append(issue(level, "done_without_guideline", item["id"], "marked done but linked to no guideline source; link one or set no_guideline"))
            if any(source_status.get(r) in WEAK_SOURCES for r in refs) and not item.get("accepted_risk"):
                weak_done.append(item["id"])
                issues.append(issue(level, "done_on_weak_text", item["id"], "marked done while a linked guideline is only a secondary quote or unconfirmed; add accepted_risk or confirm the text"))
    stale = []
    for source in packet["guideline_sources"]:
        checked = parse_date(source.get("checked_on")) if source.get("checked_on") else None
        if checked is None:
            stale.append(source["id"])
            issues.append(issue(level, "source_undated", source["id"], "no checked_on date"))
        elif (today - checked).days > max_age_days:
            stale.append(source["id"])
            issues.append(issue(level, "source_stale", source["id"], f"checked {(today - checked).days} days ago, limit {max_age_days}"))
    no_evidence = [n for n in used if n in facts and facts[n].get("status") == "confirmed"
                   and (not facts[n].get("evidence") or parse_date(facts[n].get("confirmed_on")) is None)]
    for name in sorted(no_evidence):
        issues.append(issue(level, "confirmed_without_evidence", name, "a confirmed fact needs an evidence note and a confirmed_on date"))
    components = {"T_template_unconfirmed": len(template_unconfirmed), "B_open_blockers": len(open_blockers),
                  "W_waivers_unconfirmed": len(illegitimate), "N_needs_open_nonblocking": len(needs_open),
                  "V_lint_violations": len(violations), "X_negations_crossing_clause": len(crossing)}
    if final:
        components.update({"E_negations_unaccepted": len(plain), "A_done_on_weak_text": len(weak_done), "U_done_without_guideline": len(unlinked_done),
                           "S_sources_stale_or_undated": len(stale), "K_confirmed_without_evidence": len(no_evidence)})
    for f in violations:
        issues.append(issue("error", "lint_violation", f["rule"], f"'{f['text']}' in {f['field']} (guideline {f['guideline']})"))
    distance = sum(components.values())
    structural = sum(1 for i in issues if i["level"] == "error" and i["code"] in STRUCTURAL_CODES)
    return {"stage": stage, "today": today.isoformat(), "components": components, "distance": distance,
            "structural_errors": structural, "ready": distance == 0 and structural == 0,
            "source_links": {"items": len(checklist), "unlinked": unlinked}, "issues": issues}


def print_report(report: dict[str, Any]) -> None:
    print(f"stage: {report['stage']}   date: {report['today']}")
    for key, value in report["components"].items():
        print(f"  {key:30s} {value}")
    print(f"distance to ready: {report['distance']}   structural errors: {report['structural_errors']}")
    links = report["source_links"]
    print(f"checklist items with no linked guideline source: {len(links['unlinked'])} of {links['items']} {links['unlinked']}")
    counts: dict[str, int] = {}
    for item in report["issues"]:
        counts[item["code"]] = counts.get(item["code"], 0) + 1
    print("issues by code:", counts or "none")
    for item in report["issues"]:
        if item["code"] in STRUCTURAL_CODES or item["code"] in ("orphan_fact", "negation_crosses_clause", "lint_violation", "accepted_phrase_unused"):
            print(f"  [{item['level']}] {item['code']} {item['subject']}: {item['message']}")
    print("VERDICT: " + ("READY" if report["ready"] else "NOT READY"))


def cmd_check(args: argparse.Namespace) -> int:
    packet = base.load_packet(args.packet)
    today = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    report = evaluate(packet, args.stage, today, args.max_source_age_days)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_report(report)
    return 2 if report["structural_errors"] else (0 if report["distance"] == 0 else 1)


def mini() -> dict[str, Any]:
    return {"schema": "x", "as_of": "2026-11-30",
            "guideline_sources": [{"id": "S1", "status": "verified_primary", "summary": "s", "checked_on": "2026-11-20"}],
            "facts": {"a": {"value": "x", "status": "confirmed", "evidence": "checked the build", "confirmed_on": "2026-11-25"},
                      "scope_x": {"value": True, "status": "confirmed", "evidence": "product decision", "confirmed_on": "2026-11-25"}},
            "notes_template": "A {a}.", "metadata_drafts": {},
            "lint_rules": [{"id": "r", "pattern": "\\bswap\\b", "guideline": "g", "severity": "high", "why": "w",
                            "scope_fact": "scope_x", "waivable_in": ["*"], "needs": ["C1"]}],
            "checklist": [{"id": "C1", "guideline": "S1", "requirement": "r", "blocker": True, "status": "done", "evidence": "e"}]}


def cmd_selftest(_: argparse.Namespace) -> int:
    today = dt.date(2026, 11, 30)
    run = lambda p, stage="final": evaluate(p, stage, today, 60)
    codes = lambda r: {i["code"] for i in r["issues"]}
    assert run(mini())["ready"] and run(mini())["distance"] == 0
    p = mini(); p["facts"]["a"]["status"] = "confirmd"
    assert run(p)["structural_errors"] >= 1 and not run(p)["ready"]
    p = mini(); p["lint_rules"][0]["needs"] = ["C9"]
    assert "dangling_need" in codes(run(p))
    p = mini(); p["facts"]["scope_x"]["status"] = "design_intent"
    assert run(p, "draft")["components"]["W_waivers_unconfirmed"] == 1 and not run(p)["ready"]
    p = mini(); p["facts"]["scope_x"]["value"] = "yes"
    assert "scope_not_boolean" in codes(run(p))
    p = mini(); p["notes_template"] = "No swap here. A {a}."
    assert run(p)["components"]["E_negations_unaccepted"] == 1 and not run(p)["ready"]
    p["accepted_phrases"] = [{"rule": "r", "sentence": "No swap here", "reason": "plain negation, read in context"}]
    assert run(p)["ready"], run(p)["components"]
    p = mini(); p["notes_template"] = "The app does not hold funds and lets people swap. A {a}."
    assert run(p, "draft")["components"]["X_negations_crossing_clause"] == 1 and run(p, "draft")["distance"] == 1
    p["accepted_phrases"] = [{"rule": "r", "sentence": "The app does not hold funds and lets people swap", "reason": "reviewed: this really is two claims"}]
    assert run(p)["components"]["X_negations_crossing_clause"] == 0
    p = mini(); p["notes_template"] = "No swap here. The app does not hold funds and lets people swap. A {a}."
    p["accepted_phrases"] = [{"rule": "r", "sentence": "No swap here", "reason": "plain negation"}]
    r = run(p)
    assert r["components"]["E_negations_unaccepted"] == 0 and r["components"]["X_negations_crossing_clause"] == 1, "accepting one sentence must not accept another"
    p["accepted_phrases"].append({"rule": "r", "sentence": "gone sentence", "reason": "stale"})
    assert "accepted_phrase_unused" in codes(run(p))
    p = mini(); p["accepted_phrases"] = [{"rule": "r", "sentence": "x"}]
    assert "accepted_phrase_incomplete" in codes(run(p))
    inside = base.lint_text("The bridge transfer with sample data, so no tokens are needed.", [{"id": "t", "pattern": "\\bbridge\\b.{0,40}\\btokens\\b", "guideline": "g", "severity": "high", "why": "w"}])
    assert inside[0]["negated"] and not inside[0]["crosses_clause"]
    p = mini(); p["guideline_sources"][0]["checked_on"] = "2026-01-01"
    assert run(p)["components"]["S_sources_stale_or_undated"] == 1 and run(p, "draft")["ready"]
    p = mini(); del p["guideline_sources"][0]["checked_on"]
    assert run(p)["components"]["S_sources_stale_or_undated"] == 1
    p = mini(); p["guideline_sources"][0]["status"] = "secondary_quote"
    assert run(p)["components"]["A_done_on_weak_text"] == 1
    p["checklist"][0]["accepted_risk"] = "Apple page unreadable; counsel reviewed the quoted text"
    assert run(p)["components"]["A_done_on_weak_text"] == 0
    p = mini(); p["guideline_sources"] = [{"id": "2.4.2", "status": "verified_primary", "summary": "s", "checked_on": "2026-11-20"},
                                          {"id": "4.2", "status": "secondary_quote", "summary": "s", "checked_on": "2026-11-20"}]
    p["checklist"][0]["guideline"] = "2.4.2"
    assert link_sources(p["checklist"][0], ["2.4.2", "4.2"])[0] == ["2.4.2"]
    assert run(p)["components"]["A_done_on_weak_text"] == 0, "4.2 is not inside 2.4.2"
    p = mini(); p["checklist"][0]["guideline"] = "unlisted topic"
    assert run(p)["components"]["U_done_without_guideline"] == 1
    p["checklist"][0]["no_guideline"] = True
    assert run(p)["components"]["U_done_without_guideline"] == 0
    p = mini(); p["checklist"][0]["sources"] = ["S9"]
    assert "dangling_source" in codes(run(p))
    p = mini(); p["checklist"][0]["status"] = "open"
    assert run(p)["components"]["B_open_blockers"] == 1
    p = mini(); del p["facts"]["a"]["evidence"]
    assert run(p)["components"]["K_confirmed_without_evidence"] == 1 and run(p, "draft")["ready"]
    p = mini(); p["lint_rules"][0]["must_not_waive"] = ["Please swap now"]
    assert "waiver_too_broad" in codes(run(p)) and run(p)["structural_errors"] >= 1
    p = mini(); p["lint_rules"][0]["must_not_waive"] = ["Nothing relevant here"]
    assert "waiver_too_broad" not in codes(run(p))
    if base.DEFAULT_PACKET.exists():
        shipped = base.load_packet(None)
        final, draft = run(shipped), run(shipped, "draft")
        assert final["structural_errors"] == 0, [i for i in final["issues"] if i["code"] in STRUCTURAL_CODES]
        assert final["distance"] >= draft["distance"] > 0 and not final["ready"]
        for item in shipped["checklist"]:
            refs, _ = link_sources(item, [s["id"] for s in shipped["guideline_sources"]])
            assert all(r in {s["id"] for s in shipped["guideline_sources"]} for r in refs)
        print("shipped packet, draft:", draft["components"], draft["distance"])
        print("shipped packet, final:", final["components"], final["distance"])
    print("selftest passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="compute the verdict")
    check.add_argument("--packet")
    check.add_argument("--stage", choices=["draft", "final"], default="draft")
    check.add_argument("--today", help="YYYY-MM-DD; default is today's date")
    check.add_argument("--max-source-age-days", type=int, default=60)
    check.add_argument("--json", action="store_true")
    check.set_defaults(handler=cmd_check)
    test = sub.add_parser("selftest")
    test.set_defaults(handler=cmd_selftest)
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
