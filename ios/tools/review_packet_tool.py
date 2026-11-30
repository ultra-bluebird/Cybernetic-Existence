#!/usr/bin/env python3
"""App Store review packet tool. Python 3.12, standard library only.

Reads a packet (default governance/app-review-packet.json) and does four things:
  render     fills the reviewer-notes template from the packet's facts. --draft shows unconfirmed facts; --final refuses
             to render until every fact is confirmed.
  lint       scans the rendered notes and the store text for words that tend to trigger rejections, with guideline numbers.
             A finding can be negated ("no mining") or in scope: a rule may name a scope fact, and when that fact is true
             the finding is reported as in scope together with the checklist items that must be done for it.
  checklist  prints the pre-submission checklist and exits 1 while any blocker is open.
  selftest   offline checks.

A fact has a status: missing (nobody supplied it), design_intent (what the app is meant to do) or confirmed (checked
against the build you are submitting). The tool never marks anything confirmed for you.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import string
import sys
from typing import Any

DEFAULT_PACKET = pathlib.Path(__file__).resolve().parents[2] / "governance" / "app-review-packet.json"
NEGATION = re.compile(r"\b(?:no|not|never|without|none|nothing|cannot|can't|doesn't|does not|do not|don't|isn't|is not)\b", re.I)


def load_packet(path: str | None) -> dict[str, Any]:
    return json.loads(pathlib.Path(path or DEFAULT_PACKET).read_text(encoding="utf-8"))


def template_fields(template: str) -> list[str]:
    return [name for _, name, _, _ in string.Formatter().parse(template) if name]


def render(packet: dict[str, Any], final: bool) -> tuple[str | None, list[str]]:
    problems: list[str] = []
    values: dict[str, str] = {}
    for name in template_fields(packet["notes_template"]):
        fact = packet["facts"].get(name)
        if fact is None:
            problems.append(f"{name}: not defined in the packet")
            continue
        if fact["status"] == "missing" or fact["value"] in (None, ""):
            problems.append(f"{name}: missing. {fact.get('hint', '')}".strip())
            continue
        if final and fact["status"] != "confirmed":
            problems.append(f"{name}: {fact['status']}, not confirmed")
        values[name] = str(fact["value"])
    if problems and final:
        return None, problems
    shown = {name: values.get(name, f"<<{name} missing>>") for name in template_fields(packet["notes_template"])}
    return packet["notes_template"].format(**shown), problems


def lint_text(text: str, rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    findings = []
    for rule in rules:
        for match in re.finditer(rule["pattern"], text, re.I | re.S):
            before = re.split(r"[.!?;\n]", text[max(0, match.start() - 40):match.start()])[-1]
            findings.append({"rule": rule["id"], "guideline": rule["guideline"], "severity": rule["severity"],
                             "negated": bool(NEGATION.search(before)), "text": match.group(0)[:60], "why": rule["why"]})
    return findings


def in_scope(rule: dict[str, Any], field: str, facts: dict[str, Any]) -> bool:
    fact = facts.get(rule.get("scope_fact", ""))
    if not fact or fact.get("value") is not True or fact["status"] == "missing":
        return False
    allowed = rule.get("waivable_in", [])
    return "*" in allowed or field in allowed


def lint_packet(packet: dict[str, Any], fields: dict[str, str]) -> list[dict[str, Any]]:
    rules = {r["id"]: r for r in packet["lint_rules"]}
    results = []
    for field, text in fields.items():
        for finding in lint_text(text, packet["lint_rules"]):
            rule = rules[finding["rule"]]
            if finding["negated"]:
                state = "negated"
            elif in_scope(rule, field, packet["facts"]):
                state = "in_scope"
            elif finding["severity"] == "high":
                state = "violation"
            else:
                state = finding["severity"]
            results.append({**finding, "field": field, "state": state, "needs": rule.get("needs", [])})
    return results


def cmd_render(args: argparse.Namespace) -> int:
    packet = load_packet(args.packet)
    text, problems = render(packet, args.final)
    if text is None:
        print("cannot render final notes:", file=sys.stderr)
        for line in problems:
            print("  - " + line, file=sys.stderr)
        return 1
    print(text)
    if problems:
        print("\n--- draft only: these facts are not supplied ---", file=sys.stderr)
        for line in problems:
            print("  - " + line, file=sys.stderr)
    unconfirmed = [n for n in template_fields(packet["notes_template"]) if packet["facts"].get(n, {}).get("status") != "confirmed"]
    if unconfirmed:
        print("\n--- not yet confirmed: " + ", ".join(unconfirmed) + " ---", file=sys.stderr)
    return 0


def cmd_lint(args: argparse.Namespace) -> int:
    packet = load_packet(args.packet)
    notes, _ = render(packet, False)
    fields = {"notes": notes or "", **packet.get("metadata_drafts", {})}
    for extra in args.text or []:
        fields[pathlib.Path(extra).name] = pathlib.Path(extra).read_text(encoding="utf-8")
    done = {c["id"] for c in packet["checklist"] if c["status"] == "done"}
    violations = 0
    for item in lint_packet(packet, fields):
        line = f"[{item['state']}] {item['field']}: '{item['text']}' -> {item['rule']} (guideline {item['guideline']}): {item['why']}"
        if item["state"] == "in_scope":
            pending = [n for n in item["needs"] if n not in done]
            line += f" In scope; checklist items still open: {', '.join(pending) or 'none'}."
        print(line)
        violations += item["state"] == "violation"
    if violations == 0:
        print("no unnegated high-severity findings outside the declared scope")
    return 1 if violations else 0


def cmd_checklist(args: argparse.Namespace) -> int:
    packet = load_packet(args.packet)
    sources = {s["id"]: s["status"] for s in packet["guideline_sources"]}
    open_blockers = 0
    for item in packet["checklist"]:
        if args.open_only and item["status"] == "done":
            continue
        mark = "x" if item["status"] == "done" else " "
        flag = " BLOCKER" if item["blocker"] and item["status"] != "done" else ""
        print(f"[{mark}] {item['id']} ({item['guideline']}){flag}: {item['requirement']}\n      evidence: {item['evidence']}")
        if item["blocker"] and item["status"] != "done":
            open_blockers += 1
    unverified = [k for k, v in sources.items() if v.startswith(("unverified", "secondary"))]
    print(f"\nopen blockers: {open_blockers}")
    if unverified:
        print("guideline text not confirmed against Apple's current page: " + ", ".join(unverified))
    return 1 if open_blockers else 0


def cmd_selftest(_: argparse.Namespace) -> int:
    rules = [{"id": "mining", "pattern": "\\bmin(?:e|es|ed|ing)\\b", "guideline": "2.4.2", "severity": "high", "why": "w"},
             {"id": "unlock", "pattern": "\\bunlock\\w*\\b.{0,60}\\b(?:token|stake|rank)\\w*", "guideline": "3.1.1", "severity": "high", "why": "w"},
             {"id": "trading", "pattern": "\\bswap\\w*\\b.{0,20}\\btokens?\\b", "guideline": "3.1.5(iii)", "severity": "high", "why": "w",
              "scope_fact": "scope_swaps", "waivable_in": ["notes"], "needs": ["C2"]}]
    packet = {"notes_template": "A {a} and {b}.", "facts": {"a": {"value": "x", "status": "confirmed"}, "b": {"value": None, "status": "missing", "hint": "supply b"},
                                                           "scope_swaps": {"value": True, "status": "design_intent"}},
              "lint_rules": rules, "checklist": [], "metadata_drafts": {}}
    text, problems = render(packet, final=True)
    assert text is None and any(p.startswith("b: missing") for p in problems)
    draft, problems = render(packet, final=False)
    assert draft == "A x and <<b missing>>." and problems
    packet["facts"]["b"] = {"value": "y", "status": "design_intent"}
    assert render(packet, final=True)[0] is None
    packet["facts"]["b"]["status"] = "confirmed"
    assert render(packet, final=True)[0] == "A x and y."
    found = lint_text("We never mine anything. Stake to unlock rank features. Mining pools.", rules)
    assert [(f["rule"], f["negated"]) for f in found] == [("mining", True), ("mining", False), ("unlock", False)], found
    text = "Swap tokens here."
    states = {(i["field"], i["state"]) for i in lint_packet(packet, {"notes": text, "description": text})}
    assert states == {("notes", "in_scope"), ("description", "violation")}, states
    packet["facts"]["scope_swaps"]["value"] = False
    assert {i["state"] for i in lint_packet(packet, {"notes": text})} == {"violation"}
    shipped = load_packet(None) if DEFAULT_PACKET.exists() else None
    if shipped:
        _, problems = render(shipped, final=False)
        assert any("term_rank" in p for p in problems) and any("licensed_regions" in p for p in problems)
        notes, _ = render(shipped, final=False)
        results = lint_packet(shipped, {"notes": notes, **shipped["metadata_drafts"]})
        assert not [i for i in results if i["state"] == "violation"], [i for i in results if i["state"] == "violation"]
        assert any(i["state"] == "in_scope" for i in results), "the shipped notes should mention in-scope features"
        bad = lint_packet(shipped, {"description": "Earn rewards. Swap tokens for yield."})
        assert any(i["rule"] == "earn-marketing" and i["state"] == "violation" for i in bad)
        assert any(i["rule"] == "rewards" and i["state"] == "violation" for i in bad), "rewards must stay a violation in store text"
        assert all(c["status"] in ("open", "done") for c in shipped["checklist"])
        ids = {c["id"] for c in shipped["checklist"]}
        assert all(n in ids for r in shipped["lint_rules"] for n in r.get("needs", []))
    print("selftest passed" + ("" if shipped else " (shipped packet not found, packet checks skipped)"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--packet", help="path to the packet JSON")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("render")
    mode = r.add_mutually_exclusive_group()
    mode.add_argument("--draft", action="store_true")
    mode.add_argument("--final", action="store_true")
    r.set_defaults(handler=cmd_render)
    l = sub.add_parser("lint")
    l.add_argument("--text", nargs="*", help="extra text files to lint, such as store description drafts")
    l.set_defaults(handler=cmd_lint)
    c = sub.add_parser("checklist")
    c.add_argument("--open-only", action="store_true")
    c.set_defaults(handler=cmd_checklist)
    t = sub.add_parser("selftest")
    t.set_defaults(handler=cmd_selftest)
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
