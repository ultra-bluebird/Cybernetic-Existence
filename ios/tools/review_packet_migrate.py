#!/usr/bin/env python3
"""One-time migration of the review packet from schema review-packet/2 to review-packet/3. Python 3.12, standard library only.

What it changes, and why:
  - Source labels: each guideline source gets a basis (what was actually seen) and a checked_on date, and labels that were
    stronger than the evidence are lowered. Sources that were stated but not seen in a source are listed separately as
    unverified_current.
  - New sources for the checks that had none: 2.3.1(a), the age-rating declarations and the April 2027 build requirement.
  - Checklist items get explicit sources lists; plan items that rest on no guideline get no_guideline.
  - The broad trading waiver is split into swap-bridge (waivable) and buy-sell (never waived) with a probe.
  - app_name joins the notes template, so something finally requires it.
  - accepted_phrases starts empty. A person fills it, one full sentence at a time.
The script is idempotent: a packet already at schema review-packet/3 is left alone.

Usage: python3 review_packet_migrate.py [--packet FILE] [--dry-run]
"""
from __future__ import annotations

import argparse
import copy
import json
import pathlib
import sys

CHECKED = "2026-11-30"
DEFAULT = pathlib.Path(__file__).resolve().parents[2] / "governance" / "app-review-packet.json"

SOURCE_UPDATES = {
    "2.1(a)": ("verified_primary_snippet", "Apple guidelines page (UK English), search snippet",
               "If the app includes account-based features, provide either an active demo account or a fully featured demo mode, plus any other hardware or resources needed to review it."),
    "2.4.2": ("secondary_quote", "2018 articles quoting Apple; Apple's current page not seen", None),
    "2.5.2": ("unverified_current", "not seen in any source this session", None),
    "2.5.5": ("verified_primary_snippet", "Apple guidelines page, search snippet", None),
    "2.5.6": ("verified_primary_snippet", "Apple guidelines page, search snippet", None),
    "2.5.19": ("verified_primary", "Apple news, 16 October 2026: new guideline, formerly covered in 2.3.1", None),
    "3.1.1": ("verified_primary_snippet", "Apple news, 24 October 2022, announcing the revision; the current page was not seen", None),
    "3.1.5(i)": ("secondary_quote", "2026 articles quoting Apple's page; Apple's page not seen", None),
    "3.1.5(iii)": ("secondary_quote", "Apple news, October 2022, as quoted by a forum, and 2026 articles; Apple's pages not seen", None),
    "3.1.5(ii),(iv)": ("secondary_quote", "2018 and 2026 articles quoting Apple; Apple's page not seen", None),
    "3.1.5 rewards rule": ("secondary_quote", "2026 articles list it as the fifth rule; Apple's page not seen",
                           "Cryptocurrency apps may not offer currency for completing tasks such as downloading other apps or posting to social networks. Several 2026 secondary sources report it as current, and official 2018 and 2022 copies contain it."),
    "4.2": ("secondary_quote", "secondary sources; the fetched Apple page cut off before section 4", None),
    "1.2": ("verified_primary_snippet", "Apple news, 16 October 2026", "Revised on 16 October 2026 to cover non-consensual intimate imagery, including AI-generated imagery."),
    "5.1.1(ix) and entity rule": ("verified_primary_snippet", "Apple App Review help page, search snippet; the November 2025 addition of crypto exchanges is reported by an unrated source", None),
    "Review information": ("verified_primary_snippet", "Apple help and distribution pages, search snippets", None),
}

NEW_SOURCES = [
    {"id": "2.1(a) demo-mode approval clause", "status": "unverified_current", "basis": "stated in the earlier packet; not seen in a source this session",
     "summary": "A built-in demo mode may replace a demo account only for legal or security obligations, with prior approval from App Review, and it must show the full features."},
    {"id": "1.2 mechanisms", "status": "unverified_current", "basis": "stated in the earlier packet; not seen in a source this session",
     "summary": "Apps with user-generated content need filtering, reporting with timely responses, blocking of abusive users and published contact information."},
    {"id": "2.3.1(a)", "status": "verified_primary_snippet", "basis": "Apple news, 11 September 2020; secondary reports say the October 2026 update left this requirement in 2.3.1(a)",
     "summary": "New features, functionality and product changes must be described with specificity in the Notes for Review and be accessible for review."},
    {"id": "Age rating declarations (Apple news, 2026-11-02)", "status": "verified_primary_snippet", "basis": "Apple news, 2 November 2026",
     "summary": "From 16 November 2026 App Store Connect asks whether the app has Shared Location or Dating and Relationships features. All apps must have the declarations completed by 12 January 2027."},
    {"id": "April 2027 build requirements (Apple submitting page)", "status": "verified_primary_snippet", "basis": "Apple submitting page and Apple news, September 2026",
     "summary": "Starting April 2027, iOS and iPadOS apps uploaded to App Store Connect must be built with the iOS and iPadOS 27 SDK or later and target iOS 15 or later."},
]

