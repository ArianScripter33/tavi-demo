from __future__ import annotations

import hashlib
import html
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import Response

_STATIC_DIR = Path(__file__).resolve().parent / "static"

TAVI_FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32' "
    "width='32' height='32' fill='none'>"
    "<rect width='32' height='32' rx='8' fill='#231F1D'/>"
    "<path d='M14.8 10.5H10.5C7.462 10.5 5 12.962 5 16C5 19.038 7.462 21.5 10.5 21.5H13.5"
    "C15.157 21.5 16.5 20.157 16.5 18.5' stroke='#F6F3EC' stroke-width='2.3' "
    "stroke-linecap='round'/>"
    "<path d='M17.2 21.5H21.5C24.538 21.5 27 19.038 27 16C27 12.962 24.538 10.5 21.5 10.5H18.5"
    "C16.843 10.5 15.5 11.843 15.5 13.5' stroke='#F6F3EC' stroke-width='2.3' "
    "stroke-linecap='round'/>"
    "<circle cx='16' cy='16' r='2.6' fill='#12805C'/>"
    "</svg>"
)

TAVI_LOGO_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 128 28' width='112' height='25' "
    "fill='none' role='img' aria-label='TAVI'>"
    "<g transform='translate(0 2)'>"
    "<path d='M18.5 4H12C7.582 4 4 7.582 4 12C4 16.418 7.582 20 12 20H16.5"
    "C18.985 20 21 17.985 21 15.5' stroke='#231F1D' stroke-width='2.6' stroke-linecap='round'/>"
    "<path d='M21.5 20H28C32.418 20 36 16.418 36 12C36 7.582 32.418 4 28 4H23.5"
    "C21.015 4 19 6.015 19 8.5' stroke='#231F1D' stroke-width='2.6' stroke-linecap='round'/>"
    "<circle cx='20' cy='12' r='3.2' fill='#12805C'/>"
    "</g>"
    "<text x='48' y='21' fill='#231F1D' "
    "font-family=\"-apple-system, BlinkMacSystemFont, 'SF Pro Display', system-ui, sans-serif\" "
    "font-size='20' font-weight='700' letter-spacing='0.06em'>TAVI</text>"
    "</svg>"
)

TAVI_TAGLINE_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 640 118' width='100%' "
    "class='tavi-tagline-svg' role='img' aria-label='Cuentas claras, negocios largos.'>"
    "<text x='392' y='40' text-anchor='middle' fill='#231F1D' "
    "font-family=\"Georgia, 'Times New Roman', serif\" font-style='italic' font-weight='700' "
    "font-size='34' letter-spacing='-0.01em' transform='rotate(-3 392 40)'>negocios</text>"
    "<text x='320' y='92' text-anchor='middle' fill='#231F1D' "
    "font-family=\"Georgia, 'Times New Roman', serif\" font-weight='600' "
    "font-size='38' letter-spacing='-0.02em'>"
    "<tspan>Cuentas claras, </tspan>"
    "<tspan fill='#7D736A' font-weight='500' text-decoration='line-through' "
    "text-decoration-color='#C47D63'>amistades</tspan>"
    "<tspan> largos.</tspan>"
    "</text>"
    "<path d='M312 83 C352 77, 426 76, 472 80' fill='none' stroke='#C47D63' "
    "stroke-width='3.6' stroke-linecap='round' opacity='0.88'/>"
    "</svg>"
)

ICON_WEB = (
    "<svg viewBox='0 0 20 20' width='18' height='18' fill='none' stroke='currentColor' "
    "stroke-width='1.5' aria-hidden='true'>"
    "<circle cx='10' cy='10' r='8'/><ellipse cx='10' cy='10' rx='3.4' ry='8'/>"
    "<path d='M2 10h16'/></svg>"
)

ICON_WHATSAPP = (
    "<svg viewBox='0 0 20 20' width='18' height='18' fill='none' stroke='currentColor' "
    "stroke-width='1.65' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
    "<path d='M10 3a7 7 0 0 0-6.06 10.5L3 17l3.6-.92A7 7 0 1 0 10 3Z'/>"
    "<path d='M7.6 8.2c.2-.4.5-.5.8-.3l.8.6c.2.2.3.5.1.8l-.3.4c.4.8 1.1 1.5 1.9 1.9l.4-.3"
    "c.3-.2.6-.1.8.1l.6.8c.2.3.1.6-.3.8-.7.4-1.7.3-2.9-.4-1.3-.7-2.2-1.9-2.5-3.1"
    "-.1-.6 0-1 .6-1.3Z'/></svg>"
)

