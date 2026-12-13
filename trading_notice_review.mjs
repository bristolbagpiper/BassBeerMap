import { createHash } from 'node:crypto';
import { dueDay, ownerComments, ownerUser, utcDay, venueMarker, venueReplies } from './venue_reply_follow_up.mjs';

const COMMAND = '/review-trading-notice';
const BOT = 'github-actions[bot]';
const CASE_MARKER = /\n\n<!-- bassbeermap-trading-review:v1:([A-Za-z0-9_-]+) -->$/;
const QUESTION = 'Is the trading notice still accurate, or should it be amended or withdrawn?';
const EVIDENCE_SOURCE = 'Owner-reviewed evidence';
const EDITORIAL = 'owner-editorial';
const EDITORIAL_INSTRUCTIONS = 'Reply with exactly `keep` to keep the existing notice and set its next review 14 days after your reply (UTC), or exactly `withdraw` to remove only the notice. These editorial replies leave the venue and pin in place.';
// Match the Python NOTICE_CLOSURE fullmatch used by the evidence checker.
const NOTICE_CLOSURE = /^(?:The (?:pub|venue) is|(?:Google Maps|CAMRA) (?:lists|reports) the premises as) (?:temporarily closed|permanently closed)(?: \(since \p{Nd}{4}-\p{Nd}{2}-\p{Nd}{2}\))?\. Check before travelling\.$/iu;

const digest = value => createHash('sha256').update(value).digest('hex');
const canonical = value => JSON.stringify(value, (_, item) => {
  if (item && typeof item === 'object' && !Array.isArray(item)) {
    return Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]]));
  }
  return item;
});
const same = (left, right) => canonical(left) === canonical(right);
const caseKey = notice => digest(canonical(notice)).slice(0, 24);
const bot = user => user?.login === BOT && user.type === 'Bot' && user.id === 41898282;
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

function editorialNotice(notice) {
  // Python's re.I also folds dotted and dotless I.
  return typeof notice.text === 'string' && !NOTICE_CLOSURE.test(notice.text.replace(/[İı]/gu, 'i'));
}

function instructions(state) {
  return [
    ...(editorialNotice(state.notice) ? [EDITORIAL_INSTRUCTIONS] : []),
    'Post one command below as a new comment from the repository owner account. Replace the date and URL with your values.',
    ...syntax(state.key).map(command => `\`${command}\``),
    'For still-accurate and amend, give the next review date in UTC. For those choices and withdraw, add a second line `Evidence: <specific current finding>` explaining what the linked source establishes. For amend, add a third line `Notice: <replacement public wording>`. For cannot-verify, use the command on its own.',
    'An accepted change goes through the protected release process. Other plain-English replies and cannot-verify leave the case open for manual evidence and follow-up.',
  ].join('\n\n');
}

function render(state) {
  const { decision, delivery, verified, stale } = state;
  const lines = [discussion(state), `### Owner response\n\n${instructions(state)}`];
  if (decision) {
    let decisionLabel;
    if (decision.kind === EDITORIAL) {
      decisionLabel = !editorialNotice(state.notice) ? 'Editorial reply held. A simple closure notice requires current evidence.'
        : decision.expected
        ? `Owner editorial decision: keep the existing notice. Its wording, attribution and source dates are retained. Next review ${decision.expected.review_by} UTC.`
        : 'Owner editorial decision: withdraw the notice. Retain the venue and pin.';
    } else {
      decisionLabel = decision.action === 'cannot-verify' ? 'Awaiting evidence. The owner could not verify the notice.'
        : `Owner decision recorded: ${decision.action}.`;
    }
    const details = [decisionLabel, `Owner comment: ${decision.commentUrl}`];
    if (decision.evidence) {
      details.push(`Evidence: ${decision.evidence} — ${decision.url}`);
      if (decision.expected) {
        details.push('Exact notice record for the protected release:',
          '```json\n' + JSON.stringify(decision.expected, null, 2) + '\n```');
      } else {
        details.push('Remove the notice record for this venue. Retain the venue and pin.');
      }
    }
    if (verified) details.push(`Verified release: ${verified.commit} (${verified.day} UTC).`);
    lines.push(`### Decision and release queue\n\n${details.join('\n\n')}`);
  }
  if (state.progress && !verified) {
    const { label, deadline, candidate, run } = state.progress;
    lines.push(`### Production follow-through\n\n${label}` +
      (deadline ? `\n\nFollow-up due ${deadline} UTC.` : '') +
      (candidate ? `\n\nCandidate \`${candidate}\`.` : '') + (run ? `\n\n[Actions run](${run}).` : ''));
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
  if (issue.pull_request || !bot(issue.user)) return undefined;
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
      'See the reply options on the linked GitHub issue. Use a structured response with evidence for trading findings and amendments.'].join('\n\n'),
    messageId: `<bassbeermap-notice-${state.key}@bassbeermap.com>`,
  };
}

