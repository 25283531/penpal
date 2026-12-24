"""Public web pages for Play compliance (batch B): /privacy and
/delete-account.

Served by the backend itself, so they are reachable today at
https://api.slowfriend.app/privacy and
https://api.slowfriend.app/delete-account through the existing
Cloudflare Tunnel — no DNS change and no separate static hosting.
After the slowfriend.app domain transfer (possible from 2026-12-30)
the apex can redirect /privacy and /delete-account to these paths,
or proxy them, and the Play Console URLs can be updated then; the
paths themselves stay the same. See docs/play-privacy-delete.md.

The privacy text here is the full public policy (English primary,
Chinese summary). The short in-app text (email_auth.PRIVACY_TEXT /
res/raw/privacy_policy.txt) is a summary of this page and must not
contradict it — in particular, account deletion really deletes
(app/account_deletion.py); the old "retained encrypted after
cancellation" wording is gone.
"""
import html

DEVELOPER = "Slowfriend"
CONTACT_EMAIL = "support@slowfriend.app"
POLICY_UPDATED_AT = "2026-12-24"

_CSS = (
    "body{font-family:-apple-system,'Segoe UI','PingFang SC',"
    "'Microsoft YaHei',sans-serif;max-width:760px;margin:40px auto;"
    "padding:0 20px 60px;line-height:1.75;color:#26332e;background:#f7f4ec}"
    "h1{font-size:26px;color:#2f5d50}h2{font-size:19px;color:#2f5d50;"
    "margin-top:32px}h3{font-size:16px;color:#2f5d50}"
    "a{color:#2f5d50}.meta{color:#7a857f;font-size:14px}"
    ".card{background:#fffdf7;border:1px solid #e2dccb;border-radius:12px;"
    "padding:20px 22px;margin:20px 0}"
    "label{display:block;margin:14px 0 4px;font-weight:600}"
    "input{width:100%;box-sizing:border-box;padding:10px 12px;"
    "border:1px solid #c9c2ab;border-radius:8px;font-size:16px;"
    "background:#fff}"
    "button{margin-top:18px;padding:12px 22px;border:0;border-radius:8px;"
    "background:#2f5d50;color:#fff;font-size:16px;cursor:pointer}"
    "button.danger{background:#9c3324}button:disabled{opacity:.55}"
    ".msg{margin-top:16px;padding:12px 14px;border-radius:8px;display:none}"
    ".msg.ok{display:block;background:#e3efe6}"
    ".msg.err{display:block;background:#f7e3de}"
    ".warn{background:#fbf0e8;border:1px solid #e8cdb4;border-radius:12px;"
    "padding:14px 18px}"
)


def _page(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(title)}</title><style>{_CSS}</style></head>"
        f"<body>{body}</body></html>"
    )


