import assert from 'node:assert/strict';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import test from 'node:test';
import { deflateSync } from 'node:zlib';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const { runWorkflow } = await import(pathToFileURL(path.join(root, 'trading_notice_workflow.mjs')));
const { readCase } = await import(pathToFileURL(path.join(root, 'trading_notice_review.mjs')));
const OWNER = { id: 17, login: 'repo-owner', type: 'User' };
const BOT = { id: 41898282, login: 'github-actions[bot]', type: 'Bot' };
const COMMIT = 'a'.repeat(40);
const DEC_03 = Date.parse('2026-12-03T12:00:00Z');

function mockGitHub(issueFiveBody) {
  const issues = new Map([[5, { number: 5, title: 'Existing owner review queue', body: issueFiveBody,
    state: 'open', user: BOT, html_url: 'https://github.test/issues/5', comments: [] }]]);
  const calls = [];
  let nextIssue = 6;
  let loseFirstCreateResponse = false;
  let latestCommit = COMMIT;
  let publicBytes;
  let publicMatches = false;
  const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } });
  const fetcher = async (url, options = {}) => {
    const href = String(url); calls.push({ url: href, method: options.method ?? 'GET' });
    if (href === 'https://bassbeermap.com/directory-release.json') {
      return new Response(publicMatches ? publicBytes : Buffer.from('old public bytes'), { status: 200 });
    }
    const endpoint = new URL(href).pathname.replace('/repos/acme/BassBeerMap', '');
    if (endpoint === '/commits/main') return json({ sha: latestCommit });
    if (endpoint === '/issues' && (!options.method || options.method === 'GET')) {
      return json([...issues.values()].map(({ comments, ...issue }) => issue));
    }
    if (endpoint === '/issues' && options.method === 'POST') {
      const fields = JSON.parse(options.body); const number = nextIssue++;
      issues.set(number, { number, ...fields, state: 'open', state_reason: null, user: BOT,
        html_url: `https://github.test/issues/${number}`, comments: [] });
      if (loseFirstCreateResponse) { loseFirstCreateResponse = false; throw new Error('connection lost after GitHub created issue'); }
      return json({ number });
    }
    const match = endpoint.match(/^\/issues\/(\d+)(?:\/(comments))?$/);
    if (!match) throw new Error(`Unexpected mocked request ${options.method ?? 'GET'} ${endpoint}`);
    const [, numberText, suffix] = match, number = Number(numberText), issue = issues.get(number);
    if (!issue) return json({ message: 'not found' }, 404);
    if (suffix === 'comments' && (!options.method || options.method === 'GET')) return json(issue.comments);
    if (suffix === 'comments' && options.method === 'POST') {
      const body = JSON.parse(options.body).body; issue.comments.push({ id: issue.comments.length + 100, user: BOT, body }); return json({});
    }
    if (options.method === 'PATCH') {
      const fields = JSON.parse(options.body); Object.assign(issue, fields);
      if (Object.hasOwn(fields, 'body') || Object.hasOwn(fields, 'title')) issue.user = BOT;
      return json(issue);
    }
    return json(issue);
  };
  return {
    fetcher, issues, calls,
    setLoseCreate() { loseFirstCreateResponse = true; },
    setLatestCommit(value) { latestCommit = value; },
    publish(bytes) { publicBytes = Buffer.from(bytes); publicMatches = true; },
    get commit() { return latestCommit; },
    get sourceWrites() { return calls.filter(call => /\/(?:git\/refs|contents)(?:\/|$)/.test(new URL(call.url).pathname) && ['POST', 'PUT', 'PATCH', 'DELETE'].includes(call.method)).length; },
    get issueFive() { return issues.get(5); },
  };
}

