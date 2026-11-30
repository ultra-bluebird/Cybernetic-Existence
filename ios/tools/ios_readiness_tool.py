#!/usr/bin/env python3
"""iOS readiness tool for the native cyb build. Python 3.12, standard library only.

Subcommands:
  audit      Check a Rust workspace against iOS targets, scan linked frameworks, and
             inspect an iOS project folder for scene-lifecycle and entitlement signals.
  lifecycle  Summarize JSON-lines logs written by the Swift LifecycleProbe.
  selftest   Run offline checks of the parsers with built-in sample data.

Exit codes: 0 = no findings, 1 = findings or skipped targets, 2 = prerequisites missing.
"""
from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime as dt
import json
import os
import pathlib
import platform
import plistlib
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from typing import Any

DEFAULT_TARGETS = ("aarch64-apple-ios", "aarch64-apple-ios-sim", "x86_64-apple-ios")
SKIP_DIRS = {"target", ".git", "node_modules", "Pods", "build", "DerivedData", ".build"}
MAX_SCAN_BYTES = 2_000_000
TOOLS = ("cargo", "rustc", "rustup", "xcodebuild", "xcrun", "swiftc")

MANUAL_STEPS = [
    "Sign and install the build on a physical iPhone with a valid development profile.",
    "Record launch result, memory at launch, and any entitlement or signing rejection.",
    "Repeat with the newest Xcode and iOS SDK available to you.",
    "Review failing crates by hand: a name-based category is a heuristic, not proof.",
]

BUILD_SCRIPT_RE = re.compile(r"failed to run custom build command for `([^`]+)`")
COMPILE_RE = re.compile(r"could not compile `([^`]+)`")
LINK_DIRECTIVE_RE = re.compile(r"cargo::?rustc-link-lib=framework=([A-Za-z0-9_]+)")
LINK_ATTR_NAME_FIRST = re.compile(r'#\[link\([^)]*name\s*=\s*"([^"]+)"[^)]*kind\s*=\s*"framework"')
LINK_ATTR_KIND_FIRST = re.compile(r'#\[link\([^)]*kind\s*=\s*"framework"[^)]*name\s*=\s*"([^"]+)"')


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


@dataclasses.dataclass
class CommandResult:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    missing_binary: bool = False


def run_command(argv: list[str], cwd: pathlib.Path, timeout: int) -> CommandResult:
    try:
        done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return CommandResult(None, "", "", missing_binary=True)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return CommandResult(None, out, err, timed_out=True)
    return CommandResult(done.returncode, done.stdout, done.stderr)


def tail(text: str, lines: int = 12) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def package_name_from_id(package_id: str) -> str:
    if not package_id:
        return "unknown"
    if "#" in package_id:
        head, rest = package_id.rsplit("#", 1)
        if "@" in rest:
            return rest.split("@", 1)[0]
        return head.rstrip("/").rsplit("/", 1)[-1]
    return package_id.split(" ", 1)[0]


def parse_cargo_errors(stdout: str) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("reason") != "compiler-message":
            continue
        message = obj.get("message") or {}
        if message.get("level") != "error":
            continue
        errors.append({
            "package": package_name_from_id(obj.get("package_id", "")),
            "code": (message.get("code") or {}).get("code"),
            "message": str(message.get("message") or "")[:300],
        })
    return errors


def failing_from_stderr(stderr: str) -> set[str]:
    names = {match.split(" ", 1)[0] for match in BUILD_SCRIPT_RE.findall(stderr)}
    names.update(COMPILE_RE.findall(stderr))
    return names


def categorize(crate: str) -> str:
    if crate.startswith("bevy"):
        return "bevy_family"
    if crate.endswith("-sys") or crate.endswith("_sys"):
        return "native_binding"
    return "other"