ICON_MCP = (
    "<svg viewBox='0 0 20 20' width='18' height='18' fill='none' stroke='currentColor' "
    "stroke-width='1.65' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
    "<circle cx='5' cy='10' r='2.2'/><circle cx='15' cy='5.5' r='2.2'/>"
    "<circle cx='15' cy='14.5' r='2.2'/>"
    "<path d='M7.1 9.1 12.9 6.4M7.1 10.9l5.8 2.7'/></svg>"
)

ICON_SHIELD = (
    "<svg viewBox='0 0 20 20' width='18' height='18' fill='none' stroke='currentColor' "
    "stroke-width='1.65' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
    "<path d='M10 2.5 16 5v4.8c0 3.7-2.5 6.4-6 7.7-3.5-1.3-6-4-6-7.7V5l6-2.5Z'/>"
    "<path d='m7.5 10.2 1.7 1.7 3.4-3.6'/></svg>"
)

ICON_QR = (
    "<svg viewBox='0 0 20 20' width='18' height='18' fill='none' stroke='currentColor' "
    "stroke-width='1.65' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
    "<rect x='3' y='3' width='5.5' height='5.5' rx='1'/>"
    "<rect x='11.5' y='3' width='5.5' height='5.5' rx='1'/>"
    "<rect x='3' y='11.5' width='5.5' height='5.5' rx='1'/>"
    "<path d='M12 12h1.5v1.5H12zM15.5 12H17v1.5h-1.5zM12 15.5h1.5V17H12zM15 15h2v2'/></svg>"
)

_WATERMARK_URI = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='180' height='120' "
    "viewBox='0 0 180 120' fill='none'%3E%3Cg opacity='0.042' transform='translate(70 48)'%3E"
    "%3Cpath d='M18.5 4H12C7.582 4 4 7.582 4 12C4 16.418 7.582 20 12 20H16.5C18.985 20 21 "
    "17.985 21 15.5' stroke='%23231F1D' stroke-width='1.8' stroke-linecap='round'/%3E"
    "%3Cpath d='M21.5 20H28C32.418 20 36 16.418 36 12C36 7.582 32.418 4 28 4H23.5C21.015 4 "
    "19 6.015 19 8.5' stroke='%23231F1D' stroke-width='1.8' stroke-linecap='round'/%3E"
    "%3Ccircle cx='20' cy='12' r='2.4' fill='%2312805C'/%3E%3C/g%3E%3C/svg%3E"
)

