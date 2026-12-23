# Slowfriend official website

Single-page static site for Slowfriend: modern skeleton, old-time skin
(letter paper, stamps, postmarks). English by default, Simplified Chinese
toggle without reload. Zero runtime dependencies — the brief allows
"Astro (or equivalent static generation)"; this first batch uses a small
Node build script so it can be built and checked anywhere Node runs,
with no install step.

Status: **first local batch for review** (小江 reviews, owner approves
merge). Not deployed. No DNS/Tunnel changes are part of this work.

## Build, check, preview

Requires Node ≥ 18. No `npm install` needed (no dependencies).

```sh
cd website
node scripts/build.mjs     # renders character cards into dist/index.html
node scripts/check.mjs     # content/structure/red-line checks on dist/
python3 -m http.server 4173 --directory dist   # preview at http://localhost:4173
```

`npm run build|check|preview` do the same where npm is available.
CI (`.github/workflows/website.yml`) runs build + check on PRs touching
`website/**` and uploads `website/dist` as a preview artifact.

## Layout

- `src/index.html` — page template (English copy in HTML; readable without JS)
- `src/styles.css` — paper/stamp/postmark design system, reduced-motion safe
- `src/app.js` — ZH dictionary + language toggle + postmark date
- `src/data/characters.json` — static snapshot of the 21 pen pals
  (public fields only), source `backend/app/characters.py` @ `e5bad8d`
- `scripts/build.mjs` — injects the 21 cards from the snapshot into `dist/`
- `scripts/check.mjs` — guards the brief's red lines (see below)
- `COPY-DRAFT.md` — full EN/ZH copy for owner/小江 review (draft)

## Content rules baked into checks

- AI labelling + 18+ visible in the first screen; Ari labelled
  "an AI companion, not a human pen pal" / 「纯 AI 知己（非人类笔友）」.
- Reply rhythm only as verified: first reply ~1 hour, then free every
  3 days, members daily. Never "instant".
- CTA is "Coming soon" with no link until closed-testing link exists.
- Pricing structure only, no numbers, no unlaunched benefits.
- No invented user counts, testimonials, or media coverage.
- App visual is a CSS illustration labelled "Illustration — not a screenshot".

## Pending before launch (not done in this batch)

1. **Photos.** Final portraits live in the repo at
   `backend/app/static/photos/<id>/avatar.jpg` (Ari: final avatar is a robot sitting and looking at a paper plane — use the actual `AI01/avatar.jpg` file as-is).
   `build.mjs` copies each avatar into `dist/assets/photos/<id>.jpg` at
   build time (repo checkout / CI) and renders a lazy-loaded `<img>` with
   the AI label kept on every card; outside a checkout it falls back to
   the labelled stamp placeholder. No binary photos are committed under
   `website/`. Verify all 21 portraits appear in the CI preview artifact.
2. **Copy approval.** EN/ZH copy in `COPY-DRAFT.md` is a draft,
   including Chinese motto translations and the 1998 origin story
   (facts only, nothing invented). Owner confirms, 小江 reviews.
3. **Routing (stage 2, server/Tunnel owners).** The built `dist/` is
   served by the existing Singapore server; Cloudflare Tunnel adds
   `slowfriend.app` + `www` routes to it. Requirements for that stage:
   - `/` serves `dist/index.html`; static assets under the same origin.
   - `/privacy` and `/delete-account` must also resolve on the root
     domain (currently live under `api.slowfriend.app`) so Play can use
     root-domain URLs. This site only links to those paths.
   - API paths stay separate from website paths; no API behaviour change.
   - After the domain-zone transfer, re-verify Tunnel routes.
   - **Pre-launch verification (required):** before the root-domain URLs
     are submitted to Play or published anywhere, verify from outside
     that `https://slowfriend.app/privacy` and
     `https://slowfriend.app/delete-account` (and the `www` equivalents)
     return HTTP 200 with the correct page content, e.g.
     `curl -I https://slowfriend.app/privacy`. Until that check passes,
     keep using the live `api.slowfriend.app` URLs for Play.
4. **CTA link.** Replace "Coming soon" only when the closed-testing
   link is real.
5. **Prices.** Add numbers only from the Play store listing.

## Deferred (decided for v1)

- Dark "writing at night" mode, Traditional Chinese toggle, and
  character filtering: all deferred until after the first launch;
  v1 ships English + Simplified Chinese, all 21 cards in one grid.