def detect_prerequisites() -> dict[str, Any]:
    tools = {name: shutil.which(name) for name in TOOLS}
    return {
        "host_system": platform.system(),
        "host_machine": platform.machine(),
        "python": platform.python_version(),
        "tools": tools,
        "apple_sdk_tools_present": bool(tools["xcodebuild"] and tools["xcrun"]),
        "note": "Apple SDK tools are normally present only on macOS with Xcode installed.",
    }


def workspace_members(workspace: pathlib.Path, timeout: int) -> tuple[list[dict[str, str]] | None, str | None]:
    result = run_command(["cargo", "metadata", "--format-version", "1", "--no-deps"], workspace, timeout)
    if result.missing_binary:
        return None, "cargo not found"
    if result.timed_out or result.returncode != 0:
        return None, tail(result.stderr) or "cargo metadata failed"
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None, "cargo metadata returned invalid JSON"
    member_ids = set(data.get("workspace_members", []))
    members = []
    for package in data.get("packages", []):
        if package.get("id") in member_ids:
            manifest = pathlib.Path(package.get("manifest_path", ""))
            try:
                manifest = manifest.relative_to(workspace)
            except ValueError:
                pass
            members.append({"name": package["name"], "version": package.get("version", ""), "manifest": str(manifest)})
    return sorted(members, key=lambda m: m["name"]), None


def installed_targets(workspace: pathlib.Path, timeout: int) -> set[str] | None:
    result = run_command(["rustup", "target", "list", "--installed"], workspace, timeout)
    if result.missing_binary or result.returncode != 0:
        return None
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def check_member(workspace: pathlib.Path, package: str, target: str, timeout: int, offline: bool) -> dict[str, Any]:
    argv = ["cargo", "check", "-p", package, "--target", target, "--message-format", "json"]
    if offline:
        argv.append("--offline")
    result = run_command(argv, workspace, timeout)
    if result.missing_binary:
        status = "tool_missing"
    elif result.timed_out:
        status = "timeout"
    elif result.returncode == 0:
        status = "ok"
    else:
        status = "failed"
    errors = parse_cargo_errors(result.stdout) if status != "ok" else []
    failing = sorted({e["package"] for e in errors} | failing_from_stderr(result.stderr)) if status == "failed" else []
    return {
        "package": package,
        "status": status,
        "failing_crates": failing,
        "errors": errors[:10],
        "stderr_tail": tail(result.stderr) if status in ("failed", "timeout") else "",
    }


def iter_files(root: pathlib.Path, suffixes: tuple[str, ...] = (), names: tuple[str, ...] = ()):
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if (suffixes and name.endswith(suffixes)) or name in names:
                path = pathlib.Path(current) / name
                try:
                    if path.stat().st_size <= MAX_SCAN_BYTES:
                        yield path
                except OSError:
                    continue


def scan_frameworks(workspace: pathlib.Path) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for path in iter_files(workspace, suffixes=(".rs",)):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            for pattern in (LINK_DIRECTIVE_RE, LINK_ATTR_NAME_FIRST, LINK_ATTR_KIND_FIRST):
                for name in pattern.findall(line):
                    if len(found[name]) < 5:
                        found[name].append({"file": str(path.relative_to(workspace)), "line": number})
    return dict(sorted(found.items()))