def privacy_page_html() -> str:
    body = f"""
<h1>Slowfriend Privacy Policy</h1>
<p class="meta">App: Slowfriend (笔友) &middot; Developer: {DEVELOPER}
&middot; Contact: <a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a>
&middot; Last updated: {POLICY_UPDATED_AT}</p>

<p>Slowfriend is a slow-letter app. The pen pals in the app are
AI-generated virtual characters, not real people; the relationship
is that of a confidant, not a lover or partner. Slowfriend is for
adults aged 18 and over only.</p>

<h2>Data we collect</h2>
<ul>
<li><strong>Email address</strong> — to create and secure your
account, send verification codes, and let you recover your
password.</li>
<li><strong>Password</strong> — stored only as a salted scrypt hash,
never in plain text.</li>
<li><strong>Date of birth</strong> — collected only to check that
you are 18 or older. It is encrypted at rest and is never shown
back in the app or returned by our API. We cannot verify identity
or age against official documents; please enter your true date of
birth.</li>
<li><strong>Virtual-world display name</strong> and, if you set it,
<strong>country / province or state</strong> (used for letter
postmarks; never a precise city or location).</li>
<li><strong>Letters you write and the AI replies</strong> (text
only, up to 2,000 non-space characters in Chinese or 6,000
in English — about 1,200 words — per letter), plus
<strong>memories and persona summaries</strong> distilled from your
letters so a pen pal can remember your correspondence.</li>
<li><strong>Device identifier</strong> — an app-generated ID that
binds your account and data together; also relationship, points
and unlock records.</li>
<li><strong>Subscription records</strong> if you subscribe: product,
status and expiry from Google Play / the App Store, with the
purchase token stored only as a SHA-256 hash. Payment itself is
handled by the store; we never see your card details.</li>
<li><strong>Security logs</strong>: IP address and timestamps for
login attempts and verification-code sends (rate limiting and
abuse prevention), and hashes of verification codes and captchas.</li>
<li><strong>Model usage records</strong>: for each model call
we record the provider and model identifiers and the input /
output token counts (estimated for some requests),
linked to your device/account identifier for quota control.
Detailed records are kept for 90 days; deleting your account
removes the linked details and account-level aggregates, and
only site-wide totals with no personal identifier are kept.</li>
<li><strong>Crisis safety counter</strong>: if a letter contains an
explicit self-harm expression we expedite a fixed template reply
with helpline resources and record only an aggregate count — no
extra content is stored for this.</li>
</ul>
<p>We do not collect precise location, contacts, photos from your
device, advertising IDs, or analytics. The app contains no ads and
no third-party tracking SDKs. We do not sell personal data.</p>

<h2>How we use data</h2>
<ul>
<li>To provide the service: store and deliver letters, generate
replies, remember correspondence, manage points/unlocks and
subscriptions.</li>
<li>To secure accounts: verification, password recovery, rate
limiting and lockout.</li>
<li>For safety: crisis-template replies and helpline resources.</li>
<li>To comply with law: if a competent authority lawfully requires
records, we provide what the law requires.</li>
</ul>

<h2>Sharing with third parties</h2>
<ul>
<li><strong>Large-language-model (LLM) providers.</strong> To
generate a reply, your letter, relevant excerpts of earlier
letters, distilled memories/persona summary, the character setting
and your virtual-world display name are sent to the LLM provider
configured on our server. The providers our server can use are
SiliconFlow (硅基流动), Alibaba Cloud Qwen / DashScope (阿里云千问),
Tencent Hunyuan (腾讯混元), Zhipu GLM (智谱) and DeepInfra. Your email address,
password and date of birth are not sent to the LLM provider.</li>
<li><strong>Crisis-intent check.</strong> Explicit self-harm
expression receives the fixed crisis template directly and is not
sent to any model. Only for an ambiguous sensitive word is a minimal
de-identified snippet (the matching sentence and neighbours) sent in
parallel to two LLM providers (different providers and models) to
judge intent; both must judge it harmless, otherwise — including any
disagreement or failure — you receive the crisis template. Only the
verdict, judge names and aggregate counters are kept; no email or
date of birth is sent.</li>
<li><strong>Safety review of AI replies.</strong> Before an AI reply
is delivered, the reply draft and a summary of the character's
fixed setting are sent to an LLM provider — one of the same
providers listed above, which may be a different provider or model
than the one that generated the reply — for an automated safety
review (identity/relationship boundaries, fabricated biography,
professional-advice boundaries). Your letter, memories, email
address and date of birth are not sent to the reviewing provider.
Review results are kept only as aggregate counters; the draft and
the review reasons are not stored for this purpose. If the review
cannot be completed, the reply is paused and retried rather than
sent unreviewed. Each provider processes this data under its own
terms and retention policy.</li>
<li><strong>Memory embeddings (semantic recall).</strong> To
recall the right memories, the short text of a distilled memory
and the text of your incoming letter may be sent — without your
email, device id, or character identifiers — to an embedding
provider (SiliconFlow or DeepInfra BAAI/bge-m3, or Alibaba Cloud
Qwen text-embedding-v4) which returns a numeric vector. The vector is
stored encrypted on our server and used only to rank your own
memories for that character. Highly sensitive memories and
incoming letters (health, emotion, family-conflict or
crisis-related content) are never sent for embedding; recall
for such a letter falls back to keyword matching. You can turn cloud embedding off per character in the
app; turning it off stops new requests, recall falls back to
keyword matching, and stored vectors are deleted unless you
explicitly choose to keep them. Each provider processes this data
under its own terms and retention policy; deleting a memory or
your account deletes our stored vectors, but cannot recall data
already processed by the provider.</li>
<li><strong>Email delivery.</strong> Verification and account
emails are sent through our SMTP email provider (currently
Resend), which processes your email address and the message
content.</li>
<li><strong>App stores.</strong> Google Play / the App Store
process subscriptions and payments under their own policies.</li>
<li><strong>Hosting and network providers</strong> that run our
server and tunnel traffic to it process data only to provide that
infrastructure.</li>
<li><strong>Legal requirements</strong>, as described above.</li>
</ul>
<p>We do not share personal data with advertisers or data brokers.</p>

<h2>Security</h2>
<ul>
<li>Traffic between the app / your browser and our server is
encrypted in transit (HTTPS/TLS).</li>
<li>Letters, memories, persona summaries, date of birth and
emergency contact are encrypted at rest on the server.</li>
<li>Passwords are scrypt-hashed; verification codes, captchas and
purchase tokens are stored only as hashes.</li>
<li>Administrators see aggregate numbers only in day-to-day
operation, never letter content. Viewing a letter's content
requires a separate decryption key file and is forcibly recorded
in an append-only audit log (time, operator, letter id, reason —
never the content itself).</li>
</ul>

<h2>Retention</h2>
<ul>
<li>Account data is kept while your account exists.</li>
<li>If you end a relationship with a pen pal, you can reconnect
within 30 days; after that it is no longer shown in the app, but
the letters and memories remain encrypted on the server until you
delete your account or we are required by law to handle them
otherwise.</li>
<li>Security logs (login/send attempts) are kept for abuse
prevention and removed when the account is deleted.</li>
</ul>

<h2>Deleting your account and data</h2>
<p>You can delete your account at any time, in the app
(<em>Me &rarr; Delete account</em>) or on the web at
<a href="/delete-account">/delete-account</a>, without reinstalling
the app. Deletion is permanent and cannot be undone. When you
delete:</p>
<ul>
<li>your account, email address, date of birth, display name,
device record, letters, AI replies, memories, persona summaries,
relationships, points, unlocks, subscription records on our
server, verification codes and security logs are deleted from our
active systems immediately;</li>
<li>copies in routine backups are overwritten within 30 days;</li>
<li>only non-content records remain: the append-only admin audit
log (letter ids and reasons, no content, no email), aggregate
counters that contain no personal data, and a minimal deletion
marker (an opaque device identifier and the deletion time, no
email and no content) kept in a separate deletion ledger so that
restoring an old backup cannot bring the deleted account back —
the marker is replayed at startup to re-erase any restored copy
before the service serves requests;</li>
<li>deleting your Slowfriend account does <strong>not</strong>
cancel a Google Play / App Store subscription or refund it —
cancel the subscription in the store first if you have one.</li>
</ul>
<p>For any other data request, contact
<a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a>.</p>

<h2>Children</h2>
<p>Slowfriend is not for anyone under 18. Registration requires a
date of birth showing the user is 18 or older. If you believe a
minor has created an account, contact us and we will delete it.</p>

<h2>Changes</h2>
<p>If this policy changes, we will update this page and the date
above. Material changes to what we collect or share will also be
reflected in the app's privacy summary.</p>

<h2>中文摘要</h2>
<p>Slowfriend（笔友）开发者为 {DEVELOPER}，联系邮箱
<a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a>。人物均为 AI
生成的虚拟人物，是知己不是恋人；仅限年满 18 周岁用户。我们收集
邮箱、出生日期（仅核对年龄、加密保存、不原样展示）、虚拟世界
昵称、国家/省份、信件（中文 2000 / 英文 6000 非空白字符）与 AI 回信、由信件提炼的记忆、设备编号、模型用量记录（服务商/模型与 token 数，部分估算，关联账号控额度，明细保留 90 天，删号清关联明细与聚合、仅留无标识总量）、
订阅状态及安全日志（IP 与时间）。生成回信时，信件、相关记忆与
昵称会发送给服务器配置的大模型服务商（硅基流动、阿里云千问、
腾讯混元、智谱、DeepInfra 之一）；邮箱、密码、出生日期不会发给大模型服务商。
明确自伤表达直接回固定危机模板、不发送给任何模型；仅歧义敏感词时，命中句及邻句的最小去标识片段会并行发送给上述服务商中的两家（不同供应商、不同模型）判断意图，两家都判无害才正常往来，任一判危机、不一致或判断无法完成则回危机模板与热线。只留判定结果、判断模型名与聚合计数，邮箱与出生日期不发送。回信交付前，回信草稿与人物定稿摘要会发送给上述大模型服务商之一（可能与生成回信的服务商或模型不同）做自动安全审核（身份/关系边界、编造经历、专业建议边界）；你的来信、记忆、邮箱与出生日期不会发给审核服务商，审核结果只保留聚合计数、不存草稿与审核理由，审核无法完成时回信暂停重试、绝不未经审核发送。为召回相关记忆，记忆短文本与来信文本可能不带邮箱、设备编号与人物标识，发送给向量服务商（硅基流动 / DeepInfra BAAI/bge-m3 或阿里云千问 text-embedding-v4）生成数字向量；向量加密存于本服务器、仅用于为该人物排序你的记忆。高敏感记忆与来信（健康、情绪、家庭矛盾、危机相关）不发送向量化，该次召回走关键词匹配。你可在 App 内按人物关闭云端向量：关闭后停止新请求、回退关键词召回，已存向量默认删除（你明确选择保留除外）。删除记忆或注销账号会删除本服务器的向量，但无法撤回服务商已处理的数据，其保留按服务商条款。
验证码邮件经邮件服务商（目前为 Resend）发送。传输加密，信件与
记忆在服务端加密保存，管理员日常只能看汇总数字，解密查看须用
密钥文件并强制记审计日志。我们不出售数据、不投放广告。结束关系
30 天后 App 不再显示，数据加密留存至注销。注销可在 App 内
「我的 → 删除账号」操作，或访问
<a href="/delete-account">/delete-account</a> 网页删除；删除后账号、
信件与记忆从现行系统立即删除、不可恢复，备份副本 30 天内覆盖，
另保留不含邮箱与内容的最小删除标记（不透明设备编号及删除时间），用于防止恢复旧备份后账号数据复活；其余仅保留不含内容与邮箱的审计日志和汇总计数；订阅须另行在
Google Play / App Store 取消，删号不会自动取消或退款。</p>
"""
    return _page("Slowfriend Privacy Policy", body)


