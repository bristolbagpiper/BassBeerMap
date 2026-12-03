import { createHash } from 'node:crypto';

const COMMAND = '/review-trading-notice';
const BOT = 'github-actions[bot]';
const CASE_MARKER = /\n\n<!-- bassbeermap-trading-review:v1:([A-Za-z0-9_-]+) -->$/;
const QUESTION = 'Is the trading notice still accurate, or should it be amended or withdrawn?';
const EVIDENCE_SOURCE = 'Owner-reviewed evidence';

const digest = value => createHash('sha256').update(value).digest('hex');
const canonical = value => JSON.stringify(value, (_, item) => {
  if (item && typeof item === 'object' && !Array.isArray(item)) {
    return Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]]));
  }
  return item;
});
const same = (left, right) => canonical(left) === canonical(right);
const caseKey = notice => digest(canonical(notice)).slice(0, 24);
const bot = user => user?.login === BOT && user.type === 'Bot';
const utcDay = timestamp => new Date(timestamp).toISOString().slice(0, 10);
const validDay = value => /^\d{4}-\d{2}-\d{2}$/.test(value) &&
  Number.isFinite(Date.parse(value)) && utcDay(value) === value;

function syntax(key) {
  const prefix = `${COMMAND} ${key}`;
  return [
    `${prefix} still-accurate YYYY-MM-DD https://evidence-url`,
    `${prefix} amend YYYY-MM-DD https://evidence-url`,
    `${prefix} withdraw https://evidence-url`,
    `${prefix} cannot-verify`,
  ];
}

function discussion(state) {
  const { venue, notice, key } = state;
  return [
    `${venue.pub_name} | ${venue.place_name}`,
    QUESTION,
    `Review by ${notice.review_by} (UTC).`,
    `Notice: ${notice.text}`,
    `Existing evidence: ${notice.source || 'Source'}${notice.source_url ? ` — ${notice.source_url}` : ''}`,
  ].join('\n\n');
}

function instructions(key) {
  return [
    'Post one command below as a new comment from the repository owner account. Replace the date and URL with your values.',
    ...syntax(key).map(command => `\`${command}\``),
    'For still-accurate and amend, give the next review date in UTC. For those choices and withdraw, add a second line `Evidence: <specific current finding>` explaining what the linked source establishes. For amend, add a third line `Notice: <replacement public wording>`. For cannot-verify, use the command on its own.',
    'An accepted change goes into the review queue here for the usual protected release process. Cannot verify leaves the case open for evidence.',
  ].join('\n\n');
}

function render(state) {
  const { decision, delivery, verified, stale } = state;
  const lines = [discussion(state), `### Owner response\n\n${instructions(state.key)}`];
  if (decision) {
    const decisionLabel = decision.action === 'cannot-verify'
      ? 'Awaiting evidence. The owner could not verify the notice.'
      : `Owner decision recorded: ${decision.action}. ${verified ? 'Public release verified.' : 'Awaiting a verified public release.'}`;
    const details = [decisionLabel, `Owner comment: ${decision.commentUrl}`];
    if (decision.evidence) {
      details.push(`Evidence: ${decision.evidence} — ${decision.url}`);
      if (decision.expected) {
        details.push('Apply this exact notice record to `trading-notices.json` through the existing validated release process. See the trading notice instructions in `INGESTION.md`.',
          '```json\n' + JSON.stringify(decision.expected, null, 2) + '\n```');
      } else {
        details.push('Remove the notice record for this venue through the existing validated release process. Retain the venue and pin.');
      }
    }
    if (verified) details.push(`Verified release: ${verified.commit} (${verified.day} UTC).`);
    lines.push(`### Decision and release queue\n\n${details.join('\n\n')}`);
  }
  if (stale && !verified) {
    lines.push('### Notice changed\n\nThis case describes an older notice. New responses for this cycle are rejected. A queued decision stays open until its exact public effect can be verified.');
  }
  const status = {
    new: 'Pending',
    reserved: 'Reserved. Automatic resend is held. Check the original mail outcome before using the workflow’s delivery resolution.',
    uncertain: 'SMTP outcome uncertain. Automatic resend is held. Check the original mail outcome before using the workflow’s delivery resolution.',
    failed_pre_send: 'Could not start sending. The next scan can retry.',
    accepted: 'SMTP accepted the reminder. Inbox delivery is unconfirmed.',
    confirmed: 'Operator confirmed the reminder was sent.',
  }[delivery];
  lines.push(`### Reminder delivery\n\n${status}`);
  const marker = Buffer.from(canonical(state)).toString('base64url');
  lines.push(`<!-- bassbeermap-trading-review:v1:${marker} -->`);
  return lines.join('\n\n');
}