TAVI_CSS = """\
:root {
  --tavi-bone: #F6F3EC;
  --tavi-surface: #FBF9F5;
  --tavi-concrete: #E7E1D6;
  --tavi-border: #DDD5C7;
  --tavi-espresso: #231F1D;
  --tavi-muted: #635B55;
  --tavi-terracotta: #C47D63;
  --tavi-terracotta-ink: #8C4730;
  --tavi-terracotta-soft: #F6E9E3;
  --tavi-emerald: #12805C;
  --tavi-emerald-ink: #0D5E43;
  --tavi-emerald-soft: #E3F2EC;
  --tavi-shadow-soft: 0 12px 32px rgba(35, 31, 29, 0.06), 0 1px 2px rgba(35, 31, 29, 0.04);
  --tavi-shadow-float: 0 18px 42px rgba(35, 31, 29, 0.12), 0 2px 6px rgba(35, 31, 29, 0.05);
  --tavi-radius-sm: 10px;
  --tavi-radius-md: 18px;
  --tavi-radius-lg: 22px;
  --tavi-radius-pill: 999px;
  --font-sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", system-ui, sans-serif;
  --font-serif: Georgia, "Times New Roman", serif;
  --font-mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
}

*, *::before, *::after { box-sizing: border-box; }

html, body {
  margin: 0;
  background-color: var(--tavi-bone);
  background-image:
    radial-gradient(circle at 86% 6%, rgba(196, 125, 99, 0.10), transparent 40%),
    radial-gradient(circle at 10% 22%, rgba(18, 128, 92, 0.05), transparent 36%),
    url("__WATERMARK_URI__");
  color: var(--tavi-espresso);
  font-family: var(--font-sans);
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
}

a {
  color: var(--tavi-espresso);
  text-underline-offset: 3px;
}

a:focus-visible,
button:focus-visible,
label:focus-visible,
input:focus-visible + label {
  outline: 2px solid var(--tavi-emerald);
  outline-offset: 2px;
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    transition-duration: 0.01ms !important;
    scroll-behavior: auto !important;
  }
}

.tavi-shell {
  max-width: 680px;
  margin: 0 auto;
  padding: 22px 18px calc(96px + env(safe-area-inset-bottom, 0px));
}

.tavi-shell-landing {
  max-width: 1080px;
  margin: 0 auto;
  padding: 24px 20px 64px;
}

.tavi-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 18px;
  margin-bottom: 28px;
  border-bottom: 1px solid rgba(221, 213, 199, 0.7);
}

.tavi-brand-link { display: inline-flex; align-items: center; text-decoration: none; }

.tavi-nav-pill {
  display: inline-flex;
  align-items: center;
  padding: 8px 16px;
  border-radius: var(--tavi-radius-sm);
  background: var(--tavi-surface);
  border: 1px solid var(--tavi-border);
  font-size: 0.86rem;
  font-weight: 600;
  color: var(--tavi-espresso);
  text-decoration: none;
}

.tavi-nav-link {
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--tavi-muted);
  text-decoration: none;
}

.tavi-nav-link:hover { color: var(--tavi-espresso); }

.tavi-stack { display: flex; flex-direction: column; gap: 18px; }
.tavi-stack-lg { display: flex; flex-direction: column; gap: 36px; }

.tavi-hero-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 22px;
  align-items: center;
}

@media (min-width: 860px) {
  .tavi-hero-grid { grid-template-columns: 1.02fr 0.98fr; gap: 44px; }
}

.tavi-title {
  margin: 0 0 12px;
  font-size: clamp(1.75rem, 4.4vw, 2.55rem);
  line-height: 1.1;
  letter-spacing: -0.03em;
  font-weight: 700;
}

.tavi-h2 {
  margin: 0 0 10px;
  font-size: clamp(1.15rem, 2.4vw, 1.38rem);
  line-height: 1.22;
  letter-spacing: -0.02em;
  font-weight: 700;
}

.tavi-eyebrow {
  margin: 0 0 8px;
  font-size: 0.74rem;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--tavi-terracotta-ink);
}

.tavi-lead { margin: 0 0 22px; font-size: 1.02rem; color: var(--tavi-muted); }

.tavi-hero-intro .tavi-title { font-size: clamp(1.85rem, 4.6vw, 3.15rem); }
.tavi-hero-intro .tavi-lead { margin-bottom: 16px; max-width: 37ch; }
.tavi-hero-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 10px 16px; }
.tavi-hero-actions .tavi-btn { width: auto; }
.tavi-hero-channels { display: flex; flex-wrap: wrap; gap: 0 16px; }
@media (max-width: 420px) {
  .tavi-hero-actions, .tavi-hero-channels { column-gap: 10px; }
  .tavi-hero-actions .tavi-btn { padding-inline: 14px; }
}
.tavi-hero-channel {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 44px;
  font-size: 0.9rem;
}

.tavi-card {
  background: var(--tavi-surface);
  border: 1px solid var(--tavi-border);
  border-radius: var(--tavi-radius-md);
  padding: 22px;
  box-shadow: var(--tavi-shadow-soft);
}

.tavi-hero-stage { position: relative; min-width: 0; }

.tavi-hero-backdrop {
  position: relative;
  overflow: hidden;
  border-radius: var(--tavi-radius-lg);
  border: 1px solid var(--tavi-border);
  min-height: 172px;
  background:
    radial-gradient(circle at 75% 25%, rgba(196, 125, 99, 0.24), transparent 55%),
    linear-gradient(145deg, #EDE5D7 0%, #DFD3BF 52%, #CFC0A8 100%);
  box-shadow: var(--tavi-shadow-soft);
}

.tavi-hero-photo {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.tavi-floating-proof {
  position: relative;
  z-index: 2;
  margin: -72px 10px 0;
  background: var(--tavi-surface);
  border: 1px solid var(--tavi-border);
  border-radius: var(--tavi-radius-md);
  padding: 14px 16px;
  box-shadow: var(--tavi-shadow-float);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.tavi-proof-heading {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 2px 12px;
}

.tavi-proof-heading h2 { font-size: 0.96rem; line-height: 1.25; margin: 0; }

@media (min-width: 860px) {
  .tavi-hero-backdrop { min-height: 270px; }
  .tavi-floating-proof { margin: -88px 16px 0 36px; }
}

/* Toggle cero-JS Vista Dueña <-> Vista Cocina */
.tavi-role-radio {
  position: absolute;
  opacity: 0;
  pointer-events: none;
}

.tavi-role-tabs {
  display: inline-grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  padding: 4px;
  border-radius: var(--tavi-radius-pill);
  background: var(--tavi-concrete);
  width: fit-content;
}

.tavi-role-tab {
  padding: 5px 12px;
  border-radius: var(--tavi-radius-pill);
  font-size: 0.78rem;
  font-weight: 600;
  color: var(--tavi-muted);
  cursor: pointer;
  user-select: none;
}

#tavi-role-owner:checked ~ .tavi-role-tabs label[for="tavi-role-owner"],
#tavi-role-kitchen:checked ~ .tavi-role-tabs label[for="tavi-role-kitchen"] {
  background: var(--tavi-espresso);
  color: var(--tavi-bone);
}

#tavi-role-owner:focus-visible ~ .tavi-role-tabs label[for="tavi-role-owner"],
#tavi-role-kitchen:focus-visible ~ .tavi-role-tabs label[for="tavi-role-kitchen"] {
  outline: 2px solid var(--tavi-emerald);
  outline-offset: 2px;
}

.tavi-view-owner,
.tavi-view-kitchen { display: none; }

#tavi-role-owner:checked ~ .tavi-view-owner { display: flex; flex-direction: column; gap: 10px; }
#tavi-role-kitchen:checked ~ .tavi-view-kitchen {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.tavi-proof-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 10px;
  font-size: 0.86rem;
}

.tavi-proof-row + .tavi-proof-row {
  padding-top: 10px;
  border-top: 1px solid rgba(221, 213, 199, 0.65);
}

.tavi-story-grid, .tavi-stats-grid, .tavi-stats-grid-4, .tavi-usecase-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 14px;
}

@media (min-width: 720px) {
  .tavi-stats-grid-4 {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (min-width: 760px) {
  .tavi-story-grid, .tavi-stats-grid, .tavi-usecase-grid {
    grid-template-columns: repeat(3, 1fr);
  }
}

.tavi-story-step, .tavi-stat-card, .tavi-usecase-card {
  background: var(--tavi-surface);
  border: 1px solid var(--tavi-border);
  border-radius: var(--tavi-radius-md);
  padding: 18px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  text-decoration: none;
}

.tavi-stat-num {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
  font-size: clamp(1.65rem, 3vw, 2.1rem);
  font-weight: 700;
  letter-spacing: -0.03em;
  line-height: 1.05;
}

.tavi-stat-source {
  margin-top: auto;
  padding-top: 6px;
  font-size: 0.76rem;
  color: var(--tavi-muted);
}

.tavi-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 48px;
  width: 100%;
  padding: 12px 18px;
  border-radius: var(--tavi-radius-pill);
  font-family: var(--font-sans);
  font-weight: 600;
  font-size: 0.95rem;
  text-decoration: none;
  border: 1px solid transparent;
  cursor: pointer;
}

.tavi-btn-primary { background: var(--tavi-espresso); color: var(--tavi-bone); }
.tavi-btn-invert  { background: var(--tavi-bone); color: var(--tavi-espresso); }
.tavi-btn-outline {
  background: var(--tavi-surface);
  color: var(--tavi-espresso);
  border-color: var(--tavi-espresso);
}

.tavi-btn-row { display: grid; grid-template-columns: 1fr; gap: 10px; }

@media (min-width: 520px) {
  .tavi-btn-row { grid-template-columns: 1fr 1fr; }
}

.tavi-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 5px 12px;
  border-radius: var(--tavi-radius-pill);
  font-size: 0.8rem;
  font-weight: 600;
  letter-spacing: -0.01em;
  white-space: nowrap;
}

.tavi-pill-verified { background: var(--tavi-emerald-soft); color: var(--tavi-emerald-ink); }
.tavi-pill-verified::before {
  content: "";
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--tavi-emerald);
}

.tavi-pill-pending { background: var(--tavi-concrete); color: var(--tavi-muted); }
.tavi-pill-review  { background: var(--tavi-terracotta-soft); color: var(--tavi-terracotta-ink); }

.tavi-banner {
  background: var(--tavi-concrete);
  border: 1px solid var(--tavi-border);
  border-radius: var(--tavi-radius-sm);
  padding: 10px 14px;
  font-size: 0.85rem;
  color: var(--tavi-espresso);
}

.tavi-steps { display: flex; flex-wrap: wrap; gap: 8px; }
.tavi-step {
  padding: 6px 12px;
  border-radius: var(--tavi-radius-pill);
  font-size: 0.84rem;
  font-weight: 600;
  text-decoration: none;
  background: var(--tavi-surface);
  border: 1px solid var(--tavi-border);
  color: var(--tavi-muted);
}
.tavi-step.is-active {
  background: var(--tavi-espresso);
  border-color: var(--tavi-espresso);
  color: var(--tavi-bone);
}

.tavi-kv { display: grid; grid-template-columns: auto 1fr; gap: 10px 16px; margin: 0; }
.tavi-kv dt { color: var(--tavi-muted); font-size: 0.9rem; }
.tavi-kv dd { margin: 0; text-align: right; font-weight: 600; }

.tavi-amount, code, pre {
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums;
}

pre {
  margin: 10px 0 0;
  padding: 14px;
  background: var(--tavi-bone);
  border: 1px solid var(--tavi-border);
  border-radius: var(--tavi-radius-sm);
  overflow-x: auto;
  white-space: pre-wrap;
  font-size: 0.86rem;
}

.tavi-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.tavi-list-item {
  background: var(--tavi-surface);
  border: 1px solid var(--tavi-border);
  border-radius: var(--tavi-radius-md);
  padding: 16px 18px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.tavi-list-item.is-pending { opacity: 0.78; }

.tavi-row-between {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.tavi-kitchen-code {
  font-family: var(--font-mono);
  font-size: 1.6rem;
  font-weight: 700;
  line-height: 1.1;
  letter-spacing: -0.02em;
}

.tavi-qr-box {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
  padding: 20px;
  background: var(--tavi-surface);
  border: 1px solid var(--tavi-border);
  border-radius: var(--tavi-radius-md);
  text-align: center;
}

.tavi-qr-box img {
  border-radius: 12px;
  background: #FFFFFF;
  padding: 10px;
  border: 1px solid var(--tavi-border);
}

.tavi-note { font-size: 0.82rem; color: var(--tavi-muted); margin: 10px 0 0; }

.tavi-tagline-svg {
  width: 100%;
  max-width: 440px;
  height: auto;
  display: block;
  margin-bottom: 10px;
}

.tavi-footer {
  margin-top: 32px;
  padding-top: 22px;
  border-top: 1px solid var(--tavi-border);
  font-size: 0.85rem;
  color: var(--tavi-muted);
}

.tavi-footer-links { display: flex; flex-wrap: wrap; gap: 8px 14px; margin-top: 10px; }

.tavi-header-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.tavi-inline-form { display: inline-flex; margin: 0; }

.tavi-form-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 12px;
}

@media (min-width: 560px) {
  .tavi-form-grid { grid-template-columns: 1fr 1fr; }
  .tavi-field-full { grid-column: 1 / -1; }
}

.tavi-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 0.84rem;
  font-weight: 600;
  color: var(--tavi-espresso);
}

.tavi-input {
  width: 100%;
  min-height: 42px;
  padding: 9px 12px;
  border-radius: var(--tavi-radius-sm);
  border: 1px solid var(--tavi-border);
  background: var(--tavi-bone);
  color: var(--tavi-espresso);
  font-family: var(--font-sans);
  font-size: 0.94rem;
}

.tavi-input:focus-visible {
  outline: 2px solid var(--tavi-emerald);
  outline-offset: 1px;
}

.tavi-btn-sm {
  min-height: 36px;
  width: auto;
  padding: 7px 14px;
  font-size: 0.84rem;
}

.tavi-btn-danger {
  background: var(--tavi-terracotta-soft);
  color: var(--tavi-terracotta-ink);
  border-color: var(--tavi-terracotta);
}

.tavi-alert-ok {
  background: var(--tavi-emerald-soft);
  color: var(--tavi-emerald-ink);
  border: 1px solid rgba(18, 128, 92, 0.28);
  border-radius: var(--tavi-radius-sm);
  padding: 10px 14px;
  font-size: 0.88rem;
  font-weight: 600;
}

.tavi-alert-err {
  background: var(--tavi-terracotta-soft);
  color: var(--tavi-terracotta-ink);
  border: 1px solid rgba(196, 125, 99, 0.45);
  border-radius: var(--tavi-radius-sm);
  padding: 10px 14px;
  font-size: 0.88rem;
  font-weight: 600;
}

.tavi-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.88rem;
}

.tavi-table th,
.tavi-table td {
  text-align: left;
  padding: 12px 16px;
  border-bottom: 1px solid var(--tavi-border);
  vertical-align: top;
}

.tavi-table td:first-child {
  padding-right: 22px;
  white-space: nowrap;
}

.tavi-m0 { margin: 0; }
.tavi-mt0 { margin-top: 0; }
.tavi-mt-sm { margin: 6px 0 0; }
.tavi-mt-neg { margin-top: -10px; }
.tavi-dim { opacity: 0.78; }

.tavi-table th {
  font-size: 0.78rem;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--tavi-muted);
}

.tavi-section-head {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.tavi-prompt-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 14px;
}

@media (min-width: 780px) {
  .tavi-prompt-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}

.tavi-prompt-card {
  background: var(--tavi-surface);
  border: 1px solid var(--tavi-border);
  border-radius: var(--tavi-radius-md);
  padding: 18px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  box-shadow: var(--tavi-shadow-soft);
}

.tavi-prompt-quote {
  font-family: var(--font-sans);
  font-size: 0.92rem;
  font-weight: 600;
  color: var(--tavi-espresso);
  background: var(--tavi-bone);
  border-left: 3px solid var(--tavi-emerald);
  border-radius: 6px;
  padding: 9px 12px;
  margin: 0;
}

.tavi-personas-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 14px;
}

@media (min-width: 720px) {
  .tavi-personas-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}

.tavi-persona-card {
  background: var(--tavi-surface);
  border: 1px solid var(--tavi-border);
  border-radius: var(--tavi-radius-md);
  padding: 18px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  box-shadow: var(--tavi-shadow-soft);
}

.tavi-persona-tag {
  display: inline-flex;
  align-self: flex-start;
  font-size: 0.74rem;
  font-weight: 700;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  color: var(--tavi-emerald-ink);
  background: var(--tavi-emerald-soft);
  padding: 3px 9px;
  border-radius: 999px;
}

.tavi-persona-link {
  font-size: 0.85rem;
  font-weight: 600;
  color: var(--tavi-emerald-ink);
  text-decoration: none;
  margin-top: auto;
  padding-top: 4px;
}

.tavi-persona-link:hover { text-decoration: underline; }

.tavi-persona-links {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 14px;
  margin-top: auto;
  padding-top: 4px;
}

.tavi-persona-links .tavi-persona-link {
  margin-top: 0;
  padding-top: 0;
}

""".replace("__WATERMARK_URI__", _WATERMARK_URI)