_DELETE_JS = """
<script>
async function postJson(url, data) {
  const r = await fetch(url, {method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(data)});
  let body = {};
  try { body = await r.json(); } catch (e) {}
  return {status: r.status, body: body};
}
function show(id, ok, text) {
  const el = document.getElementById(id);
  el.className = 'msg ' + (ok ? 'ok' : 'err');
  el.textContent = text;
}
document.getElementById('code-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const email = document.getElementById('code-email').value.trim();
  const btn = e.target.querySelector('button');
  btn.disabled = true;
  const r = await postJson('/api/v1/account-deletion/request-code', {email});
  btn.disabled = false;
  if (r.status === 200) {
    show('code-msg', true,
      'If that email has a Slowfriend account, a 6-digit code is on its way. ' +
      'Enter it below within 15 minutes. / 若该邮箱有账号，验证码已发送，15 分钟内在下方填写。');
    document.getElementById('del-email').value = email;
  } else {
    show('code-msg', false,
      'Could not send a code right now. Please wait a minute and try again, ' +
      'or email support@slowfriend.app. / 暂时无法发送，请稍后再试或邮件联系我们。');
  }
});
document.getElementById('delete-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const email = document.getElementById('del-email').value.trim();
  const password = document.getElementById('del-password').value;
  const code = document.getElementById('del-code').value.trim();
  const confirm = document.getElementById('del-confirm').value.trim();
  if (confirm !== 'DELETE') {
    show('del-msg', false, 'Please type DELETE to confirm. / 请在确认框输入 DELETE。');
    return;
  }
  if (!password && !code) {
    show('del-msg', false,
      'Enter your password, or request an email code above. / 请输入密码，或先在上方获取邮箱验证码。');
    return;
  }
  const btn = e.target.querySelector('button');
  btn.disabled = true;
  const r = await postJson('/api/v1/account-deletion',
    {email, password: password || null, code: code || null, confirm});
  btn.disabled = false;
  if (r.status === 200) {
    document.getElementById('delete-form').reset();
    show('del-msg', true,
      'Your Slowfriend account and its data have been deleted. ' +
      'This cannot be undone. / 你的 Slowfriend 账号及数据已删除，不可恢复。');
  } else if (r.status === 429) {
    show('del-msg', false,
      'Too many attempts. Please wait and try again later. / 尝试次数过多，请稍后再试。');
  } else {
    show('del-msg', false,
      'Deletion failed: check the email, password or code and try again. ' +
      'Nothing was deleted. / 删除失败：请核对邮箱、密码或验证码后重试，数据未被删除。');
  }
});
</script>
"""


