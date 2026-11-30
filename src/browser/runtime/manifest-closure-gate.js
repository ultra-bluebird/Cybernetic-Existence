export function reuseDegree(rows) {
  const degree = new Map();
  for (const row of rows) {
    for (const file of row.code) {
      degree.set(file, (degree.get(file) || 0) + 1);
    }
  }
  return degree;
}

export function checkManifestClosure({ rows, registryModules, manifest, existingFiles, budgets, limits }) {
  const errors = [];
  const registry = new Set(registryModules);
  const exists = new Set(existingFiles);
  const listed = new Set(manifest.dutyProfile);

  for (const row of rows) {
    if (!exists.has(row.doc)) errors.push(row.id + ": missing doc " + row.doc);
    if (row.code.length === 0) errors.push(row.id + ": doc has no code files");
    for (const file of row.code) {
      if (!exists.has(file)) errors.push(row.id + ": missing code " + file);
      if (file.endsWith("-duty.js") && !registry.has(file)) {
        errors.push(row.id + ": duty not in module registry " + file);
      }
      if (file.endsWith("-duty.js") && !listed.has(file)) {
        errors.push(row.id + ": duty not in manifest profile " + file);
      }
    }
  }

  for (const [file, count] of reuseDegree(rows)) {
    const allowed = limits.maxReuse[file] || 1;
    if (count > allowed) errors.push("reuse " + count + " exceeds " + allowed + " for " + file);
  }

  const order = manifest.loadOrder;
  const policyIndex = order.indexOf("policy");
  const registerIndex = order.indexOf("duty-registration");
  if (policyIndex < 0 || registerIndex < 0 || policyIndex > registerIndex) {
    errors.push("policy must load before duty registration");
  }

  for (const resource of Object.keys(limits.totals)) {
    const sum = budgets.reduce((acc, item) => acc + (item[resource] || 0), 0);
    if (sum > limits.totals[resource]) {
      errors.push("budget " + resource + " sum " + sum + " exceeds " + limits.totals[resource]);
    }
  }

  return { ok: errors.length === 0, errors };
}
