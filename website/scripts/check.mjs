#!/usr/bin/env node
/* Content/structure checks for the built site. Run after build:
   node scripts/build.mjs && node scripts/check.mjs */
import { readFileSync, statSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const dist = join(root, "dist");
const html = readFileSync(join(dist, "index.html"), "utf8");
const js = readFileSync(join(dist, "app.js"), "utf8");
const data = JSON.parse(readFileSync(join(dist, "data", "characters.json"), "utf8"));

let failures = 0;
const check = (name, ok) => { console.log(`${ok ? "ok" : "FAIL"} - ${name}`); if (!ok) failures++; };

// Characters
check("21 characters in snapshot", data.characters.length === 21);
check("21 cards rendered", (html.match(/data-character=/g) || []).length === 21);
check("Ari present with EN label", html.includes("Ari · an AI companion, not a human pen pal"));
check("Ari ZH label present", html.includes("Ari · 纯 AI 知己（非人类笔友）"));
check("20 AI virtual character card labels", (html.match(/class="ai-label"[^>]*>AI virtual character</g) || []).length === 20);
check("no private character fields leaked", !/life_history|personality|boundaries/.test(JSON.stringify(data)));

// Required copy / red lines
for (const s of ["18+ only", "coming soon", "in about a minute", "every three days",
  "support@slowfriend.app", 'href="/privacy"', 'href="/delete-account"',
  "1998", "Illustration — not a screenshot", "AI virtual pen pals, clearly labelled"])
  check(`contains: ${s}`, html.includes(s));
check("no fake download/store links", !/play\.google\.com|apps\.apple\.com|href="#download"/i.test(html));
check("no price figures", !/[$¥€£]\s?\d|\d+(\.\d+)?\s?(USD|CNY|RMB|元\/|per month|\/month)/i.test(html));
check("no invented user counts/testimonials", !/\d[\d,]*\+?\s*(users|downloads|members joined)/i.test(html));
check("never promises instant replies", !/instant repl|replies instantly|即时回复/.test(html + js));

// Structure / a11y / i18n
check("lang=en default", html.includes('<html lang="en">'));
check("skip link", html.includes('class="skip"'));
check("language toggle button", html.includes('id="langToggle"'));
const keys = [...html.matchAll(/data-i18n="([A-Za-z0-9]+)"/g)].map((m) => m[1]);
const missing = [...new Set(keys)].filter((k) => !new RegExp(`\\b${k}:`).test(js));
check(`all ${new Set(keys).size} i18n keys have ZH copy`, missing.length === 0);
if (missing.length) console.log("  missing ZH keys:", missing.join(", "));
check("reduced-motion respected", readFileSync(join(dist, "styles.css"), "utf8").includes("prefers-reduced-motion"));
check("no external resources", !/(src|href)="https?:\/\//.test(html));

// Size budget (brief: first screen < 200KB excluding photos)
const bytes = ["index.html", "styles.css", "app.js"].reduce((n, f) => n + statSync(join(dist, f)).size, 0);
check(`html+css+js ${(bytes / 1024).toFixed(1)}KB < 200KB`, bytes < 200 * 1024);

if (failures) { console.error(`\n${failures} check(s) failed`); process.exit(1); }
console.log("\nAll checks passed.");
