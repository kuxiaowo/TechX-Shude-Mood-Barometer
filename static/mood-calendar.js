import { items, pairs, special, matchMood } from "./mood-rules.js";

function addRow(id, cells) {
  const row = document.getElementById(id).insertRow();
  for (const text of cells) row.insertCell().textContent = text;
}
for (const item of items) addRow("single-rules", [item.label, item.group, ...item.faces]);
for (const pair of pairs) addRow("pair-rules", [pair.a + " + " + pair.b, pair.emoji + " " + pair.label]);
for (const mood of Object.values(special)) addRow("other-rules", [mood.rule, mood.emoji + " " + mood.label]);

const preview = document.getElementById("mood-preview");
const moods = new Map();
let active = null;
let lastPointer = "";
let tappedPreview = false;

function line(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  preview.append(node);
}

function hide() {
  if (active) active.removeAttribute("aria-describedby");
  active = null;
  preview.hidden = true;
}

function show(cell, touch = false) {
  hide();
  active = cell;
  const mood = moods.get(cell);
  preview.replaceChildren();
  line("strong", mood.emoji + " " + mood.label);
  line("small", cell.dataset.date);
  if (!mood.details.length && mood.rule) line("span", mood.rule);
  for (const item of mood.details) {
    line("span", item.label + "　" + item.score + "/5");
  }
  if (touch) line("small", "再点一次日期查看详情");
  preview.hidden = false;
  cell.setAttribute("aria-describedby", preview.id);
  positionPreview();
}

function positionPreview() {
  if (!active) return;
  const rect = active.getBoundingClientRect();
  if (rect.bottom < 0 || rect.top > innerHeight) return hide();
  const x = rect.left + (rect.width - preview.offsetWidth) / 2;
  const above = rect.top - preview.offsetHeight - 8;
  const y = above >= 8 ? above : rect.bottom + 8;
  preview.style.left = Math.max(8, Math.min(x, innerWidth - preview.offsetWidth - 8)) + "px";
  preview.style.top = Math.max(8, Math.min(y, innerHeight - preview.offsetHeight - 8)) + "px";
}

for (const cell of document.querySelectorAll(".calendar-grid .has-entry")) {
  const face = cell.querySelector(".calendar-day-emoji");
  let mood;
  if (cell.hasAttribute("data-answers")) {
    let answers;
    try {
      answers = JSON.parse(cell.dataset.answers);
    } catch {
      // Incomplete historical records still link to the original entry.
    }
    mood = matchMood(answers);
    face.textContent = mood.emoji;
    cell.setAttribute("aria-label", cell.dataset.date + "，" + mood.label + "，查看量表");
  } else {
    mood = { emoji: face.textContent, label: "旧版心情存档", details: [] };
  }
  moods.set(cell, mood);
  cell.addEventListener("pointerenter", event => {
    if (event.pointerType === "mouse") show(cell);
  });
  cell.addEventListener("pointerleave", event => {
    if (event.pointerType === "mouse" && active === cell) hide();
  });
  cell.addEventListener("focus", () => {
    if (cell.matches(":focus-visible") && lastPointer !== "touch") show(cell);
  });
  cell.addEventListener("blur", () => { if (active === cell) hide(); });
  cell.addEventListener("click", event => {
    if (event.detail && lastPointer !== "mouse" && !tappedPreview) {
      event.preventDefault();
      show(cell, true);
    }
  });
}
document.addEventListener("pointerdown", event => {
  lastPointer = event.pointerType;
  tappedPreview = Boolean(active?.contains(event.target));
  if (!tappedPreview) hide();
});
document.addEventListener("keydown", event => {
  lastPointer = "";
  if (event.key === "Escape") hide();
});
window.addEventListener("scroll", positionPreview, { passive: true });
window.addEventListener("resize", hide);
