import fs from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

import { translate } from "@/lib/i18n";
import { ZH } from "@/lib/i18n-zh";

const SRC = path.resolve(__dirname, "..");
function walk(dir: string, out: string[] = []): string[] {
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) {
      if (e.name !== "test" && e.name !== "ui") walk(p, out);
    } else if (/\.tsx?$/.test(e.name) && !e.name.endsWith(".gen.ts") && e.name !== "i18n-zh.ts") out.push(p);
  }
  return out;
}

// Strings that are the same in both languages (technical names, examples).
const SAME = new Set([
  "AIza…",
  "JSON",
  "Gemini",
  "gemini-3.8-flash",
  "llama3.1:8b",
  "eyJhbGciOi… or sb_publishable_…",
  "https://www.facebook.com/groups/…",
  "https://xyzcompany.supabase.co",
  "postgresql://user:password@host:5432/db",
]);

describe("translation layer", () => {
  it("English is the default and the key itself", () => {
    expect(translate("Save instructions", undefined, "en")).toBe("Save instructions");
    expect(translate("{n} unread", { n: 3 }, "en")).toBe("3 unread");
  });
  it("Chinese fills placeholders and falls back to English for unknown text", () => {
    expect(translate("{n} unread", { n: 3 }, "zh")).toBe("3 条未读");
    expect(translate("A brand new sentence", undefined, "zh")).toBe("A brand new sentence");
  });
  it("has no empty Chinese entries and keeps every {placeholder}", () => {
    for (const [k, v] of Object.entries(ZH)) {
      expect(v.trim(), k).not.toBe("");
      const holes = (s: string) => (s.match(/\{[a-zA-Z]+\}/g) ?? []).sort().join(",");
      expect(holes(v), k).toBe(holes(k));
    }
  });
  it("every literal text passed to t()/tr() in the app has a Chinese translation", () => {
    const missing = new Set<string>();
    const re = /\b(?:tr|t)\(\s*("(?:[^"\\]|\\.)*")/g;
    for (const file of walk(SRC)) {
      const text = fs.readFileSync(file, "utf8");
      for (const m of text.matchAll(re)) {
        let key: string;
        try {
          key = JSON.parse(m[1]!) as string;
        } catch {
          continue;
        }
        if (/[A-Za-z]{2}/.test(key) && !ZH[key] && !SAME.has(key)) missing.add(key);
      }
    }
    expect([...missing].sort()).toEqual([]);
  });
});
