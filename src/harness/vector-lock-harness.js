export function canonicalEncode(value) {
  if (value === null || typeof value === "boolean") return JSON.stringify(value);
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new Error("non-finite number");
    return JSON.stringify(value);
  }
  if (typeof value === "string") return JSON.stringify(value.normalize("NFC"));
  if (Array.isArray(value)) return "[" + value.map(canonicalEncode).join(",") + "]";
  if (typeof value === "object") {
    const keys = Object.keys(value).sort();
    return "{" + keys.map((k) => JSON.stringify(k.normalize("NFC")) + ":" + canonicalEncode(value[k])).join(",") + "}";
  }
  throw new Error("unsupported type: " + typeof value);
}

export async function runVectorLock(vectors, implementations) {
  const names = Object.keys(implementations);
  if (names.length < 2) throw new Error("need at least two implementations");
  const divergences = [];
  for (const vector of vectors) {
    const outputs = {};
    for (const name of names) {
      try {
        outputs[name] = canonicalEncode(await implementations[name](vector.input));
      } catch (error) {
        outputs[name] = "ERROR:" + error.message;
      }
    }
    const distinct = new Set(Object.values(outputs));
    const expected = vector.expected === undefined ? null : canonicalEncode(vector.expected);
    const mismatch = expected !== null && Object.values(outputs).some((o) => o !== expected);
    if (distinct.size > 1 || mismatch) {
      divergences.push({ id: vector.id, outputs, expected });
    }
  }
  return { total: vectors.length, divergent: divergences.length, divergences };
}
