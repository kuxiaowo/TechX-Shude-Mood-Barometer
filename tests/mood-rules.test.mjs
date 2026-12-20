import { test } from "node:test";
import assert from "node:assert/strict";
import { items, matchMood, pairs } from "../static/mood-rules.js";

function answers(score, changes = {}) {
  return { ...Object.fromEntries(items.map(item => [item.key, score])), ...changes };
}

test("each single item has three levels, and similar feelings count once", () => {
  for (const item of items) {
    for (const score of [3, 4, 5]) {
      const mood = matchMood(answers(1, { [item.key]: score }));
      assert.equal(mood.emoji, item.faces[score - 3]);
      assert.equal(mood.details.length, 1);
    }
  }
  assert.equal(matchMood(answers(1, { cheerful: 4, happy: 5, joyful: 4 })).emoji, "😆");
  assert.equal(matchMood(answers(1, { afraid: 5, scared: 5 })).label, "害怕");
});

test("all 21 distinct pairs match regardless of which score is higher", () => {
  const groups = [...new Set(items.map(item => item.group))];
  assert.equal(groups.length, 7);
  assert.equal(pairs.length, 21);
  for (const [i, a] of groups.entries()) {
    for (const b of groups.slice(i + 1)) {
      const key = name => items.find(item => item.group === name).key;
      const mood = matchMood(answers(1, { [key(a)]: 4, [key(b)]: 5 }));
      assert.equal(mood.details.length, 2);
      assert.ok(mood.emoji && mood.label);
      assert.equal(mood.label, matchMood(answers(1, { [key(a)]: 5, [key(b)]: 4 })).label);
    }
  }
  assert.equal(matchMood(answers(1, { happy: 5, sad: 4 })).label, "悲喜交加");
});

test("multiple, mild, tied and incomplete responses", () => {
  assert.equal(matchMood(answers(2)).emoji, "😐");
  assert.equal(matchMood(answers(3)).emoji, "😶");
  assert.equal(matchMood(answers(1, { happy: 3, sad: 3, mad: 2 })).label, "悲伤、难过");
  assert.equal(matchMood(answers(1, { happy: 3, sad: 3 })).label, "快乐");
  assert.equal(matchMood(answers(1, { happy: 4, lively: 5, proud: 4 })).emoji, "🤩");
  assert.equal(matchMood(answers(1, { sad: 5, mad: 4, afraid: 4 })).emoji, "😩");
  assert.equal(matchMood(answers(4)).emoji, "🫠");
  assert.equal(matchMood({}).emoji, "📝");
});