function caseState(issue) { return readCase(issue); }
function ownerEvent(issue, id, body) {
  const timestamp = new Date(DEC_03).toISOString();
  return { action: 'created', issue, comment: { id, body, user: OWNER, html_url: `${issue.html_url}#issuecomment-${id}`,
    created_at: timestamp, updated_at: timestamp }, sender: OWNER };
}
function ownerComment(issue, body, id, gh, manifestBytes, bundleBytes, overrides = {}) {
  const event = { ...ownerEvent(issue, id, body), repository: { owner: OWNER } };
  if (overrides.author) event.comment.user = overrides.author;
  if (overrides.sender) event.sender = overrides.sender;
  if (!issue.comments.some(comment => comment.id === id)) issue.comments.push(event.comment);
  return runWorkflow({ env: { GITHUB_REPOSITORY: 'acme/BassBeerMap', GH_TOKEN: 'mock', GITHUB_EVENT_NAME: 'issue_comment' },
    event, manifestBytes, bundleBytes, commit: gh.commit, now: DEC_03,
    fetcher: gh.fetcher, smtp: async () => { throw new Error('comment must not send mail'); } });
}

export async function runTradingNoticeExercise() {
  const legacyNotices = [
    { venue_id: 'test-legacy-closure', text: 'The operator reports a temporary closure.', source: 'Operator', source_url: 'https://example.edu/operator', published_at: '2026-11-20', review_by: '2026-12-02' },
    { venue_id: 'test-legacy-sale', text: 'The premises have been advertised for sale.', source: 'Property advert', source_url: 'https://example.edu/property', published_at: '2026-11-20', review_by: '2026-12-02' },
  ];
  const synthetic = [
    { venue_id: 'test-due-dec03', text: 'Synthetic notice due on 3 December.', source: 'Operator', source_url: 'https://operator.example.org/other', published_at: '2026-11-20', review_by: '2026-12-03' },
    { venue_id: 'test-failed-known', text: 'Synthetic known failure.', source: 'Operator', source_url: 'https://operator.example.org/known', published_at: '2026-11-20', review_by: '2026-12-03' },
    { venue_id: 'test-failed-ambiguous', text: 'Synthetic ambiguous failure.', source: 'Operator', source_url: 'https://operator.example.org/ambiguous', published_at: '2026-11-20', review_by: '2026-12-03' },
  ];
  const source = { schema_version: 1, manual_hides: [], notices: [...legacyNotices, ...synthetic] };
  const bundle = {
    schema_version: 1,
    rows: source.notices.map(({ venue_id }) => ({ venue_id, pub_name: `Synthetic ${venue_id}`, place_name: 'Test Town' })),
    trading_notices: Object.fromEntries(source.notices.map(notice => [notice.venue_id, notice])),
  };
  const legacyItems = Object.fromEntries(legacyNotices.map(notice => [`notice:${notice.venue_id}`, 'h:aaaaaaaaaaaaaaaa']));
  const oldState = { schema_version: 4, items: legacyItems, pending: {} };
  const legacyMarker = `<!-- bassbeermap-notification-state:v2:${deflateSync(JSON.stringify(oldState)).toString('base64url')} -->`;
  const issueFiveBody = `Existing owner review queue\n\n${legacyMarker}`;
  let manifestBytes = Buffer.from(JSON.stringify(source)), bundleBytes = Buffer.from(JSON.stringify(bundle));
  const gh = mockGitHub(issueFiveBody); gh.setLoseCreate();
  const sent = [], mailOutcomes = ['accepted', 'accepted', 'accepted', 'failed_pre_send', new Error('SMTP accepted but response was lost')];
  const smtp = async message => { sent.push(message); const result = mailOutcomes.shift() ?? 'accepted'; if (result instanceof Error) throw result; return result; };
  const env = { GITHUB_REPOSITORY: 'acme/BassBeerMap', GH_TOKEN: 'mock', GITHUB_EVENT_NAME: 'schedule', GITHUB_REF: 'refs/heads/main' };
  const event = { repository: { owner: OWNER }, sender: { id: OWNER.id } };
  const scan = (day, patch = {}) => runWorkflow({ env, event, manifestBytes, bundleBytes, commit: gh.commit,
    now: Date.parse(`${day}T12:00:00Z`), fetcher: gh.fetcher, smtp, ...patch });
  let scanQueue = Promise.resolve();
  const serializedScan = (day, patch = {}) => {
    const result = scanQueue.then(() => scan(day, patch));
    scanQueue = result.catch(() => {});
    return result;
  };
  const dec01 = await scan('2026-12-01');
  assert.deepEqual(dec01.cases, []);
  assert.equal(sent.length, 0);
  let lostCreateRecovered = false, lostCreateError;
  try { await scan('2026-12-02'); } catch (error) { lostCreateError = error; lostCreateRecovered = /connection lost/.test(error.message); }
  assert.equal(lostCreateRecovered, true, `first create response is lost after remote creation: ${lostCreateError?.message}`);
  const dec02 = await scan('2026-12-02');
  assert.equal(dec02.cases.length, 2, 'both legacy fixture notices are due inclusively on 2 December');
  const dec02Issue = gh.issues.get(dec02.cases[0].issue);
  const dec02Ids = dec02.cases.map(row => caseState(gh.issues.get(row.issue)).notice.venue_id);
  assert.deepEqual(dec02Ids.sort(), legacyNotices.map(n => n.venue_id).sort());
  // An independent schedule runs with only the current manifest and bundle; the
  // mocked PDF run failed and no source push or notification callback occurred.
  const dec03 = await scan('2026-12-03', { env: { ...env, SIMULATED_PDF_OUTCOME: 'failed' } });
  assert.deepEqual(dec03.cases.map(row => caseState(gh.issues.get(row.issue)).notice.venue_id).sort(), source.notices.map(n => n.venue_id).sort());
  const issueDec03 = gh.issues.get(dec03.cases.find(row => caseState(gh.issues.get(row.issue)).notice.venue_id === 'test-due-dec03').issue);
  assert.equal(gh.issueFive.body, issueFiveBody, 'legacy Issue #5 body remains byte-for-byte unchanged');
  for (const fixture of legacyNotices) {
    const linked = dec03.cases.find(row => caseState(gh.issues.get(row.issue)).notice.venue_id === fixture.venue_id);
    const mail = sent.find(message => message.body.includes(`https://github.test/issues/${linked.issue}`));
    assert.ok(mail,
      `legacy notice ${fixture.venue_id} receives its own new case link`);
    assert.equal(mail.subject, `BassBeerMap: Trading notice review — ${caseState(gh.issues.get(linked.issue)).venue.pub_name}`);
    assert.ok(mail.body.includes(fixture.text));
  }
  assert.equal(sent.length, 5, 'each new eligible case attempts one reminder');
  assert.match(sent[0].body, /https:\/\/github\.test\/issues\/\d+/);
  assert.equal(new Set(sent.map(message => message.messageId)).size, 5);
  assert.equal(dec03.deliveryFailures.length, 2, 'known and ambiguous SMTP failures remain held');

  // A serialized retry scan observes the issue created before the lost API response.
  const callsBeforeRetry = gh.calls.length;
  const [retry, concurrentRetry] = await Promise.all([serializedScan('2026-12-03'), serializedScan('2026-12-03')]);
  assert.equal(retry.cases.length, 5);
  assert.equal(concurrentRetry.cases.length, 5, 'parallel retry invocations are serialized');
  assert.equal(sent.length, 6, 'known pre-send failure retries on the next serialized scan');
  assert.ok(gh.calls.length > callsBeforeRetry);
  const noMutation = runWorkflow({ env: { ...env, GITHUB_REF: 'refs/heads/feature' }, event,
    manifestBytes, bundleBytes, commit: COMMIT, fetcher: gh.fetcher, smtp });
  await assert.rejects(noMutation, /main-branch/);
  const beforeUnauthorizedResolution = gh.calls.length;
  await assert.rejects(runWorkflow({ env: { ...env, GITHUB_EVENT_NAME: 'workflow_dispatch', GITHUB_ACTOR: 'someone-else' },
    event: { ...event, inputs: { delivery_resolution: 'confirm_sent', issue_number: '6' } }, manifestBytes, bundleBytes,
    commit: COMMIT, fetcher: gh.fetcher, smtp }), /repository owner/);
  assert.equal(gh.calls.length, beforeUnauthorizedResolution, 'unauthorized delivery resolution does not read or mutate GitHub');
  const ordinary = await ownerComment(issueDec03, 'Thanks, I will check this later.', 198, gh, manifestBytes, bundleBytes);
  assert.equal(ordinary.reply, 'manual-evidence');
  assert.match(issueDec03.comments.at(-1).body, /needed by 2026-12-10 UTC/);

  const key = caseState(issueDec03).key;
  const smtpBeforeComment = sent.length;
  const evidenceUrl = legacyNotices[0].source_url;
  const rejected = await ownerComment(issueDec03, `/review-trading-notice ${key} still-accurate 2026-12-03 ${evidenceUrl}\nEvidence: The listing still reports a temporary closure.`, 201, gh, manifestBytes, bundleBytes);
  assert.equal(rejected.reply, 'invalid', 'next review date must be later than UTC today');
  assert.match(issueDec03.comments.at(-1).body, /next review date must be later/);
  const missingEvidence = await ownerComment(issueDec03, `/review-trading-notice ${key} withdraw https://example.com/source\nEvidence: A placeholder citation is insufficient.`, 202, gh, manifestBytes, bundleBytes);
  assert.equal(missingEvidence.reply, 'invalid');
  assert.match(issueDec03.comments.at(-1).body, /real HTTPS source/);
  assert.equal(sent.length, smtpBeforeComment);
  const unauthorized = await ownerComment(issueDec03, `/review-trading-notice ${key} cannot-verify`, 203, gh, manifestBytes, bundleBytes, { author: { id: 22, login: 'other', type: 'User' } });
  assert.equal(unauthorized.reply, 'ignored');

  const renewalCommand = `/review-trading-notice ${caseState(dec02Issue).key} still-accurate 2026-12-10 ${evidenceUrl}\nEvidence: The business listing still reports temporary closure pending new tenants.`;
  const accurate = await ownerComment(dec02Issue, renewalCommand, 203, gh, manifestBytes, bundleBytes);
  assert.equal(accurate.reply, 'still-accurate', JSON.stringify(dec02Issue.comments.at(-1)));
  const accurateExpected = { ...legacyNotices[0], review_by: '2026-12-10' };
  assert.deepEqual(caseState(dec02Issue).decision.expected, accurateExpected);
  assert.equal(dec02Issue.state, 'open');
  const acknowledgementCount = dec02Issue.comments.length;
  const replay = await ownerComment(dec02Issue, renewalCommand, 203, gh, manifestBytes, bundleBytes);
  assert.equal(replay.reply, 'replay');
  assert.equal(dec02Issue.comments.length, acknowledgementCount);
  source.notices[0] = accurateExpected; bundle.trading_notices[accurateExpected.venue_id] = accurateExpected;
  manifestBytes = Buffer.from(JSON.stringify(source)); bundleBytes = Buffer.from(JSON.stringify(bundle));
  gh.setLatestCommit('b'.repeat(40));
  await scan('2026-12-03');
  assert.equal(dec02Issue.state, 'open', 'repository effect alone cannot close the case');
  gh.publish(bundleBytes);
  await scan('2026-12-03');
  assert.equal(dec02Issue.state, 'closed', 'still-accurate case closes after exact public bytes are verified');
  assert.equal(caseState(dec02Issue).verified.commit, gh.commit);

  const amendIssue = gh.issues.get(dec03.cases.find(row => caseState(gh.issues.get(row.issue)).notice.venue_id === legacyNotices[1].venue_id).issue);
  const amendKey = caseState(amendIssue).key;
  const amendedText = 'Operator confirms the revised temporary closure wording.';
  const amended = await ownerComment(amendIssue, `/review-trading-notice ${amendKey} amend 2026-12-15 ${legacyNotices[1].source_url}\nEvidence: The property advertisement identifies the freehold and does not confirm reopening.\nNotice: ${amendedText}`, 204, gh, manifestBytes, bundleBytes);
  assert.equal(amended.reply, 'amend');
  const amendedExpected = { ...legacyNotices[1], text: amendedText, source: 'Owner-reviewed evidence', published_at: '2026-12-03', review_by: '2026-12-15' };
  source.notices[1] = amendedExpected; bundle.trading_notices[amendedExpected.venue_id] = amendedExpected;
  manifestBytes = Buffer.from(JSON.stringify(source)); bundleBytes = Buffer.from(JSON.stringify(bundle));
  gh.setLatestCommit('c'.repeat(40)); gh.publish(bundleBytes);
  await scan('2026-12-03');
  assert.equal(gh.issues.get(amendIssue.number).state, 'closed', 'amended case closes only after exact expected public record is verified');

  const cannotIssue = gh.issues.get(dec03.cases.find(row => caseState(gh.issues.get(row.issue)).notice.venue_id === 'test-failed-known').issue);
  const cannot = await ownerComment(cannotIssue, `/review-trading-notice ${caseState(cannotIssue).key} cannot-verify`, 205, gh, manifestBytes, bundleBytes);
  assert.equal(cannot.reply, 'cannot-verify');
  await scan('2026-12-03');
  assert.equal(cannotIssue.state, 'open', 'cannot-verify keeps the case open');
  assert.deepEqual(bundle.trading_notices['test-failed-known'], synthetic[1]);

  const ambiguousIssue = gh.issues.get(dec03.cases.find(row => caseState(gh.issues.get(row.issue)).notice.venue_id === 'test-failed-ambiguous').issue);
  const resolutionEvent = { ...event, inputs: { delivery_resolution: 'confirm_not_sent', issue_number: String(ambiguousIssue.number) } };
  await runWorkflow({ env: { ...env, GITHUB_EVENT_NAME: 'workflow_dispatch', GITHUB_ACTOR: OWNER.login }, event: resolutionEvent,
    manifestBytes, bundleBytes, commit: gh.commit, now: DEC_03, fetcher: gh.fetcher,
    smtp: async message => { sent.push(message); return 'accepted'; } });
  assert.equal(caseState(ambiguousIssue).delivery, 'accepted', 'operator resolves ambiguity before a deliberate retry');

  // A queued amendment is distinct from a new source edit. The old case becomes stale and cannot close by implication.
  const staleNotice = synthetic[1];
  const staleIssue = cannotIssue;
  const changedNotice = { ...staleNotice, text: 'A later source edit superseded this case.' };
  source.notices[3] = changedNotice; bundle.trading_notices[changedNotice.venue_id] = changedNotice;
  manifestBytes = Buffer.from(JSON.stringify(source)); bundleBytes = Buffer.from(JSON.stringify(bundle));
  gh.setLatestCommit('d'.repeat(40));
  await scan('2026-12-03');
  assert.equal(caseState(staleIssue).stale, true);
  assert.ok([...gh.issues.values()].some(issue => issue.number !== staleIssue.number && caseState(issue)?.notice.venue_id === changedNotice.venue_id && caseState(issue)?.key !== caseState(staleIssue).key),
    'a changed source notice receives a distinct current case');
  const staleReply = await ownerComment(staleIssue, `/review-trading-notice ${caseState(staleIssue).key} withdraw ${evidenceUrl}\nEvidence: Current operator confirms closure`, 206, gh, manifestBytes, bundleBytes);
  assert.equal(staleReply.reply, 'stale');
  assert.equal(staleIssue.state, 'open');

  const withdrawn = await ownerComment(issueDec03, `/review-trading-notice ${key} withdraw ${evidenceUrl}\nEvidence: The operator withdrew the temporary closure statement.`, 207, gh, manifestBytes, bundleBytes);
  assert.equal(withdrawn.reply, 'withdraw');
  assert.equal(issueDec03.state, 'open');
  source.notices = source.notices.filter(notice => notice.venue_id !== 'test-due-dec03');
  delete bundle.trading_notices['test-due-dec03'];
  manifestBytes = Buffer.from(JSON.stringify(source)); bundleBytes = Buffer.from(JSON.stringify(bundle));
  gh.setLatestCommit('e'.repeat(40)); gh.publish(bundleBytes);
  await scan('2026-12-03');
  assert.equal(issueDec03.state, 'closed');
  assert.ok(bundle.rows.some(row => row.venue_id === 'test-due-dec03'));

  return {
    summary: { lostCreateRecovered, dueOnDec01: dec01.cases.length, dueOnDec02: dec02.cases.length,
      dueOnDec03: dec03.cases.length, serializedRetry: true, oldIssue5Untouched: gh.issueFive.body === issueFiveBody,
      migratedVenues: dec02.cases.map(row => ({ venue: caseState(gh.issues.get(row.issue)).venue.pub_name,
        simulatedIssue: gh.issues.get(row.issue).html_url })),
      simulatedSmtpAttempts: sent.length, invalidOwnerCommandRejected: rejected.reply === 'invalid',
      ordinaryCommentAcknowledged: ordinary.reply === 'manual-evidence', unauthorizedIgnored: unauthorized.reply === 'ignored',
      repeatedCommandAcknowledgedOnce: replay.reply === 'replay', exactPublicVerification: dec02Issue.state === 'closed',
      amendedCaseClosed: amendIssue.state === 'closed', withdrawnCaseClosed: issueDec03.state === 'closed',
      cannotVerifyOpen: cannotIssue.state === 'open', staleEditDistinct: staleReply.reply === 'stale',
      initialDeliveryFailures: dec03.deliveryFailures.length, sourceWrites: gh.sourceWrites },
    exampleEmail: sent[0],
    caseResponse: { command: renewalCommand, acknowledgement: dec02Issue.comments.at(-1).body,
      queueEffect: accurateExpected, issueState: dec02Issue.state, verified: caseState(dec02Issue).verified },
  };
}