def delete_account_page_html() -> str:
    body = f"""
<h1>Delete your Slowfriend account</h1>
<p class="meta">App: Slowfriend (笔友) &middot; Developer: {DEVELOPER}
&middot; Contact: <a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a></p>

<p>You can delete your Slowfriend account and its data here,
without reinstalling the app. You can also delete in the app:
<em>Me &rarr; Delete account</em>.</p>

<div class="warn">
<p><strong>Deletion is permanent and cannot be undone.</strong>
Your account, email address, date of birth, letters, AI replies,
memories and persona summaries are deleted from our active systems
immediately; backup copies are overwritten within 30 days, and a
minimal deletion marker (opaque device id + deletion time, no
email/content) is kept so a backup restore cannot resurrect the
account. Only non-content audit/aggregate records otherwise
remain (see the
<a href="/privacy">privacy policy</a>).</p>
<p>Deleting your account does <strong>not</strong> cancel a Google
Play / App Store subscription — cancel it in the store first.</p>
<p><strong>删除不可恢复。</strong>账号、邮箱、出生日期、信件、
AI 回信、记忆将从现行系统立即删除，备份副本 30 天内覆盖；
另保留不含邮箱与内容的最小删除标记（不透明设备编号及删除
时间），用于防止恢复旧备份后账号数据复活；订阅须另行在
应用商店取消。</p>
</div>

<div class="card">
<h2>Option 1: email code / 邮箱验证码</h2>
<p>Forgot your password, or no longer use the app? We email a
6-digit code to the account address to verify it is you.</p>
<form id="code-form">
<label for="code-email">Account email / 账号邮箱</label>
<input id="code-email" type="email" autocomplete="email" required>
<button type="submit">Send code / 发送验证码</button>
<div id="code-msg" class="msg" role="status"></div>
</form>
</div>

<div class="card">
<h2>Delete account / 删除账号</h2>
<form id="delete-form">
<label for="del-email">Account email / 账号邮箱</label>
<input id="del-email" type="email" autocomplete="email" required>
<label for="del-password">Password (or use a code below) / 密码（或用下方验证码）</label>
<input id="del-password" type="password" autocomplete="current-password">
<label for="del-code">Email code / 邮箱验证码</label>
<input id="del-code" type="text" inputmode="numeric" autocomplete="one-time-code">
<label for="del-confirm">Type DELETE to confirm / 输入 DELETE 确认</label>
<input id="del-confirm" type="text" autocomplete="off" required>
<button type="submit" class="danger">Permanently delete my account / 永久删除账号</button>
<div id="del-msg" class="msg" role="status"></div>
</form>
</div>

<p>Cannot access the account email either? Write to
<a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a> from any
address you can use and we will help verify ownership.</p>
{_DELETE_JS}
"""
    return _page("Delete your Slowfriend account", body)