CHECK_SOURCES = {
    "C01": ["3.1.5(i)", "5.1.1(ix) and entity rule"], "C02": ["3.1.5(iii)"], "C03": ["3.1.1"], "C04": ["2.4.2"], "C05": ["2.5.2"],
    "C06": ["2.1(a)", "2.1(a) demo-mode approval clause"], "C07": ["2.1(a)", "Review information"], "C08": ["2.1(a)"], "C09": ["2.5.5"],
    "C10": ["1.2", "1.2 mechanisms"], "C11": ["4.2"], "C12": ["2.5.6"], "C13": ["2.5.19", "2.3.1(a)"], "C14": ["2.3.1(a)"],
    "C15": ["Age rating declarations (Apple news, 2026-11-02)"], "C16": ["April 2027 build requirements (Apple submitting page)"],
    "C17": ["2.1(a)"], "C18": ["3.1.5(iii)"], "C19": [], "C20": ["2.3.1(a)", "3.1.5 rewards rule"], "C21": ["3.1.5 rewards rule"], "C22": [],
}
NO_GUIDELINE = {"C19", "C22"}

SWAP_BRIDGE = {"id": "swap-bridge", "pattern": "\\b(?:swap|swaps|trade|trades|trading|bridge|bridges|bridging)\\b.{0,40}\\b(?:token|tokens|coin|coins|crypto)\\b",
               "guideline": "3.1.5(iii)", "severity": "high",
               "why": "Swap, trade and bridge features can be classed as an exchange service and need licensing evidence for each launch region.",
               "scope_fact": "scope_swaps_bridges", "waivable_in": ["*"], "needs": ["C02", "C18"],
               "must_not_waive": ["Buy tokens with a card, sell tokens any time.", "Convert crypto to cash."]}
BUY_SELL = {"id": "buy-sell", "pattern": "\\b(?:buy|sell|convert|on-?ramp|off-?ramp)\\b.{0,40}\\b(?:token|tokens|coin|coins|crypto)\\b",
            "guideline": "3.1.5(iii)", "severity": "high",
            "why": "Buying, selling and converting for money is not in the declared scope and is never waived."}

C15_TEXT = "Answer the age-rating questionnaire in App Store Connect, including the new Shared Location and Dating and Relationships declarations. Every app must have them completed by 12 January 2027, with or without an update."
C16_TEXT = "From April 2027, uploads must be built with the iOS 27 SDK or later and target iOS 15 or later. Check the deployment target of every build, including any prebuilt iOS package that lists an older minimum. The scene life cycle rule applies to builds made with the iOS 27 SDK."


def migrate(packet: dict) -> tuple[dict, list[str]]:
    if packet.get("schema") == "review-packet/3":
        return packet, ["already at review-packet/3; nothing changed"]
    p, log = copy.deepcopy(packet), []
    p["schema"] = "review-packet/3"
    old, new = "What the app is: a native iOS client for {network_name}.", "What the app is: {app_name}, a native iOS client for {network_name}."
    if old in p["notes_template"]:
        p["notes_template"] = p["notes_template"].replace(old, new)
        log.append("template now uses app_name")
    for source in p["guideline_sources"]:
        update = SOURCE_UPDATES.get(source["id"])
        if update:
            before = source["status"]
            source["status"], source["basis"] = update[0], update[1]
            if update[2]:
                source["summary"] = update[2]
            if before != source["status"]:
                log.append(f"source {source['id']}: {before} -> {source['status']}")
        source["checked_on"] = CHECKED
    existing = {s["id"] for s in p["guideline_sources"]}
    for source in NEW_SOURCES:
        if source["id"] not in existing:
            p["guideline_sources"].append({**source, "checked_on": CHECKED})
            log.append(f"source added: {source['id']}")
    rules = []
    for rule in p["lint_rules"]:
        if rule["id"] == "trading":
            rules.extend([SWAP_BRIDGE, BUY_SELL])
            log.append("rule trading split into swap-bridge and buy-sell")
        else:
            rules.append(rule)
    p["lint_rules"] = rules
    for item in p["checklist"]:
        item["sources"] = CHECK_SOURCES.get(item["id"], [])
        if item["id"] in NO_GUIDELINE:
            item["no_guideline"] = True
        if item["id"] == "C15":
            item["requirement"] = C15_TEXT
        if item["id"] == "C16":
            item["requirement"] = C16_TEXT
    p.setdefault("accepted_phrases", [])
    log.append("checklist sources, no_guideline flags and accepted_phrases added; C15 and C16 text updated")
    return p, log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--packet", default=str(DEFAULT))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    path = pathlib.Path(args.packet)
    migrated, log = migrate(json.loads(path.read_text(encoding="utf-8")))
    for line in log:
        print(" - " + line)
    if not args.dry_run and migrated.get("schema") == "review-packet/3" and log != ["already at review-packet/3; nothing changed"]:
        path.write_text(json.dumps(migrated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"written: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
