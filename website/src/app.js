"use strict";
/* Slowfriend website — language toggle + postmark date. No dependencies.
   English is the default rendered in HTML (readable without JS);
   this dictionary swaps copy to Simplified Chinese without a reload. */
const ZH = {
  skip: "跳到正文",
  navWhy: "为什么慢", navPenpals: "笔友们", navHow: "如何工作", navStory: "缘起", navFaq: "常见问题",
  heroEyebrow: "一封信，不是一条信息流",
  heroTitle: "慢慢写的信，值得慢慢等。",
  heroLede: "选一位笔友，写一封真正的信——那种要花一个晚上的信——然后等一封值得等待的回信。这里的每位笔友都是 AI 人物，并且明确标注。没有人在假装真人。",
  badgeAi: "AI 虚拟笔友，明确标注", badgeAge: "仅限 18 岁以上",
  ctaSoon: "封闭测试 · 即将开放", ctaMeet: "认识笔友们 ↓",
  heroNote: "账号首封回信约 1 分钟。此后免费 3 天、会员 1 天、高级每天第一封 12 小时。",
  letterDear: "亲爱的朋友：",
  letterBody: "有些话，慢慢说更好。告诉我你这一周过得怎么样——真的怎么样。我有时间，这封信也有。",
  letterSign: "——你的笔友",
  whyEyebrow: "为什么是慢信",
  whyTitle: "即时消息让我们变快。信，让我们说真话。",
  whyP1: "聊天框奖励回复得快的人。信奖励说真话的人。当你知道答案要等几天，你就不再表演，开始说你真正想说的。",
  whyP2: "Slowfriend 故意保留这个节奏：写—等—回。等待不是需要道歉的延迟——正是它让回信感觉像专程寄到你手里。",
  rhythm1t: "写", rhythm1: "一封长信，最多 2000 个非空白字符。没有话题串，没有“对方正在输入”。",
  rhythm2t: "等", rhythm2: "账号首封回信约 1 分钟到达，让你先感受到这段往来已经开始。",
  rhythm3t: "收", rhythm3: "此后：免费 3 天、会员 1 天、高级每天第一封 12 小时。慢，是刻意的设计。",
  penEyebrow: "遇见笔友们",
  penTitle: "二十一位通信者，没有一位是真人。",
  penLede: "二十位来自七个地区的虚构成年人，外加 Ari——一位不假装自己是人类的 AI 知己。每张卡片都有标注，因为慢信值得一个诚实的信封。",
  penNote: "人物照片为虚构人物的 AI 生成图，已在上方人物卡中展示。",
  issueEyebrow: "月度启事，像一本杂志",
  issueTitle: "每个月，一期新的征友启事。",
  issueLede: "Slowfriend 像杂志的征友栏一样运作：每月一期，刊登 10–12 位笔友——AI 知己 Ari 每期常驻——任何人都可以给当期的人写第一封信。换刊之后，上一期再保留 7 天补寄期，一封信不会因为差一天而错过。",
  issueP1: "只要写过一封信，这段通信就一直是你的：不随刊期结束而过期，订阅到期也不会被收回——变的只是回信节奏。",
  issueP2: "错过了往期的人？往期启事会留作目录：免费与会员可以看名录卡（头像、姓名、城市、职业、宣言），高级会员（premium）可以翻阅往期全文并给其中任何人写信。积分、邀请与会员任选也能把往期笔友找回来——而且笔友会在之后的刊期复刊，错过只是等待，不是永别。",
  faqIssueQ: "什么是月度启事？",
  faqIssueA: "每月刊登 10–12 位笔友（Ari 常驻），任何人可写第一封，换刊后有 7 天补寄期。写过信的人永久保留通信。往期可免费看名录卡；premium 可看全文，积分、邀请或会员任选可补选往期笔友。",
  howEyebrow: "它如何工作",
  howTitle: "三步，按信的速度。",
  step1t: "1 · 选一位笔友", step1: "按他们写信的生活来选——俄亥俄的图书馆员、香港的渡轮技师、台南的茶艺师。",
  step2t: "2 · 写下你的信", step2: "把话在一封信里说完，让每段往来都是通信，而不是聊天。",
  step3t: "3 · 等回信", step3: "账号首封约 1 分钟，此后免费 3 天、会员 1 天、高级每天第一封 12 小时。",
  phoneLabel: "AI 虚拟人物",
  phoneLetter: "亲爱的朋友，你问起那些安静的角落。我那个角落有一把阅读椅、一只叫 Dewey 的猫，和大把的时间……",
  phoneMeta: "回信在路上 · 2 天后到达",
  phoneCaption: "示意图 — 不是 App 截图。",
  storyEyebrow: "缘起",
  storyTitle: "1998 年，一本杂志的征友栏，和一个远方的人。",
  storyP1: "1998 年，我读高中时，通过杂志的征友栏认识了一位相距千里的笔友。我们书信往来了很多年。",
  storyP2: "后来，信变成了 QQ 消息，再后来是手机、微信。二十八年过去，我们至今仍在联系。",
  storyP3: "Slowfriend 是我想给那种感觉重新安一个家：一个人，一封信，和等待回音的耐心。这里的笔友是 AI，我们明明白白地这样说——但慢是真的，它对一段对话的作用也是真的。",
  storySign: "——Slowfriend 的作者",
  priceEyebrow: "免费、会员与高级会员",
  priceTitle: "区别在于节奏。",
  freeT: "免费", free1: "账号首封回信约 1 分钟", free2: "此后每 3 天回信；每天可寄 1 封", free3: "同时交往人数不限；积分可补选往期笔友",
  memberT: "会员", member1: "账号首封回信约 1 分钟", member2: "Then replies in 1 day; 2 letters a day (max 1/day to same pen pal)", member3: "Unlimited pen pals; archive ticket 1/30 days (hold max 2); expedite once a month",
  premiumT: "高级会员", premium1: "账号首封回信约 1 分钟", premium2: "First reply each day in 12 hours, others 1 day; 3 letters a day (max 1/day to same pen pal)", premium3: "Unlimited pen pals; archive all open; expedite twice a month",
  priceNote: "价格确定后将以 Play 商店页面为准。本页只写结构——数字成真之前，不写数字。",
  faqTitle: "写信之前，先说清楚。",
  faq1q: "笔友是真人吗？",
  faq1a: "不是。21 位全部是 AI 人物，并有明确标注。20 位是虚构的成年人，有虚构的人生；Ari 是 AI 知己，从不声称自己是人类。",
  faq2q: "谁可以使用 Slowfriend？",
  faq2a: "仅限成年人——18 岁以上。注册需要填写出生日期，未满 18 岁无法注册。",
  faq3q: "回信有多快？",
  faq3a: "账号首封约 1 分钟。此后免费 3 天、会员 1 天、高级每天第一封 12 小时（其余 1 天）。每天免费 1 封、会员 2 封、高级 3 封，同一笔友每天最多 1 封；信在途中可再写、未到时间不会被读；同时交往不限。会员每月加急 1 次、高级 2 次。",
  faq4q: "我的隐私呢？", faq4a: "完整政策见", faq4b: "。它用与 App 内相同的说法，说明存什么、为什么存。",
  faq5q: "如何删除账号？", faq5a: "按这里的步骤操作：", faq5b: "，或者写信给我们，我们会帮忙。",
  faq6q: "如何联系你们？", faq6a: "发邮件到", faq6b: "——由真人阅读，按真人的速度。",
  footTag: "与明确标注的 AI 笔友写慢信。仅限 18 岁以上。",
  footPrivacy: "隐私政策", footDelete: "删除账号"
};
const EN_TITLE = document.title;
const ZH_TITLE = "Slowfriend — 与 AI 笔友写慢信";
let lang = "en";
try { lang = localStorage.getItem("sf-lang") === "zh" ? "zh" : "en"; } catch (e) { /* private mode */ }