function editorialWord(body) {
  if (typeof body !== 'string') return;
  return /^[ \t\n\r\v\f]*(keep|withdraw)[ \t\n\r\v\f]*$/i.exec(body)?.[1].toLowerCase();
}

function editorialDecision(state, comment, issue) {
  const word = editorialWord(comment.body);
  if (!word || !editorialNotice(state.notice) || comment.body.length > 2000 ||
      !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(comment.created_at) ||
      !Number.isFinite(Date.parse(comment.created_at)) || !Number.isFinite(Date.parse(issue.created_at)) ||
      Date.parse(comment.created_at) < Date.parse(issue.created_at) ||
      issue.body.split('<!-- bassbeermap-trading-review:').length !== 2 ||
      /<!-- (?:bass-venue-review:|bass-maps-audit-case:|bassbeermap-notification-state:)/.test(issue.body)) return;
  const day = utcDay(comment.created_at);
  if (!validDay(comment.created_at.slice(0, 10)) ||
      !validDay(state.notice.published_at) || !validDay(state.notice.review_by) ||
      state.notice.published_at > state.notice.review_by || state.notice.review_by > day) return;
  return word === 'keep'
    ? { kind: EDITORIAL, action: 'still-accurate',
      expected: { ...state.notice, review_by: utcDay(Date.parse(day) + 14 * 86400000) } }
    : { kind: EDITORIAL, action: 'withdraw', expected: null };
}

function sameComment(left, right) {
  return ['id', 'body', 'created_at', 'updated_at', 'html_url', 'node_id'].every(field => left[field] === right[field]);
}

function humanReplies(issue, comments, owner) {
  return ownerComments(issue, comments, owner).filter(comment => !comment.performed_via_github_app);
}