def scan_ios_project(ios_dir: pathlib.Path) -> dict[str, Any]:
    report: dict[str, Any] = {"directory": str(ios_dir), "info_plists": [], "entitlements": [],
                              "configuration_method_found": False, "scene_adoption_signals": {}}
    if not ios_dir.is_dir():
        report["error"] = "directory not found"
        return report
    for path in iter_files(ios_dir, names=("Info.plist",)):
        entry: dict[str, Any] = {"file": str(path.relative_to(ios_dir))}
        try:
            with path.open("rb") as handle:
                data = plistlib.load(handle)
        except Exception as exc:  # plistlib raises several unrelated exception types
            entry["error"] = type(exc).__name__
            report["info_plists"].append(entry)
            continue
        manifest = data.get("UIApplicationSceneManifest")
        configurations = (manifest or {}).get("UISceneConfigurations", {}) if isinstance(manifest, dict) else {}
        entry.update({
            "bundle_identifier": data.get("CFBundleIdentifier"),
            "minimum_os_version": data.get("MinimumOSVersion"),
            "scene_manifest_present": isinstance(manifest, dict),
            "scene_configuration_count": sum(len(v) for v in configurations.values() if isinstance(v, list)),
        })
        report["info_plists"].append(entry)
    for path in iter_files(ios_dir, suffixes=(".entitlements",)):
        entry = {"file": str(path.relative_to(ios_dir))}
        try:
            with path.open("rb") as handle:
                entry["keys"] = sorted(plistlib.load(handle).keys())
        except Exception as exc:
            entry["error"] = type(exc).__name__
        report["entitlements"].append(entry)
    for path in iter_files(ios_dir, suffixes=(".swift", ".m", ".mm")):
        try:
            if "configurationForConnecting" in path.read_text(encoding="utf-8", errors="replace"):
                report["configuration_method_found"] = True
                break
        except OSError:
            continue
    manifests = [p for p in report["info_plists"] if p.get("scene_manifest_present")]
    report["scene_adoption_signals"] = {
        "manifest_with_configuration": any(p["scene_configuration_count"] > 0 for p in manifests),
        "app_delegate_configuration_method": report["configuration_method_found"],
        "note": "Apple's guidance treats a missing manifest or configuration, together with no configuration method, as not yet adopted.",
    }
    return report


def write_report(report: dict[str, Any], out: str) -> None:
    text = json.dumps(report, indent=2, sort_keys=True)
    if out == "-":
        print(text)
        return
    path = pathlib.Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")
    print(f"report written: {path}")


def cmd_audit(args: argparse.Namespace) -> int:
    workspace = pathlib.Path(args.workspace).resolve()
    report: dict[str, Any] = {
        "generated_at": now_iso(),
        "workspace": str(workspace),
        "prerequisites": detect_prerequisites(),
        "targets": {},
        "failing_crates": {},
        "frameworks": {},
        "ios_project": {},
        "manual_evidence_required": MANUAL_STEPS,
    }
    if not workspace.is_dir():
        report["status"] = "workspace_missing"
        write_report(report, args.out)
        return 2
    report["frameworks"] = scan_frameworks(workspace)
    if args.ios_dir:
        report["ios_project"] = scan_ios_project(pathlib.Path(args.ios_dir).resolve())
    if report["prerequisites"]["tools"]["cargo"] is None:
        report["status"] = "prerequisites_missing"
        report["missing"] = ["cargo (install a Rust toolchain; iOS targets also need Xcode on macOS)"]
        write_report(report, args.out)
        return 2
    members, error = workspace_members(workspace, args.timeout)
    if members is None:
        report["status"] = "metadata_failed"
        report["error"] = error
        write_report(report, args.out)
        return 2
    if args.package:
        members = [m for m in members if m["name"] in set(args.package)]
    report["members"] = members
    installed = installed_targets(workspace, args.timeout)
    failures: dict[str, dict[str, Any]] = {}
    skipped = 0
    for target in args.target or DEFAULT_TARGETS:
        entry: dict[str, Any] = {"installed": None if installed is None else target in installed, "results": []}
        if installed is not None and target not in installed:
            entry["note"] = f"not checked; run: rustup target add {target}"
            report["targets"][target] = entry
            skipped += 1
            continue
        for member in members:
            result = check_member(workspace, member["name"], target, args.timeout, args.offline)
            entry["results"].append(result)
            for crate in result["failing_crates"]:
                item = failures.setdefault(crate, {"category": categorize(crate), "targets": set(), "sample_errors": []})
                item["targets"].add(target)
                for error_item in result["errors"]:
                    if error_item["package"] == crate and len(item["sample_errors"]) < 3:
                        item["sample_errors"].append(error_item)
        report["targets"][target] = entry
    for item in failures.values():
        item["targets"] = sorted(item["targets"])
    report["failing_crates"] = dict(sorted(failures.items()))
    counts = collections.Counter(item["category"] for item in failures.values())
    report["hypothesis_support"] = {
        "hypothesis": "Desktop-only or native-binding crates, not Bevy crates, are the main blockers.",
        "method": "Heuristic grouping of failing crate names; confirm each failure by reading its error.",
        "counts_by_category": dict(counts),
        "bevy_family_failing": sorted(c for c, i in failures.items() if i["category"] == "bevy_family"),
    }
    report["status"] = "complete" if not failures and skipped == 0 else "complete_with_findings"
    write_report(report, args.out)
    return 0 if report["status"] == "complete" else 1