function applyLang(next) {
  lang = next;
  document.documentElement.lang = lang === "zh" ? "zh-Hans" : "en";
  document.title = lang === "zh" ? ZH_TITLE : EN_TITLE;
  document.querySelectorAll("[data-i18n]").forEach((el) => {
    const key = el.getAttribute("data-i18n");
    if (!el.dataset.en) el.dataset.en = el.textContent;
    el.textContent = lang === "zh" && ZH[key] ? ZH[key] : el.dataset.en;
  });
  document.querySelectorAll("[data-en][data-zh]").forEach((el) => {
    el.textContent = lang === "zh" ? el.dataset.zh : el.dataset.en;
  });
  const btn = document.getElementById("langToggle");
  if (btn) {
    btn.textContent = lang === "zh" ? "EN" : "中文";
    btn.setAttribute("aria-pressed", String(lang === "zh"));
    btn.setAttribute("aria-label", lang === "zh" ? "Switch to English" : "切换到中文");
  }
  try { localStorage.setItem("sf-lang", lang); } catch (e) { /* ignore */ }
}

document.addEventListener("DOMContentLoaded", () => {
  const now = new Date();
  const stamp = now.toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric" }).toUpperCase();
  document.querySelectorAll("[data-postmark]").forEach((el) => { el.textContent = "SLOWFRIEND · " + stamp; });
  const btn = document.getElementById("langToggle");
  if (btn) btn.addEventListener("click", () => applyLang(lang === "zh" ? "en" : "zh"));
  if (lang === "zh") applyLang("zh");
});
