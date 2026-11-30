const KEPLR_SCHEME = "keplrwallet://";
const KEPLR_UNIVERSAL = "https://deeplink.keplr.app/";
const ALLOWED_PATHS = new Set(["web-browser", "show-address"]);
const CHAIN_ID_PATTERN = /^[a-z0-9_-]{1,64}$/i;

export function buildKeplrLink(path, params, mode = "universal") {
  if (!ALLOWED_PATHS.has(path)) {
    throw new Error("Unsupported Keplr deep-link path: " + path);
  }
  const query = new URLSearchParams();
  if (path === "web-browser") {
    const target = new URL(params.url);
    if (target.protocol !== "https:") {
      throw new Error("web-browser target must use https");
    }
    query.set("url", target.href);
  } else {
    if (!CHAIN_ID_PATTERN.test(params.chainId || "")) {
      throw new Error("Invalid chainId");
    }
    query.set("chainId", params.chainId);
  }
  const base = mode === "scheme" ? KEPLR_SCHEME : KEPLR_UNIVERSAL;
  return base + path + "?" + query.toString();
}

const BRIDGE_SCHEMAS = {
  openKeplrBrowser: { url: "string" },
  showAddress: { chainId: "string" },
};

export function validateBridgeMessage(raw) {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return null;
  const schema = BRIDGE_SCHEMAS[raw.type];
  if (!schema || typeof raw.payload !== "object" || raw.payload === null) return null;
  const keys = Object.keys(raw.payload);
  const expected = Object.keys(schema);
  if (keys.length !== expected.length) return null;
  for (const key of expected) {
    if (typeof raw.payload[key] !== schema[key]) return null;
  }
  return { type: raw.type, payload: { ...raw.payload } };
}

export function routeBridgeMessage(raw, mode = "universal") {
  const message = validateBridgeMessage(raw);
  if (!message) return { ok: false, reason: "schema" };
  if (message.type === "openKeplrBrowser") {
    return { ok: true, link: buildKeplrLink("web-browser", message.payload, mode) };
  }
  return { ok: true, link: buildKeplrLink("show-address", message.payload, mode) };
}
