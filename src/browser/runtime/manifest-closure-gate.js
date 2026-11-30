const REQUIRED_ORDER = ["policy", "registry", "duty-registration", "ui"];

export function reuseDegree(rows) {
  const degree = new Map();
  for (const row of rows) {
    for (const file of new Set(row.code.map((c) => c.path))) {
      degree.set(file, (degree.get(file) || 0) + 1);
    }
  }
  return degree;
}

function checkLoadOrder(order, errors) {
  let last = -1;
  for (const stage of REQUIRED_ORDER) {
    const index = order.indexOf(stage);
    if (index < 0) {
      errors.push("load order missing stage: " + stage);
    } else if (index < last) {
      errors.push("load order violation at stage: " + stage);
    } else {
      last = index;
    }
  }
}

function checkBudgets(budgets, limits, errors) {
  const used = new Set(budgets.flatMap((item) => Object.keys(item)));
  for (const resource of used) {
    if (!(resource in limits.totals)) {
      errors.push("budget resource has no limit: " + resource);
    }
  }
  for (const resource of Object.keys(limits.totals)) {
    const sum = budgets.reduce((acc, item) => acc + (item[resource] || 0), 0);
    if (sum > limits.totals[resource]) {
      errors.push("budget " + resource + " sum " + sum + " exceeds " + limits.totals[resource]);
    }
  }
}

export function checkManifestClosure({ rows, registryModules, manifest, existingFiles, budgets, limits }) {
  const errors = [];
  const registry = new Set(registryModules);
  const exists = new Set(existingFiles);
  const profile = new Set(manifest.dutyProfile);
  const claimed = new Set();

  for (const row of rows) {
    if (!exists.has(row.doc)) errors.push(row.id + ": missing doc " + row.doc);
    if (row.code.length === 0) errors.push(row.id + ": doc has no code files");
    for (const { path, kind } of row.code) {
      claimed.add(path);
      if (!exists.has(path)) errors.push(row.id + ": missing code " + path);
      if (kind === "duty") {
        if (!registry.has(path)) errors.push(row.id + ": duty not in registry " + path);
        if (!profile.has(path)) errors.push(row.id + ": duty not in manifest profile " + path);
      }
    }
  }

  for (const path of registry) {
    if (!claimed.has(path)) errors.push("registry module not claimed by any row: " + path);
  }
  for (const path of profile) {
    if (!claimed.has(path)) errors.push("manifest duty not claimed by any row: " + path);
  }

  for (const [file, count] of reuseDegree(rows)) {
    const allowed = limits.maxReuse[file] || 1;
    if (count > allowed) errors.push("reuse " + count + " exceeds " + allowed + " for " + file);
  }

  checkLoadOrder(manifest.loadOrder, errors);
  checkBudgets(budgets, limits, errors);

  return { ok: errors.length === 0, errors };
}
