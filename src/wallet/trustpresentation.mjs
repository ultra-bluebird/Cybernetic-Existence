export function trustPresentation({
  validation = "UNKNOWN",
  isScam = null,
  contextAvailable = false,
  verificationFailed = false
} = {}) {
  if (
    typeof contextAvailable !== "boolean" ||
    typeof verificationFailed !== "boolean"
  ) {
    throw new TypeError("Invalid verification flags");
  }

  if (isScam !== null && typeof isScam !== "boolean") {
    throw new TypeError("Invalid threat flag");
  }

  if (typeof validation !== "string") {
    throw new TypeError("Invalid validation status");
  }

  const known = ["VALID", "INVALID", "UNKNOWN"].includes(validation);

  const state =
    isScam === true ||
    validation === "THREAT" ||
    validation === "SCAM"
      ? "THREAT"
      : verificationFailed || !contextAvailable || !known
        ? "UNVERIFIED"
        : validation === "INVALID"
          ? "MISMATCH"
          : validation === "VALID" && isScam === false
            ? "MATCH"
            : "UNVERIFIED";

  const copy = {
    MATCH: [
      "Domain match",
      "The request origin matches the application's claimed domain. " +
        "This does not verify the transaction's safety."
    ],
    UNVERIFIED: [
      "Cannot verify domain",
      "Domain verification is missing, incomplete or unavailable. " +
        "Review the origin and transaction independently."
    ],
    MISMATCH: [
      "Domain mismatch",
      "The request origin does not match the application's claimed domain. " +
        "Do not rely on the displayed app name."
    ],
    THREAT: [
      "Reported security threat",
      "The verification provider flagged this domain as malicious. " +
        "This request is held; inspect its source through a separate trusted path."
    ]
  };

  return Object.freeze({
    state,
    title: copy[state][0],
    message: copy[state][1],
    heldForThreat: state === "THREAT",
    needsAdditionalReview:
      state === "UNVERIFIED" || state === "MISMATCH",
    userApprovalRequired: true,
    grantsSigningAuthorization: false,
    verifyOriginAndTransaction: true,
    automaticRetry: false
  });
}