def parse_detail(detail: Any) -> dict[str, str]:
    values: dict[str, str] = {}
    for part in str(detail).split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def load_sessions(paths: list[str]) -> tuple[list[tuple[str, list[dict[str, Any]]]], int]:
    files: list[pathlib.Path] = []
    for item in paths:
        path = pathlib.Path(item)
        if path.is_dir():
            files.extend(sorted(path.rglob("*.jsonl")))
        elif path.is_file():
            files.append(path)
    sessions = []
    invalid = 0
    for file in files:
        records = []
        for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                invalid += 1
                continue
            if isinstance(obj, dict) and "event" in obj and "uptimeMs" in obj:
                records.append(obj)
            else:
                invalid += 1
        records.sort(key=lambda r: r.get("seq", 0))
        sessions.append((file.name, records))
    return sessions, invalid


def analyze_session(records: list[dict[str, Any]]) -> dict[str, Any]:
    counts = collections.Counter(r["event"] for r in records)
    start = next((r for r in records if r["event"] == "probe.start"), None)
    meta = parse_detail(start.get("detail", "")) if start else {}
    pending_foreground: int | None = None
    waiting_drawable: int | None = None
    foreground_to_active: list[int] = []
    foreground_to_drawable: list[int] = []
    unresolved = 0
    nil_drawables = 0
    for record in records:
        event, at = record["event"], record["uptimeMs"]
        if event == "delegate.sceneWillEnterForeground":
            if pending_foreground is not None:
                unresolved += 1
            pending_foreground = at
            waiting_drawable = at
        elif event == "delegate.sceneDidBecomeActive":
            if pending_foreground is not None:
                foreground_to_active.append(at - pending_foreground)
                pending_foreground = None
        elif event == "delegate.sceneDidEnterBackground":
            if pending_foreground is not None:
                unresolved += 1
                pending_foreground = None
        elif event == "surface.nextDrawable":
            result = parse_detail(record.get("detail", "")).get("result")
            if result == "nil":
                nil_drawables += 1
            elif result == "available" and waiting_drawable is not None:
                foreground_to_drawable.append(at - waiting_drawable)
                waiting_drawable = None
    if pending_foreground is not None:
        unresolved += 1
    memory = [r.get("availableMemoryBytes", 0) for r in records if r.get("availableMemoryBytes", 0) > 0]
    delegate_active = counts["delegate.sceneDidBecomeActive"]
    notification_active = counts["notification.sceneDidActivate"]
    return {
        "mode": records[0].get("mode", "unknown") if records else "unknown",
        "scenario": records[0].get("scenario", "unknown") if records else "unknown",
        "device": meta.get("machine", "unknown"),
        "ios": meta.get("ios", "unknown"),
        "legacy_lifecycle": meta.get("legacy") == "true",
        "scene_delegate_callbacks": delegate_active,
        "scene_notifications": notification_active,
        "delegate_notification_mismatch": delegate_active != notification_active,
        "foreground_without_activation": unresolved,
        "nil_drawables": nil_drawables,
        "memory_warnings": counts["notification.appMemoryWarning"],
        "surface_size_changes": counts["surface.sizeChanged"],
        "safe_area_changes": counts["view.safeAreaInsetsDidChange"],
        "min_available_memory_bytes": min(memory) if memory else None,
        "foreground_to_active_ms": foreground_to_active,
        "foreground_to_drawable_ms": foreground_to_drawable,
    }