_CSS_VERSION = hashlib.sha256(TAVI_CSS.encode("utf-8")).hexdigest()[:12]
_FAVICON_VERSION = hashlib.sha256(TAVI_FAVICON_SVG.encode("utf-8")).hexdigest()[:12]
FAVICON_VERSION = _FAVICON_VERSION
_CHAT_CSS_BYTES = (_STATIC_DIR / "tavi-chat.css").read_bytes()
_CHAT_JS_BYTES = (_STATIC_DIR / "tavi-chat.js").read_bytes()
_AVATAR_BYTES = (_STATIC_DIR / "tavi-avatar.svg").read_bytes()
_APPROVE_JS_BYTES = (_STATIC_DIR / "tavi-approve.js").read_bytes()
CHAT_CSS_VERSION = hashlib.sha256(_CHAT_CSS_BYTES).hexdigest()[:12]
CHAT_JS_VERSION = hashlib.sha256(_CHAT_JS_BYTES).hexdigest()[:12]
AVATAR_VERSION = hashlib.sha256(_AVATAR_BYTES).hexdigest()[:12]
APPROVE_JS_VERSION = hashlib.sha256(_APPROVE_JS_BYTES).hexdigest()[:12]


def render_tagline_html() -> str:
    return TAVI_TAGLINE_SVG