function editorialBinding(issue, state, comment, comments) {
  const key = digest(canonical([issue.number, comment.id, digest(comment.body)]));
  const marker = new RegExp(`^<!-- bass-owner-decision:v1:ack:${key}(?::([a-f0-9]{40,64}|accepted|failed_pre_send|uncertain))? -->$`, 'gm');
  const bindings = comments.filter(item => bot(item.user))
    .flatMap(item => [...(item.body ?? '').matchAll(marker)].map(match => match[1]));
  // Python's existing receipt hashes the notice using JSON with ASCII escapes.
  const notice = canonical(state.notice).replace(/[\u007f-\uffff]/g,
    char => '\\u' + char.charCodeAt(0).toString(16).padStart(4, '0'));
  return bindings.length === 0 || (bindings.length === 1 && bindings[0] === digest(notice));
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
  constructor({ github, source, bundle, today, commit, send, publicBundleMatches, ownerDecisionWorker = false }) {
    if (!validDay(today)) throw new Error('An ISO UTC date is required.');
    if (source.schema_version !== 1 || !Array.isArray(source.notices) || !Array.isArray(source.manual_hides) ||
        bundle.schema_version !== 1 || !Array.isArray(bundle.rows) || !bundle.trading_notices ||
        typeof bundle.trading_notices !== 'object' || Array.isArray(bundle.trading_notices)) {
      throw new Error('A curated notice manifest and its embedded production release are required.');
    }
    Object.assign(this, { github, bundle, today, commit, send, publicBundleMatches, ownerDecisionWorker });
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

  hasAcknowledgement(comments, id) {
    const marker = `<!-- bassbeermap-trading-reply:${id} -->`;
    return comments.some(comment => bot(comment.user) && comment.body?.endsWith(`\n${marker}`));
  }

  async acknowledge(issue, id, message) {
    await this.github.comment(issue.number, `${message}\n\n<!-- bassbeermap-trading-reply:${id} -->`);
  }

  async reply({ event, owner, publisher }) {
    const { issue, comment, sender } = event;
    if (event.action !== 'created' || issue?.pull_request || !Number.isSafeInteger(issue?.number) || issue.number < 1 ||
        !ownerUser(comment?.user, owner) || !ownerUser(sender, owner)) return 'ignored';
    const actual = await this.github.get(issue.number);
    const state = readCase(actual);
    if (this.ownerDecisionWorker &&
        (!state || (!(editorialNotice(state.notice) && editorialWord(comment.body)) &&
          !comment.body?.startsWith(`${COMMAND} `)))) return 'ignored';
    if (!state) return await venueReplies({ github: this.github, issue: actual, owner, today: this.today,
      bot, eventComment: comment }) ?? 'ignored';
    const issues = await this.github.issues();
    if (issues.filter(other => readCase(other)?.key === state.key).length !== 1) {
      throw new Error(`Trading review ${state.key} must have exactly one case.`);
    }
    const entry = { issue: actual, state };
    const reply = await this.recoverReplies(entry, owner, comment);
    if (reply !== 'ignored') await this.followThrough([entry], publisher, owner);
    return reply;
  }

  async originalEditorial({ issue, state, owner, comments }, comment, fetched) {
    if (!comment || comment.created_at !== comment.updated_at || comment.performed_via_github_app ||
        comments.filter(item => item.id === comment.id).length !== 1 ||
        !editorialBinding(issue, state, comment, comments)) return;
    const decision = editorialDecision(state, comment, issue);
    if (!decision) return;
    const direct = fetched === undefined ? await this.github.getComment(comment.id) : fetched;
    if (!direct || direct.performed_via_github_app || !ownerUser(direct.user, owner) || !sameComment(direct, comment) ||
        !await this.github.unedited(direct)) return;
    return { ...decision, id: comment.id, commentUrl: comment.html_url, submittedDay: utcDay(comment.created_at) };
  }

  canRecordEditorial(entry, decision) {
    const { issue, state } = entry;
    return issue.state === 'open' && !state.verified && this.isCurrent(state) &&
      decision.submittedDay <= this.today && this.today < dueDay(decision.submittedDay) &&
      decision.id > Math.max(state.decision?.id ?? 0, state.manual?.id ?? 0);
  }

  async recordEditorial(entry, decision) {
    await this.github.assertMain(this.commit);
    const { state } = entry;
    state.decision = decision;
    delete state.manual;
    delete state.attempt;
    delete state.progress;
    entry.issue = await this.save(entry.issue, state);
  }

  async replayReplies({ targets, owner, publisher }) {
    if (!publisher) throw new Error('Targeted trading replies require the protected publisher.');
    await this.github.assertMain(this.commit);
    const issues = await this.github.issues();
    const entries = [];
    for (const [number, id] of targets) {
      const issue = await this.github.get(number);
      const state = readCase(issue);
      const matching = state && issues.filter(other => readCase(other)?.key === state.key);
      if (!matching || matching.length !== 1 || matching[0].number !== number || issue.number !== number ||
          entries.some(entry => entry.state.notice.venue_id === state.notice.venue_id)) {
        throw new Error(`Trading case #${number} is missing or ambiguous.`);
      }
      const comments = await this.github.comments(number);
      const replies = humanReplies(issue, comments, owner);
      const latest = replies.at(-1);
      const fetched = await this.github.getComment(id);
      const entry = { issue, state, comments, replies, owner };
      const decision = latest?.id === id && await this.originalEditorial(entry, latest, fetched);
      const completed = issue.state === 'closed' && state.verified && issue.state_reason === 'completed';
      const recorded = decision && same(state.decision, decision) && (issue.state === 'open' || completed);
      if (!decision || (!recorded && !this.canRecordEditorial(entry, decision))) {
        throw new Error(`Trading case #${number} has no eligible original editorial reply for that comment ID.`);
      }
      entries.push({ ...entry, decision });
    }
    for (const entry of entries) {
      if (!same(entry.state.decision, entry.decision)) await this.recordEditorial(entry, entry.decision);
    }
    await this.followThrough(entries, publisher, owner);
    const replies = [], pending = [];
    for (const { issue, decision } of entries) {
      const live = await this.github.get(issue.number);
      const state = readCase(live);
      if (live.state === 'closed' && live.state_reason === 'completed' && state?.verified && same(state.decision, decision)) {
        replies.push({ issue: issue.number, action: decision.action, verified: state.verified.commit });
      } else {
        pending.push(issue.number);
      }
    }
    return { replies, pending };
  }

  async recoverReplies(entry, owner, eventComment) {
    const { state } = entry;
    if (!owner?.id || (entry.issue.state !== 'open' && !eventComment)) return 'ignored';
    const comments = await this.github.comments(entry.issue.number);
    const human = humanReplies(entry.issue, comments, owner);
    const replies = this.ownerDecisionWorker ? human : ownerComments(entry.issue, comments, owner);
    if (eventComment && !replies.some(c => c.id === eventComment.id && c.body === eventComment.body &&
      c.created_at === c.updated_at)) return 'ignored';
    entry.comments = comments;
    entry.replies = replies;
    entry.owner = owner;
    const latest = human.at(-1);
    const editorial = editorialNotice(state.notice);
    if (editorial && latest && editorialWord(latest.body)) {
      if (eventComment && (!sameComment(latest, eventComment) || eventComment.performed_via_github_app)) return 'ignored';
      const decision = await this.originalEditorial(entry, latest);
      if (!decision) return 'ignored';
      if (same(state.decision, decision)) return 'replay';
      if (!this.canRecordEditorial(entry, decision)) return 'ignored';
      await this.recordEditorial(entry, decision);
      return decision.action;
    }
    let result = 'ignored';
    for (const comment of replies) {
      if (editorial && editorialWord(comment.body)) continue;
      if (this.ownerDecisionWorker && (comment !== replies.at(-1) || !comment.body.startsWith(`${COMMAND} `))) continue;
      if (this.ownerDecisionWorker && eventComment && comment.id !== eventComment.id) continue;
      const id = comment.id;
      let reply = 'replay';
      let message;
      if (!this.hasAcknowledgement(comments, id)) {
        if (state.decision?.id === id) {
          message = state.decision.action === 'cannot-verify'
            ? 'Recorded: cannot verify. The case remains open for current evidence.'
            : `Recorded: ${state.decision.action}. The exact decision will use the protected release process.`;
        } else if (id < Math.max(state.decision?.id ?? 0, state.manual?.id ?? 0)) {
          reply = 'older-response';
          message = 'A newer owner reply is already recorded for this case.';
        } else if (state.manual?.id === id) {
          reply = state.manual.kind;
          message = this.manualReceipt(comment);
        } else if (state.verified || entry.issue.state !== 'open' || !this.isCurrent(state)) {
          reply = 'stale';
          message = 'This review describes an older notice or a closed case. Use the current case or review the published outcome before proceeding.';
          // A newer reply while an accepted decision is awaiting readback still needs review.
          if (entry.issue.state === 'open' && state.decision && !state.verified) {
            await this.recordManual(entry, comment, 'manual-evidence');
            message += ` ${this.manualReceipt(comment)}`;
          }
        } else {
          let decision;
          if (/^\/review-trading-notice(?:\s|$)/.test(comment.body) && comment.created_at === comment.updated_at) {
            try {
              decision = parseDecision(comment.body, state, utcDay(comment.created_at));
            } catch (error) {
              reply = 'invalid';
              message = error.message + ' ';
            }
          }
          if (decision) {
            await this.github.assertMain(this.commit);
            state.decision = { ...decision, id, commentUrl: comment.html_url, submittedDay: utcDay(comment.created_at) };
            delete state.manual;
            delete state.attempt;
            delete state.progress;
            entry.issue = await this.save(entry.issue, state);
            reply = decision.action;
            message = reply === 'cannot-verify'
              ? this.manualReceipt(comment)
              : `Recorded: ${reply}. The exact decision will use the protected release process.`;
          } else {
            if (reply !== 'invalid') reply = 'manual-evidence';
            await this.recordManual(entry, comment, reply);
            message = (message ?? '') + this.manualReceipt(comment);
          }
        }
        await this.acknowledge(entry.issue, id, message);
      }
      if (id === eventComment?.id) result = reply;
    }
    return result;
  }

  manualReceipt(comment) {
    const deadline = dueDay(utcDay(comment.created_at));
    return `Owner reply received. Current evidence or a fresh structured decision is needed by ${deadline} UTC. Use the case command with the named source and finding, or record \'cannot-verify\' if the evidence is inconclusive.`;
  }

  async recordManual(entry, comment, kind) {
    await this.github.assertMain(this.commit);
    entry.state.manual = { id: comment.id, kind, submittedDay: utcDay(comment.created_at) };
    entry.issue = await this.save(entry.issue, entry.state);
  }

  async decisionComment(entry) {
    const { issue, state, replies = [] } = entry;
    const decision = state.decision;
    const comment = decision?.kind === EDITORIAL
      ? humanReplies(issue, entry.comments ?? [], entry.owner).at(-1)
      : replies.at(-1);
    if (!decision || !comment || comment.id !== decision.id || comment.html_url !== decision.commentUrl ||
        comment.created_at !== comment.updated_at) return;
    if (decision.kind === EDITORIAL) {
      const parsed = await this.originalEditorial(entry, comment);
      return same(parsed, decision) ? comment : undefined;
    }
    try {
      // Older stored amendments used the processing date. Recheck the original command against that record.
      const day = decision.submittedDay ?? (decision.action === 'amend' ? decision.expected?.published_at : utcDay(comment.created_at));
      const parsed = parseDecision(comment.body, state, day);
      if (same(parsed, Object.fromEntries(Object.entries(decision).filter(([key]) =>
        !['id', 'commentUrl', 'submittedDay'].includes(key)))) && comment.html_url.startsWith(issue.html_url + '#')) return comment;
    } catch {
      return undefined;
    }
  }

  exactEffect(state) {
    const id = state.notice.venue_id;
    const expected = state.decision?.expected ?? undefined;
    return state.decision && Object.hasOwn(state.decision, 'expected') && this.venues.has(id) && !this.hidden.has(id) &&
      (!expected || (expected.published_at <= this.today && expected.review_by >= this.today)) &&
      same(this.notices.get(id), expected) && same(this.bundle.trading_notices?.[id], expected);
  }

  async progress(entry, phase, label, deadline) {
    const { state } = entry;
    const { candidate, run } = state.attempt ?? {};
    const progress = { phase, label, deadline, ...(candidate && { candidate }), ...(run && { run }) };
    if (same(state.progress, progress) && same(readCase(entry.issue), state)) return;
    state.progress = progress;
    entry.issue = await this.save(entry.issue, state);
  }

  async reconcile(entry) {
    const { issue, state } = entry;
    if (issue.state !== 'open' || (!state.decision && !state.manual)) return;
    const comment = await this.decisionComment(entry);
    const original = entry.replies?.find(item => item.id === state.decision?.id);
    const day = state.manual?.submittedDay ?? state.decision?.submittedDay ??
      (original ? utcDay(original.created_at) : state.notice.review_by);
    const deadline = dueDay(day);
    const expected = state.decision?.expected;
    const expired = expected && (expected.published_at > this.today || expected.review_by <= this.today);
    const exact = this.exactEffect(state);
    state.stale = !exact && !this.isCurrent(state);
    let reason;
    let phase = 'blocked';
    if (state.manual) reason = 'Awaiting a fresh structured owner decision or current evidence.';
    else if (!comment) reason = 'The original, latest owner decision could not be verified. Post a fresh command and evidence.';
    else if (state.decision.action === 'cannot-verify') reason = 'Awaiting current evidence for the notice.';
    else if (exact) {
      if (await this.publicBundleMatches()) {
        await this.github.assertMain(this.commit);
        const live = await this.github.get(issue.number);
        const comments = await this.github.comments(issue.number);
        const replies = humanReplies(live, comments, entry.owner);
        if (live.body !== issue.body || live.state !== 'open' ||
            !await this.decisionComment({ ...entry, issue: live, comments, replies })) return;
        await this.github.assertMain(this.commit);
        state.verified = { day: this.today, commit: this.commit };
        delete state.progress;
        state.stale = false;
        await this.close(await this.save(live, state));
        return 'verified';
      }
      if (state.attempt?.candidate !== this.commit || (state.attempt?.pagesCount ?? 0) >= 3 || this.today >= deadline) {
        phase = 'staged';
        reason = 'The exact change is on main and Pages readback is outstanding. Check the Pages build and run a main-branch scan.';
      } else {
        if (state.attempt.pagesDay === this.today) return;
        await this.progress(entry, 'staged', 'The exact change is on main. Awaiting verified Pages readback.', deadline);
        return 'pages';
      }
    } else if (state.stale) {
      reason = 'The current source no longer matches this decision. Review the current notice and obtain fresh evidence.';
    } else if (expired) reason = 'The requested review date has arrived. Obtain current evidence and a fresh owner decision.';
    else if ((state.attempt?.count ?? 0) >= 3 || this.today >= deadline) {
      reason = 'Protected promotion has reached its retry limit or deadline. Check the linked run and request a fresh owner decision.';
    } else {
      if (state.attempt?.day !== this.today) {
        await this.progress(entry, 'pending', 'Owner decision verified. Awaiting the protected candidate check.', deadline);
        return 'candidate';
      }
      return;
    }
    delete state.verified;
    await this.progress(entry, phase, reason, deadline);
    const id = state.manual?.id ?? state.decision.id;
    if (this.today >= deadline && !this.hasAcknowledgement(entry.comments ?? [], `${id}:overdue`)) {
      await this.acknowledge(entry.issue, `${id}:overdue`, `**Trading notice follow-up overdue since ${deadline} UTC.**\n\n${reason}`);
    }
  }

  async publishPages(entries, publisher) {
    if (!entries.length) return;
    for (const entry of entries) {
      const attempt = entry.state.attempt;
      attempt.pagesDay = this.today;
      attempt.pagesCount = (attempt.pagesCount ?? 0) + 1;
      attempt.run = publisher.run;
      await this.progress(entry, 'staged', 'The exact change is on main. Checking Pages deployment and public readback.', entry.state.progress.deadline);
    }
    try {
      await publisher.pages(this.commit);
    } catch (error) {
      console.warn(error.message);
      for (const entry of entries) {
        await this.progress(entry, 'staged', 'The exact change is on main. Pages verification failed. See the Actions run.', entry.state.progress.deadline);
      }
      return;
    }
    this.publicBundleMatches = publisher.readback(this.commit);
    for (const entry of entries) await this.reconcile(entry);
  }

  async followThrough(entries, publisher, owner) {
    const candidates = [], pages = [];
    for (const entry of entries) {
      entry.owner = owner;
      const result = await this.reconcile(entry);
      if (result === 'candidate') candidates.push(entry);
      if (result === 'pages') pages.push(entry);
    }
    if (!publisher) return;
    // Recover a Pages request on its recorded commit before advancing main again.
    if (pages.length) {
      await this.publishPages(pages, publisher);
      return;
    }
    if (!candidates.length) return;
    await this.github.assertMain(this.commit);
    for (const entry of candidates) {
      const { state } = entry;
      state.attempt = { count: (state.attempt?.count ?? 0) + 1, day: this.today, run: publisher.run };
      await this.progress(entry, 'pending', 'Building the protected notice candidate.', state.progress.deadline);
    }
    let candidate, promoted;
    try {
      candidate = await publisher.stage({ base: this.commit, day: this.today,
        changes: candidates.map(({ state }) => ({ old: state.notice, expected: state.decision.expected })) });
      if (!/^[a-f0-9]{40}$/.test(candidate) || candidate === this.commit) throw new Error('Invalid candidate commit.');
      promoted = publisher.release(candidate);
      if (candidates.some(({ state }) => !promoted.exactEffect(state))) {
        throw new Error('Staged commit does not contain the exact owner decisions.');
      }
      for (const entry of candidates) {
        entry.state.attempt.candidate = candidate;
        await this.progress(entry, 'staged', 'Candidate staged. Protected validation and Pages readback are pending.', entry.state.progress.deadline);
      }
      const guards = await Promise.all(candidates.map(async entry => ({ number: entry.issue.number, body: entry.issue.body,
        comment: await this.decisionComment(entry), reviewBy: entry.state.decision.expected?.review_by ?? null })));
      if (guards.some(guard => !guard.comment)) throw new Error('An original owner decision could not be revalidated.');
      await publisher.promote(candidate, { guards, owner });
    } catch (error) {
      console.warn(error.message);
      for (const entry of candidates) {
        await this.progress(entry, 'blocked', 'Protected promotion was not confirmed. See the Actions run. The next scan checks main before any retry.', entry.state.progress.deadline);
      }
      return;
    }
    await this.github.assertMain(candidate);
    await promoted.publishPages(candidates, publisher);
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

  async scan({ resolution, owner, publisher } = {}) {
    await this.github.assertMain(this.commit);
    const cases = new Map();
    const issues = await this.github.issues();
    for (const issue of issues) {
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
    for (const entry of cases.values()) {
      await this.recoverReplies(entry, owner);
    }
    for (const issue of issues.filter(item => !this.ownerDecisionWorker && venueMarker(item, owner, bot))) {
      await venueReplies({ github: this.github, issue, owner, today: this.today, bot, issues });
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
      if (issue.state === 'open' && !state.decision && !state.manual &&
          !(this.ownerDecisionWorker && entry.replies?.length) && ['new', 'failed_pre_send'].includes(state.delivery)) {
        await this.github.assertMain(this.commit);
        await this.deliver(issue, state);
      }
      results.push({ issue: issue.number, key, delivery: state.delivery });
      if (issue.state === 'open' && !state.decision && !state.manual &&
          !(this.ownerDecisionWorker && entry.replies?.length) && ['failed_pre_send', 'uncertain', 'reserved'].includes(state.delivery)) {
        failures.push(issue.number);
      }
    }
    await this.followThrough([...cases.values()], publisher, owner);
    return { cases: results, deliveryFailures: failures };
  }
}

export { ReviewRun, bot, caseKey, readCase, syntax, utcDay };
