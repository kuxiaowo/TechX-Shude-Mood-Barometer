// Item order follows the questionnaire. A tie within a group keeps its first item.
export const items = [
  ["cheerful", "心情愉快", "快乐", "🙂", "😊", "😁"],
  ["lively", "有活力", "活力", "😀", "⚡", "🤩"],
  ["happy", "快乐", "快乐", "😊", "😄", "😆"],
  ["joyful", "喜悦", "快乐", "😄", "🥳", "🤩"],
  ["proud", "自豪", "自豪", "😌", "😎", "🏆"],
  ["miserable", "痛苦、难受", "痛苦", "😞", "😣", "😫"],
  ["mad", "生气", "愤怒", "😒", "😠", "😡"],
  ["afraid", "害怕", "恐惧", "😟", "😰", "😨"],
  ["scared", "受到惊吓", "恐惧", "😮", "😧", "😱"],
  ["sad", "悲伤、难过", "悲伤", "🙁", "😢", "😭"],
].map(([key, label, group, ...faces]) => ({ key, label, group, faces }));

const positive = new Set(["快乐", "活力", "自豪"]);
export const pairs = [
  ["快乐", "活力", "🥳", "兴高采烈"],
  ["快乐", "自豪", "😎", "开心自豪"],
  ["活力", "自豪", "🤩", "意气风发"],
  ["快乐", "悲伤", "🥹", "悲喜交加"],
  ["快乐", "痛苦", "🥲", "苦中带甜"],
  ["快乐", "恐惧", "😅", "开心又紧张"],
  ["快乐", "愤怒", "🙃", "又气又笑"],
  ["活力", "愤怒", "😤", "情绪激昂"],
  ["活力", "恐惧", "😬", "紧张激动"],
  ["活力", "痛苦", "😣", "有活力又难受"],
  ["活力", "悲伤", "🥲", "有活力又难过"],
  ["自豪", "悲伤", "🥺", "自豪又难过"],
  ["自豪", "痛苦", "😥", "自豪又难受"],
  ["自豪", "恐惧", "😅", "自豪又紧张"],
  ["自豪", "愤怒", "😤", "自豪又生气"],
  ["愤怒", "悲伤", "😠", "生气又难过"],
  ["愤怒", "痛苦", "😡", "愤怒难受"],
  ["愤怒", "恐惧", "😨", "又气又怕"],
  ["悲伤", "痛苦", "😭", "非常难过"],
  ["悲伤", "恐惧", "😥", "难过不安"],
  ["恐惧", "痛苦", "😰", "恐惧难受"],
].map(([a, b, emoji, label]) => ({ a, b, emoji, label }));

export const special = {
  quiet: { emoji: "😐", label: "情绪平淡", rule: "十项都不超过 2 分" },
  even: { emoji: "😶", label: "情绪交织", rule: "七类的最高分都为 3 分" },
  positive: { emoji: "🤩", label: "欣喜振奋", rule: "三类达到 4 分，全部为正性" },
  negative: { emoji: "😩", label: "多重负面情绪", rule: "至少三类达到 4 分，全部为负性" },
  mixed: { emoji: "🫠", label: "五味杂陈", rule: "至少三类达到 4 分，正性和负性都有" },
};

export function matchMood(answers) {
  const groups = new Map();
  let balance = 0;
  for (const item of items) {
    const score = answers?.[item.key];
    if (!Number.isInteger(score) || score < 1 || score > 5) {
      return { emoji: "📝", label: "量表明细不完整", details: [] };
    }
    balance += positive.has(item.group) ? score : -score;
    if (score > (groups.get(item.group)?.score ?? 0)) {
      groups.set(item.group, { ...item, score });
    }
  }

  const ranked = [...groups.values()].sort((a, b) =>
    b.score - a.score ||
    Math.sign(balance) * (Number(positive.has(b.group)) - Number(positive.has(a.group)))
  );
  const first = ranked[0];
  if (first.score <= 2) return { ...special.quiet, details: [] };
  if (ranked.every(item => item.score === 3)) return { ...special.even, details: ranked };

  const details = ranked.filter(item => item.score >= 4);
  if (details.length < 2) {
    return { emoji: first.faces[first.score - 3], label: first.label, details: [first] };
  }
  const strong = new Set(details.map(item => item.group));
  if (strong.size === 2) {
    const pair = pairs.find(({ a, b }) => strong.has(a) && strong.has(b));
    return { ...pair, details };
  }
  const count = details.filter(item => positive.has(item.group)).length;
  const kind = count === 0 ? "negative" : count === details.length ? "positive" : "mixed";
  return { ...special[kind], details };
}