def render_page(
    *,
    title: str,
    body_html: str,
    header_right_html: str = "",
    footer_html: str = "",
    wide: bool = False,
    og_description: str = (
        "Pide anticipos CoDi desde tu chat y confirma exactamente qué pedido puede empezar "
        "tu equipo. Capa no custodial para negocios en México."
    ),
    og_image_path: str = "/static/og-tavi.png",
) -> str:
    shell_cls = "tavi-shell-landing tavi-stack-lg" if wide else "tavi-shell tavi-stack"
    footer_block = f"<footer class='tavi-footer'>{footer_html}</footer>" if footer_html else ""
    esc_title = html.escape(title)
    esc_desc = html.escape(og_description)
    esc_img = html.escape(og_image_path)
    return (
        "<!doctype html><html lang='es'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{esc_title}</title>"
        f"<meta name='description' content='{esc_desc}'>"
        "<meta property='og:type' content='website'>"
        f"<meta property='og:title' content='{esc_title}'>"
        f"<meta property='og:description' content='{esc_desc}'>"
        f"<meta property='og:image' content='{esc_img}'>"
        "<meta name='twitter:card' content='summary_large_image'>"
        f"<link rel='icon' type='image/svg+xml' href='/static/favicon.svg?v={_FAVICON_VERSION}'>"
        f"<link rel='stylesheet' href='/static/tavi.css?v={_CSS_VERSION}'>"
        "</head><body>"
        f"<main class='{shell_cls}'>"
        "<header class='tavi-header'>"
        f"<a class='tavi-brand-link' href='/'>{TAVI_LOGO_SVG}</a>"
        f"{header_right_html}"
        "</header>"
        f"{body_html}"
        f"{footer_block}"
        "</main></body></html>"
    )