function readCase(issue) {
  if (issue.number === 5 || issue.pull_request || !bot(issue.user)) return undefined;
  const match = CASE_MARKER.exec(issue.body ?? '');
  if (!match) return undefined;
  const state = JSON.parse(Buffer.from(match[1], 'base64url').toString());
  if (!state.notice || state.key !== caseKey(state.notice) || state.venue?.venue_id !== state.notice.venue_id ||
      !['new', 'reserved', 'uncertain', 'failed_pre_send', 'accepted', 'confirmed'].includes(state.delivery)) {
    throw new Error(`Invalid trading review state on issue #${issue.number}.`);
  }
  return state;
}

function emailFor(issue, state) {
  return {
    subject: `BassBeerMap: Trading notice review — ${state.venue.pub_name}`,
    body: [discussion(state), `Review and reply: ${issue.html_url}`,
      'Post the owner command shown on the linked GitHub issue to confirm it is still accurate, request an amendment or withdrawal with evidence, or say you cannot verify it.'].join('\n\n'),
    messageId: `<bassbeermap-notice-${state.key}@bassbeermap.com>`,
  };
}

function evidenceUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
      /[a-z]\.[a-z]/i.test(url.hostname) && !/\.(?:example|invalid|localhost|test|local)$/i.test(url.hostname) &&
      !/^(?:[^.]+\.)*example\.(?:com|net|org)$/i.test(url.hostname) && !/[<>`\s]/.test(value);
  } catch {
    return false;
  }
}

function parseDecision(body, state, today) {
  const lines = body.replace(/\r\n/g, '\n').replace(/\n$/, '').split('\n');
  const [command, key, action, ...args] = lines[0].split(' ');
  if (command !== COMMAND || key !== state.key) throw new Error('Use the full command and case key shown on this issue.');
  if (action === 'cannot-verify' && args.length === 0 && lines.length === 1) return { action };
  const withdrawal = action === 'withdraw';
  const amendment = action === 'amend';
  if ((!withdrawal && !amendment && action !== 'still-accurate') ||
      args.length !== (withdrawal ? 1 : 2) || lines.length !== (amendment ? 3 : 2)) {
    throw new Error('Use one of the exact response formats under Owner response.');
  }
  const url = args.at(-1);
  const evidence = /^Evidence: (\S.{8,798}\S)$/.exec(lines[1])?.[1];
  if (!evidenceUrl(url) || url.length > 1000 || !evidence || !/\p{L}/u.test(evidence)) {
    throw new Error('Give a specific current finding in the Evidence line and a real HTTPS source URL.');
  }
  if (withdrawal) return { action, evidence, url, expected: null };
  const [reviewBy] = args;
  if (!validDay(reviewBy) || reviewBy <= today) throw new Error('The next review date must be later than today (UTC).');
  const expected = { ...state.notice, review_by: reviewBy };
  if (amendment) {
    const text = /^Notice: (\S.{0,1198}\S)$/.exec(lines[2])?.[1];
    if (!text || text === state.notice.text) throw new Error('Give amended public wording on the Notice line.');
    Object.assign(expected, { text, source: EVIDENCE_SOURCE, source_url: url, published_at: today });
  }
  return { action, evidence, url, expected };
}

class ReviewRun {
  constructor({ github, source, bundle, today, commit, send, publicBundleMatches }) {
    if (!validDay(today)) throw new Error('An ISO UTC date is required.');
    if (source.schema_version !== 1 || !Array.isArray(source.notices) || !Array.isArray(source.manual_hides) ||
        bundle.schema_version !== 1 || !Array.isArray(bundle.rows) || !bundle.trading_notices ||
        typeof bundle.trading_notices !== 'object' || Array.isArray(bundle.trading_notices)) {
      throw new Error('A curated notice manifest and its embedded production release are required.');
    }
    Object.assign(this, { github, bundle, today, commit, send, publicBundleMatches });
    this.notices = new Map(source.notices.map(notice => [notice.venue_id, notice]));
    if (this.notices.size !== source.notices.length) throw new Error('Duplicate curated trading notices.');
    this.hidden = new Set(source.manual_hides);
    this.venues = new Map(bundle.rows.map(row => [row.venue_id, row]));
  }

  isCurrent(state) {
    const id = state.notice.venue_id;
    return this.venues.has(id) && !this.hidden.has(id) && same(this.notices.get(id), state.notice) &&
      same(this.bundle.trading_notices?.[id], state.notice);
  }

  async save(issue, state) {
    const body = render(state);
    await this.github.update(issue.number, { body });
    const actual = await this.github.get(issue.number);
    if (actual.body !== body || !same(readCase(actual), state)) throw new Error(`Case #${issue.number} failed state readback.`);
    return actual;
  }

  async hasAcknowledgement(issue, id) {
    const marker = `<!-- bassbeermap-trading-reply:${id} -->`;
    const previous = await this.github.comments(issue.number);
    return previous.some(comment => bot(comment.user) && comment.body.endsWith(`\n${marker}`));
  }

  async acknowledge(issue, id, message) {
    await this.github.comment(issue.number, `${message}\n\n<!-- bassbeermap-trading-reply:${id} -->`);
  }

  async receipt(issue, decision) {
    if (await this.hasAcknowledgement(issue, decision.id)) return;
    const reply = decision.action === 'cannot-verify'
      ? 'Recorded: cannot verify. This case is open while we await evidence. The public notice and venue listing are untouched.'
      : `Recorded: ${decision.action}. The evidence and exact requested notice effect are queued above. This case will close after the public release is verified.`;
    await this.acknowledge(issue, decision.id, reply);
  }

  async reply({ event, owner }) {
    const { issue, comment, sender } = event;
    const author = comment?.user;
    if (event.action !== 'created' || issue?.number === 5 || issue?.pull_request ||
        !Number.isSafeInteger(issue?.number) || !Number.isSafeInteger(comment?.id) ||
        !owner?.id || author?.type !== 'User' || author.id !== owner.id || author.login !== owner.login ||
        sender?.id !== owner.id || sender.login !== owner.login ||
        !/^\/review-trading-notice(?:\s|$)/.test(comment.body ?? '')) return 'ignored';

    let actual = await this.github.get(issue.number);
    const state = readCase(actual);
    if (!state) return 'ignored';
    if (state.decision?.id === comment.id) {
      await this.receipt(actual, state.decision);
      return 'replay';
    }
    if (await this.hasAcknowledgement(actual, comment.id)) return 'replay';
    const reject = message => this.acknowledge(actual, comment.id, message);
    if (state.verified || actual.state !== 'open' || state.stale || !this.isCurrent(state)) {
      await reject('This trading notice case is stale or closed. If the current notice is due for review, use its case. No decision was recorded.');
      return 'stale';
    }
    if (state.decision?.id > comment.id) {
      await reject('A newer owner response is already recorded for this case. No decision was changed.');
      return 'older-response';
    }
    let decision;
    try {
      decision = parseDecision(comment.body, state, this.today);
    } catch (error) {
      await reject(`Response rejected. ${error.message}`);
      return 'invalid';
    }
    // Record the original created event, before attempting a separate acknowledgement.
    await this.github.assertMain(this.commit);
    state.decision = { ...decision, id: comment.id, commentUrl: `${actual.html_url}#issuecomment-${comment.id}` };
    actual = await this.save(actual, state);
    await this.receipt(actual, state.decision);
    return decision.action;
  }

  async reconcile(issue, state) {
    if (state.verified) {
      await this.close(issue);
      return;
    }
    if (state.decision) await this.receipt(issue, state.decision);
    const id = state.notice.venue_id;
    const decision = state.decision;
    const expected = decision?.expected ?? undefined;
    const hasChange = decision && Object.hasOwn(decision, 'expected');
    if (hasChange && this.venues.has(id) && !this.hidden.has(id) &&
        (!expected || (expected.published_at <= this.today && expected.review_by >= this.today)) &&
        same(this.notices.get(id), expected) && same(this.bundle.trading_notices?.[id], expected) &&
        await this.publicBundleMatches()) {
      await this.github.assertMain(this.commit);
      state.verified = { day: this.today, commit: this.commit };
      state.stale = false;
      await this.close(await this.save(issue, state));
      return;
    }
    const stale = !this.isCurrent(state);
    if (Boolean(state.stale) !== stale) {
      state.stale = stale;
      await this.save(issue, state);
    }
  }

  async close(issue) {
    if (issue.state === 'closed' && issue.state_reason === 'completed') return;
    await this.github.update(issue.number, { state: 'closed', state_reason: 'completed' });
    const actual = await this.github.get(issue.number);
    if (actual.state !== 'closed' || actual.state_reason !== 'completed' || !readCase(actual)?.verified) {
      throw new Error(`Case #${issue.number} failed closure readback.`);
    }
  }

  async deliver(issue, state) {
    state.delivery = 'reserved';
    await this.save(issue, state);
    let result;
    try {
      result = await this.send(emailFor(issue, state));
    } catch {
      // A killed process or lost outcome could have occurred after SMTP accepted it.
      result = 'uncertain';
    }
    state.delivery = ['accepted', 'failed_pre_send'].includes(result) ? result : 'uncertain';
    await this.save(issue, state);
    return state.delivery;
  }

  async scan({ resolution } = {}) {
    await this.github.assertMain(this.commit);
    const cases = new Map();
    for (const issue of await this.github.issues()) {
      const state = readCase(issue);
      if (!state) continue;
      if (cases.has(state.key)) throw new Error(`Multiple issues for trading review ${state.key}.`);
      cases.set(state.key, { issue, state });
    }
    if (resolution) {
      const target = [...cases.values()].find(({ issue }) => issue.number === resolution.issue);
      if (!target || !['reserved', 'uncertain'].includes(target.state.delivery) ||
          !['confirm_sent', 'confirm_not_sent'].includes(resolution.action)) {
        throw new Error('Select a trading review case with held delivery and an explicit SMTP resolution.');
      }
      target.state.delivery = resolution.action === 'confirm_sent' ? 'confirmed' : 'failed_pre_send';
      target.issue = await this.save(target.issue, target.state);
    }
    for (const { issue, state } of cases.values()) {
      await this.reconcile(issue, state);
    }
    const results = [];
    const failures = [];
    for (const notice of this.notices.values()) {
      if (!notice.review_by || !validDay(notice.review_by) || notice.review_by > this.today ||
          this.hidden.has(notice.venue_id) || !same(this.bundle.trading_notices?.[notice.venue_id], notice)) continue;
      const row = this.venues.get(notice.venue_id);
      if (!row) continue;
      const key = caseKey(notice);
      let entry = cases.get(key);
      if (!entry) {
        const venue = { venue_id: row.venue_id, pub_name: row.pub_name, place_name: row.place_name };
        const state = { key, venue, notice, delivery: 'new' };
        // Both trigger paths share one serialized workflow. Always discover cases
        // across open and closed issues before creating a case, including after a lost reply.
        await this.github.assertMain(this.commit);
        const title = `Trading notice review: ${venue.pub_name} — ${venue.place_name} (${notice.review_by} UTC)`.slice(0, 240);
        const created = await this.github.create({ title, body: render(state) });
        const issue = await this.github.get(created.number);
        if (!same(readCase(issue), state)) throw new Error(`Case #${issue.number} failed creation readback.`);
        entry = { issue, state };
        cases.set(key, entry);
      }
      const { issue, state } = entry;
      if (issue.state === 'open' && !state.decision && ['new', 'failed_pre_send'].includes(state.delivery)) {
        await this.github.assertMain(this.commit);
        await this.deliver(issue, state);
      }
      results.push({ issue: issue.number, key, delivery: state.delivery });
      if (issue.state === 'open' && !state.decision && ['failed_pre_send', 'uncertain', 'reserved'].includes(state.delivery)) {
        failures.push(issue.number);
      }
    }
    return { cases: results, deliveryFailures: failures };
  }
}

export { ReviewRun, bot, caseKey, readCase, syntax, utcDay };
