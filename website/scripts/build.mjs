#!/usr/bin/env node
/* Zero-dependency static build: renders character cards from the snapshot
   JSON into index.html (so the page is complete without JS) and copies
   assets to dist/. Run: node scripts/build.mjs */
import { readFileSync, writeFileSync, mkdirSync, copyFileSync, rmSync, existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const src = join(root, "src");
const dist = join(root, "dist");

const esc = (s) => String(s).replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const data = JSON.parse(readFileSync(join(src, "data", "characters.json"), "utf8"));
const chars = data.characters;
if (chars.length !== 21) throw new Error(`Expected 21 characters, got ${chars.length}`);

function initials(name) {
  const clean = name.replace(/[（(].*?[）)]/g, "").replace(/[“”"]/g, "").trim();
  const parts = clean.split(/\s+/).filter(Boolean);
  if (parts.length >= 2 && /^[A-Za-z]/.test(parts[0]))
    return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
  return clean.slice(0, 2);
}

// Final portraits live in the repo at backend/app/static/photos/<id>/avatar.jpg.
// In a repo checkout (local branch or CI) the build copies each avatar into
// dist/assets/photos/ and renders a real <img>; outside a checkout (no photo
// files present) it falls back to the labelled stamp placeholder.
const repoRoot = join(root, "..");
let photosCopied = 0;
function photoFor(c) {
  const candidates = [
    join(repoRoot, "backend", "app", "static", "photos", c.id, "avatar.jpg"),
    join(src, "assets", "photos", `${c.id}.jpg`),
  ];
  return candidates.find((f) => existsSync(f)) || null;
}

function card(c) {
  const ari = c.id === "AI01";
  const labelEn = ari ? "Ari · an AI companion, not a human pen pal" : "AI virtual character";
  const labelZh = ari ? "Ari · 纯 AI 知己（非人类笔友）" : "AI 虚拟人物";
  const ageEn = c.age ? `, ${c.age}` : "";
  const ageZh = c.age ? `，${c.age} 岁` : "";
  const photo = photoFor(c);
  let stamp;
  if (photo) {
    mkdirSync(join(dist, "assets", "photos"), { recursive: true });
    copyFileSync(photo, join(dist, "assets", "photos", `${c.id}.jpg`));
    photosCopied += 1;
    stamp = `<div class="card-stamp card-photo"><img src="assets/photos/${esc(c.id)}.jpg" alt="AI-generated portrait of ${esc(c.name)}" loading="lazy" width="400" height="400"></div>`;
  } else {
    stamp = `<div class="card-stamp" role="img" aria-label="Placeholder stamp for ${esc(c.name)} — portrait joins in the release build">
        <span class="mono" aria-hidden="true">${esc(initials(c.name))}</span>
        <span class="cid" aria-hidden="true">${esc(c.id)}</span>
      </div>`;
  }
  return `    <article class="card${ari ? " ari" : ""}" data-character="${esc(c.id)}">
      ${stamp}
      <h3>${esc(c.name)}${esc(ageEn)}</h3>
      <p class="meta" data-en="${esc(c.occupationEn)} · ${esc(c.cityEn)}" data-zh="${esc(c.occupationZh)} · ${esc(c.cityZh)}${esc(ageZh)}">${esc(c.occupationEn)} · ${esc(c.cityEn)}</p>
      <p class="motto" data-en="“${esc(c.mottoEn)}”" data-zh="“${esc(c.mottoZh)}”">“${esc(c.mottoEn)}”</p>
      <span class="ai-label" data-en="${esc(labelEn)}" data-zh="${esc(labelZh)}">${esc(labelEn)}</span>
    </article>`;
}

rmSync(dist, { recursive: true, force: true });
mkdirSync(join(dist, "data"), { recursive: true });

let html = readFileSync(join(src, "index.html"), "utf8");
if (!html.includes("<!--CHARACTERS-->")) throw new Error("index.html is missing the <!--CHARACTERS--> placeholder");
html = html.replace("<!--CHARACTERS-->", chars.map(card).join("\n"));

writeFileSync(join(dist, "index.html"), html);
for (const f of ["styles.css", "app.js", "favicon.svg"]) copyFileSync(join(src, f), join(dist, f));
copyFileSync(join(src, "data", "characters.json"), join(dist, "data", "characters.json"));
console.log(`Built dist/index.html with ${chars.length} character cards, ${photosCopied} portraits copied (snapshot source commit ${data.source.commit}).`);