def build_static_assets_router() -> APIRouter:
    router = APIRouter()

    @router.get("/static/tavi.css")
    def tavi_css() -> Response:
        return Response(
            content=TAVI_CSS,
            media_type="text/css; charset=utf-8",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @router.get("/static/favicon.svg")
    def tavi_favicon() -> Response:
        return Response(
            content=TAVI_FAVICON_SVG,
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    hero_bytes = (_STATIC_DIR / "hero-taller.webp").read_bytes()
    og_bytes = (_STATIC_DIR / "og-tavi.png").read_bytes()

    @router.get("/static/hero-taller.webp")
    def tavi_hero_photo() -> Response:
        return Response(
            content=hero_bytes,
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @router.get("/static/og-tavi.png")
    def tavi_og_image() -> Response:
        return Response(
            content=og_bytes,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @router.get("/static/tavi-chat.css")
    def tavi_chat_css() -> Response:
        return Response(
            content=_CHAT_CSS_BYTES,
            media_type="text/css; charset=utf-8",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @router.get("/static/tavi-chat.js")
    def tavi_chat_js() -> Response:
        return Response(
            content=_CHAT_JS_BYTES,
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @router.get("/static/tavi-avatar.svg")
    def tavi_avatar_svg() -> Response:
        return Response(
            content=_AVATAR_BYTES,
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @router.get("/static/tavi-approve.js")
    def tavi_approve_js() -> Response:
        return Response(
            content=_APPROVE_JS_BYTES,
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    return router
