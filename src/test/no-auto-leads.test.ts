import fs from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

/**
 * Nothing may ever enter Leads automatically: leads are added only by a button
 * click - on the analysis result page ("Add" / "Add all"), or in the Google
 * Sheet dialog (you tick the people, then "Add to Leads").
 * This guard fails if another file starts calling saveLeads / addLeads.
 */
const SRC = path.resolve(__dirname, "..");
function walk(dir: string, out: string[] = []): string[] {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) {
      if (e.name !== "test") walk(p, out);
    } else if (/\.tsx?$/.test(e.name)) out.push(p);
  }
  return out;
}

describe("leads are only added by your own click", () => {
  it("only the analysis result page calls saveLeads, and only inside click handlers", () => {
    const callers = walk(SRC)
      .filter((f) => /\bsaveLeads\(/.test(fs.readFileSync(f, "utf8")))
      .map((f) => path.relative(SRC, f).replace(/\\/g, "/"))
      // the store defines it; the type declares it
      .filter((f) => f !== "lib/store.tsx");
    expect(callers).toEqual(["routes/analysis/$runId.tsx"]);
    const page = fs.readFileSync(path.join(SRC, "routes/analysis/$runId.tsx"), "utf8");
    const calls = [...page.matchAll(/saveLeads\(/g)].length;
    // addOne + addSelected, each a plain function wired to a button
    expect(calls).toBe(2);
    expect(page).toMatch(/const addOne = /);
    expect(page).toMatch(/const addSelected = /);
    expect(page).not.toMatch(/useEffect\([^)]*saveLeads/s);
  });

  it("no code path adds leads from an effect or from the agent poll", () => {
    const store = fs.readFileSync(path.join(SRC, "lib/store.tsx"), "utf8");
    // addLeads is only reached through saveLeads and importSheetLeads
    expect([...store.matchAll(/svc\.addLeads\(/g)].length).toBe(2);
    const callers = walk(SRC)
      .filter((f) => /importSheetLeads\(/.test(fs.readFileSync(f, "utf8")))
      .map((f) => path.relative(SRC, f).replace(/\\/g, "/"));
    expect(callers).toEqual(["components/sheet-panel.tsx"]);
    const panel = fs.readFileSync(path.join(SRC, "components/sheet-panel.tsx"), "utf8");
    expect([...panel.matchAll(/importSheetLeads\(/g)].length).toBe(1); // inside add(), wired to the button
    expect(panel).toContain("<Button onClick={add}");
    expect(panel).not.toMatch(/useEffect\(/);
  });
});
