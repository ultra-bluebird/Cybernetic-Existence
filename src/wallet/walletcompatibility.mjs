export function keplrLink(action, value, universal = false) {
  const base = universal
    ? "https://deeplink.keplr.app/"
    : "keplrwallet://";

  if (action === "web-browser") {
    const url = new URL(value);
    if (
      url.protocol !== "https:" ||
      url.username ||
      url.password
    ) {
      throw new Error(
        "HTTPS destination without credentials required"
      );
    }
    return base + action + "?url=" + encodeURIComponent(url.href);
  }

  if (action === "show-address") {
    if (
      typeof value !== "string" ||
      !/^[A-Za-z0-9._-]{1,128}$/.test(value)
    ) {
      throw new Error("Invalid chain identifier");
    }
    return base + action + "?chainId=" + encodeURIComponent(value);
  }

  throw new Error("Undocumented Keplr deep-link action");
}

export function signingPlan({
  accountKind,
  approvedMethods,
  messages,
  coverage
}) {
  if (!["ledger", "software", "unknown"].includes(accountKind)) {
    throw new Error("Invalid account kind");
  }

  if (
    !Array.isArray(approvedMethods) ||
    !approvedMethods.every(x => typeof x === "string")
  ) {
    throw new Error("Invalid methods");
  }

  if (
    !Array.isArray(messages) ||
    messages.length === 0 ||
    !messages.every(
      x => typeof x === "string" && x.startsWith("/")
    )
  ) {
    throw new Error("Message type URLs required");
  }

  if (
    !coverage ||
    typeof coverage !== "object" ||
    Array.isArray(coverage)
  ) {
    throw new Error("Coverage map required");
  }

  const choices = accountKind === "ledger"
    ? ["cosmos_signAmino"]
    : accountKind === "software"
      ? ["cosmos_signDirect", "cosmos_signAmino"]
      : [];

  const gaps = [];

  for (const method of choices) {
    if (!approvedMethods.includes(method)) {
      gaps.push({ method, reason: "not_negotiated" });
      continue;
    }

    const missing = messages.filter(typeUrl => {
      const entry = Object.hasOwn(coverage, typeUrl)
        ? coverage[typeUrl]?.[method]
        : null;

      return (
        !entry ||
        entry.roundTrip !== true ||
        entry.walletSignatureVerified !== true ||
        entry.executionVerified !== true ||
        typeof entry.evidenceReference !== "string" ||
        !entry.evidenceReference.trim()
      );
    });

    if (missing.length === 0) {
      return {
        status: "candidate",
        method,
        requiresFreshPreview: true,
        gaps
      };
    }

    gaps.push({
      method,
      reason: "coverage_incomplete",
      messageTypes: missing
    });
  }

  return {
    status: "unresolved",
    method: null,
    requiresFreshPreview: true,
    gaps,
    accountEvidenceRequired: accountKind === "unknown"
  };
}