def median_or_none(values: list[int]) -> float | None:
    return statistics.median(values) if values else None


def summarize_sessions(analyses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = collections.defaultdict(list)
    for item in analyses:
        groups[(item["mode"], item["scenario"], item["device"], item["ios"])].append(item)
    rows = []
    for (mode, scenario, device, ios), items in sorted(groups.items()):
        memory = [i["min_available_memory_bytes"] for i in items if i["min_available_memory_bytes"] is not None]
        rows.append({
            "mode": mode, "scenario": scenario, "device": device, "ios": ios,
            "sessions": len(items),
            "legacy_sessions": sum(i["legacy_lifecycle"] for i in items),
            "delegate_notification_mismatch_sessions": sum(i["delegate_notification_mismatch"] for i in items),
            "foreground_without_activation": sum(i["foreground_without_activation"] for i in items),
            "nil_drawables": sum(i["nil_drawables"] for i in items),
            "memory_warnings": sum(i["memory_warnings"] for i in items),
            "surface_size_changes": sum(i["surface_size_changes"] for i in items),
            "safe_area_changes": sum(i["safe_area_changes"] for i in items),
            "min_available_memory_bytes": min(memory) if memory else None,
            "median_foreground_to_active_ms": median_or_none([v for i in items for v in i["foreground_to_active_ms"]]),
            "median_foreground_to_drawable_ms": median_or_none([v for i in items for v in i["foreground_to_drawable_ms"]]),
        })
    return rows


def cmd_lifecycle(args: argparse.Namespace) -> int:
    sessions, invalid = load_sessions(args.logs)
    analyses = [analyze_session(records) for _, records in sessions if records]
    report = {
        "generated_at": now_iso(),
        "files_read": len(sessions),
        "invalid_lines": invalid,
        "rows": summarize_sessions(analyses),
        "reading_guide": [
            "scene_delegate_callbacks above 0 means the scene delegate path is live; 0 with app notifications only suggests the legacy path.",
            "delegate_notification_mismatch flags sessions where delegate callbacks and scene notifications disagree.",
            "foreground_without_activation counts foreground entries never followed by activation.",
            "nil_drawables counts failed drawable acquisitions after activation or foreground.",
        ],
    }
    write_report(report, args.out)
    return 0 if analyses and invalid == 0 else 1


def cmd_selftest(_: argparse.Namespace) -> int:
    assert package_name_from_id("registry+https://example.org/index#foo-sys@1.2.3") == "foo-sys"
    assert package_name_from_id("path+file:///work/crates/bar#0.1.0") == "bar"
    assert package_name_from_id("baz 0.2.0 (path+file:///x)") == "baz"
    sample = json.dumps({"reason": "compiler-message", "package_id": "registry+https://x#alsa-sys@0.3.1",
                         "message": {"level": "error", "code": {"code": "E0432"}, "message": "unresolved import"}})
    errors = parse_cargo_errors("noise\n" + sample + "\n")
    assert errors == [{"package": "alsa-sys", "code": "E0432", "message": "unresolved import"}]
    stderr = "error: failed to run custom build command for `libudev-sys v0.1.4`\nerror: could not compile `bevy_winit`"
    assert failing_from_stderr(stderr) == {"libudev-sys", "bevy_winit"}
    assert categorize("bevy_winit") == "bevy_family" and categorize("libudev-sys") == "native_binding" and categorize("serde") == "other"
    with tempfile.TemporaryDirectory() as raw:
        root = pathlib.Path(raw)
        (root / "src").mkdir()
        (root / "src" / "lib.rs").write_text('#[link(name = "Metal", kind = "framework")]\nextern {}\n// cargo:rustc-link-lib=framework=UIKit\n')
        found = scan_frameworks(root)
        assert set(found) == {"Metal", "UIKit"}, found
        ios = root / "ios"
        ios.mkdir()
        with (ios / "Info.plist").open("wb") as handle:
            plistlib.dump({"CFBundleIdentifier": "example.test",
                           "UIApplicationSceneManifest": {"UISceneConfigurations": {"UIWindowSceneSessionRoleApplication": [{"UISceneConfigurationName": "Default"}]}}}, handle)
        with (ios / "App.entitlements").open("wb") as handle:
            plistlib.dump({"com.apple.developer.example": True}, handle)
        (ios / "AppDelegate.swift").write_text("func application(_ a: UIApplication, configurationForConnecting s: UISceneSession) {}")
        project = scan_ios_project(ios)
        assert project["info_plists"][0]["scene_configuration_count"] == 1
        assert project["entitlements"][0]["keys"] == ["com.apple.developer.example"]
        assert project["scene_adoption_signals"]["app_delegate_configuration_method"] is True
    records = [
        {"seq": 1, "uptimeMs": 0, "event": "probe.start", "detail": "ios=27.0;machine=iPhone16,1;legacy=false", "mode": "embedded", "scenario": "bg10", "availableMemoryBytes": 900},
        {"seq": 2, "uptimeMs": 100, "event": "delegate.sceneDidBecomeActive", "detail": "", "mode": "embedded", "scenario": "bg10", "availableMemoryBytes": 800},
        {"seq": 3, "uptimeMs": 200, "event": "delegate.sceneDidEnterBackground", "detail": "", "mode": "embedded", "scenario": "bg10", "availableMemoryBytes": 700},
        {"seq": 4, "uptimeMs": 10200, "event": "delegate.sceneWillEnterForeground", "detail": "", "mode": "embedded", "scenario": "bg10", "availableMemoryBytes": 700},
        {"seq": 5, "uptimeMs": 10260, "event": "delegate.sceneDidBecomeActive", "detail": "", "mode": "embedded", "scenario": "bg10", "availableMemoryBytes": 650},
        {"seq": 6, "uptimeMs": 10300, "event": "surface.nextDrawable", "detail": "reason=active;result=available", "mode": "embedded", "scenario": "bg10", "availableMemoryBytes": 650},
        {"seq": 7, "uptimeMs": 10400, "event": "surface.nextDrawable", "detail": "reason=active;result=nil", "mode": "embedded", "scenario": "bg10", "availableMemoryBytes": 640},
    ]
    analysis = analyze_session(records)
    assert analysis["foreground_to_active_ms"] == [60] and analysis["foreground_to_drawable_ms"] == [100]
    assert analysis["nil_drawables"] == 1 and analysis["delegate_notification_mismatch"] is True
    assert analysis["min_available_memory_bytes"] == 640 and analysis["device"] == "iPhone16,1"
    rows = summarize_sessions([analysis])
    assert rows[0]["median_foreground_to_drawable_ms"] == 100
    print("selftest passed")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    audit = sub.add_parser("audit", help="check a Rust workspace against iOS targets")
    audit.add_argument("--workspace", required=True, help="path to the Rust workspace root")
    audit.add_argument("--ios-dir", help="path to the iOS project folder to inspect")
    audit.add_argument("--target", action="append", help="iOS target triple; repeatable; default is the three Apple iOS targets")
    audit.add_argument("--package", action="append", help="limit to a workspace package; repeatable")
    audit.add_argument("--timeout", type=int, default=1800, help="seconds allowed per cargo command")
    audit.add_argument("--offline", action="store_true", help="pass --offline to cargo check")
    audit.add_argument("--out", default="-", help="report path, or - for stdout")
    audit.set_defaults(handler=cmd_audit)
    life = sub.add_parser("lifecycle", help="summarize LifecycleProbe logs")
    life.add_argument("logs", nargs="+", help="log files or folders containing .jsonl files")
    life.add_argument("--out", default="-", help="report path, or - for stdout")
    life.set_defaults(handler=cmd_lifecycle)
    test = sub.add_parser("selftest", help="run offline parser checks")
    test.set_defaults(handler=cmd_selftest)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