test('local trading notice review workflow has isolated mocked GitHub and SMTP boundaries', async () => {
  const result = await runTradingNoticeExercise();
  assert.equal(result.summary.oldIssue5Untouched, true);
  assert.equal(result.summary.sourceWrites, 0);
  assert.equal(result.summary.simulatedSmtpAttempts, 8);
  assert.equal(result.summary.dueOnDec02, 2);
  assert.equal(result.summary.dueOnDec03, 5);
});

function localFollowThrough() {
  const notice = { venue_id: 'fixture-only', text: 'Fixture temporary closure', published_at: '2026-11-01',
    review_by: '2026-12-03', source_url: 'https://operator.co.uk/notice' };
  const source = { schema_version: 1, notices: [notice], manual_hides: [] };
  const bundle = { schema_version: 1, rows: [{ venue_id: notice.venue_id, pub_name: 'Fixture', place_name: 'Test' }],
    trading_notices: { [notice.venue_id]: notice } };
  const gh = mockGitHub('legacy notice queue');
  const candidate = 'f'.repeat(40);
  const calls = [];
  const snapshots = new Map();
  const save = sha => snapshots.set(sha, { manifestBytes: Buffer.from(JSON.stringify(source)), bundleBytes: Buffer.from(JSON.stringify(bundle)) });
  save(COMMIT);
  const publisher = {
    run: 'https://github.test/actions/runs/1', snapshot: sha => snapshots.get(sha),
    async stage(plan) {
      calls.push('stage');
      assert.deepEqual(plan.changes, [{ old: notice, expected: null }]);
      assert.equal(plan.base, COMMIT);
      source.notices = [];
      bundle.trading_notices = {};
      save(candidate);
      return candidate;
    },
    async promote(sha, { guards }) {
      calls.push('promote');
      assert.equal(sha, candidate);
      assert.equal(guards.length, 1);
      assert.match(guards[0].body, /Candidate staged/);
      assert.match(guards[0].comment.body, /withdraw/);
      gh.setLatestCommit(sha);
      // Model losing the runner after the protected push, before its Pages request.
      throw new Error('Lost response after promotion');
    },
    async pages(sha) {
      calls.push('pages');
      assert.equal(sha, candidate);
      gh.publish(snapshots.get(sha).bundleBytes);
    },
  };
  const scan = (day = '2026-12-03') => runWorkflow({
    env: { GITHUB_REPOSITORY: 'acme/BassBeerMap', GH_TOKEN: 'mock', GITHUB_EVENT_NAME: 'schedule', GITHUB_REF: 'refs/heads/main' },
    event: { repository: { owner: OWNER } }, ...snapshots.get(gh.commit), commit: gh.commit,
    now: Date.parse(`${day}T12:00:00Z`), fetcher: gh.fetcher, smtp: async () => 'accepted', publisher,
  });
  const comment = (issue, id, text) => {
    const { comment: created } = ownerEvent(issue, id, text);
    issue.comments.push(created);
    return created;
  };
  const withdraw = issue => `/review-trading-notice ${caseState(issue).key} withdraw ${notice.source_url}\nEvidence: The operator withdrew the notice on their own listing.`;
  const respond = (issue, id, body) => {
    const { manifestBytes, bundleBytes } = snapshots.get(gh.commit);
    return ownerComment(issue, body, id, gh, manifestBytes, bundleBytes);
  };
  return { gh, scan, comment, withdraw, respond, calls, candidate };
}

test('the scan recovers a missed command and resumes after a lost promotion response', async () => {
  const { gh, scan, comment, withdraw, calls, candidate } = localFollowThrough();
  const issue = gh.issues.get((await scan()).cases[0].issue);
  comment(issue, 600, withdraw(issue));
  await scan();
  assert.deepEqual(calls, ['stage', 'promote']);
  assert.equal(caseState(issue).progress.phase, 'blocked');
  assert.equal(issue.state, 'open', 'main on its own is insufficient for closure');
  await scan('2026-12-04');
  assert.deepEqual(calls, ['stage', 'promote', 'pages']);
  assert.equal(issue.state, 'closed');
  assert.equal(caseState(issue).verified.commit, candidate);
  await scan('2026-12-04');
  assert.deepEqual(calls, ['stage', 'promote', 'pages']);
  assert.equal(issue.comments.filter(c => c.user === BOT).length, 1);
});

test('a later plain reply holds a missed command and manual deadlines escalate once', async () => {
  const { gh, scan, comment, withdraw, calls } = localFollowThrough();
  const issue = gh.issues.get((await scan()).cases[0].issue);
  comment(issue, 600, withdraw(issue));
  const plaintext = 'Please wait. I need to check the new evidence. $(arbitrary)';
  comment(issue, 601, plaintext);
  const venue = { number: 70, state: 'open', user: OWNER, html_url: 'https://github.test/issues/70', comments: [],
    body: '<!-- bass-venue-review:pdf-postcode:v-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa -->' };
  const spoof = { ...venue, number: 71, user: { ...OWNER, id: 913 }, html_url: 'https://github.test/issues/71', comments: [] };
  const pr = { ...venue, number: 72, pull_request: {}, html_url: 'https://github.test/issues/72', comments: [] };
  const coordinate = { ...venue, number: 73, html_url: 'https://github.test/issues/73', comments: [],
    body: '<!-- bass-venue-review:coordinate:v-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb -->' };
  for (const item of [venue, spoof, pr]) {
    gh.issues.set(item.number, item);
    comment(item, 650 + item.number, plaintext);
  }
  gh.issues.set(coordinate.number, coordinate);
  comment(coordinate, 725, '/verify-location case-code https://camra.org.uk/pubs/fixture');
  await scan();
  assert.deepEqual(calls, []);
  assert.equal(caseState(issue).progress.phase, 'blocked');
  assert.equal(venue.comments.filter(c => c.user === BOT).length, 1);
  await scan('2026-12-09');
  for (const item of [issue, venue, coordinate]) assert.equal(item.comments.filter(c => /overdue/.test(c.body)).length, 0);
  await scan('2026-12-10');
  await scan('2026-12-11');
  for (const item of [issue, venue, coordinate]) {
    assert.equal(item.state, 'open');
    assert.equal(item.comments.filter(c => /overdue/.test(c.body)).length, 1);
    assert.ok(item.comments.filter(c => c.user === BOT).every(c => !c.body.includes('$(arbitrary)')));
  }
  assert.match(coordinate.comments.at(-1).body, /no verified publication receipt/);
  for (const item of [spoof, pr]) assert.ok(item.comments.every(c => c.user !== BOT));
  assert.deepEqual(calls, []);
});

test('an edited or deleted owner decision cannot be promoted by recovery', async () => {
  const { gh, scan, comment, withdraw, respond, calls } = localFollowThrough();
  const issue = gh.issues.get((await scan()).cases[0].issue);
  await respond(issue, 600, withdraw(issue));
  const accepted = issue.comments.find(c => c.id === 600);
  accepted.updated_at = '2026-12-03T13:00:00Z';
  await scan();
  assert.match(caseState(issue).progress.label, /could not be verified/);
  issue.comments = issue.comments.filter(c => c.id !== 600);
  const edited = comment(issue, 601, withdraw(issue));
  edited.updated_at = accepted.updated_at;
  await scan('2026-12-04');
  assert.equal(caseState(issue).manual.id, 601);
  assert.deepEqual(calls, []);
});
