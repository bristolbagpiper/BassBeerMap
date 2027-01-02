import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import test from 'node:test';
import { deflateSync } from 'node:zlib';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const { runWorkflow } = await import(pathToFileURL(path.join(root, 'trading_notice_workflow.mjs')));
const { caseKey, readCase } = await import(pathToFileURL(path.join(root, 'trading_notice_review.mjs')));
const { venueMarker } = await import(pathToFileURL(path.join(root, 'venue_reply_follow_up.mjs')));
const OWNER = { id: 17, login: 'repo-owner', type: 'User' };
const BOT = { id: 41898282, login: 'github-actions[bot]', type: 'Bot' };
const COMMIT = 'a'.repeat(40);
const DEC_03 = Date.parse('2026-12-03T12:00:00Z');

test('evidence-only PDF markers cannot route actionable venue follow-up', () => {
  const id = 'v-01234567-abcd-1234-abcd-0123456789ab';
  const coordinate = `<!-- bass-venue-review:coordinate:${id} -->`;
  const issue = { state: 'open', user: BOT };
  const bot = user => user.id === BOT.id;
  assert.equal(venueMarker({ ...issue, body: coordinate }, OWNER, bot), coordinate);
  for (const kind of ['pdf-identity', 'pdf-duplicate']) {
    const evidenceOnly = `<!-- bass-venue-review:${kind}:${id} -->`;
    assert.equal(venueMarker({ ...issue, body: evidenceOnly }, OWNER, bot), undefined);
    assert.equal(venueMarker({ ...issue, body: `${coordinate}\n${evidenceOnly}` }, OWNER, bot), undefined);
  }
});

function mockGitHub(issueFiveBody, repository = 'acme/BassBeerMap') {
  const issues = new Map([[5, { number: 5, title: 'Existing owner review queue', body: issueFiveBody,
    state: 'open', user: BOT, html_url: 'https://github.test/issues/5', comments: [] }]]);
  const calls = [];
  let nextIssue = 6;
  let loseFirstCreateResponse = false;
  let latestCommit = COMMIT;
  let publicBytes;
  let publicMatches = false;
  const edited = new Set();
  const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { 'content-type': 'application/json' } });
  const comments = () => [...issues.values()].flatMap(issue => issue.comments);
  const fetcher = async (url, options = {}) => {
    const href = String(url); calls.push({ url: href, method: options.method ?? 'GET' });
    if (href === 'https://bassbeermap.com/directory-release.json') {
      return new Response(publicMatches ? publicBytes : Buffer.from('old public bytes'), { status: 200 });
    }
    const endpoint = new URL(href).pathname.replace(`/repos/${repository}`, '');
    if (endpoint === '/graphql') {
      const { variables: { id } } = JSON.parse(options.body);
      const comment = comments().find(comment => comment.node_id === id);
      return json({ data: { node: comment && { id, url: comment.html_url, body: comment.body,
        createdAt: comment.created_at, updatedAt: comment.updated_at,
        lastEditedAt: edited.has(id) ? comment.updated_at : null } } });
    }
    const direct = /^\/issues\/comments\/(\d+)$/.exec(endpoint);
    if (direct) {
      const comment = comments().find(comment => comment.id === Number(direct[1]));
      return comment ? json(comment) : json({}, 404);
    }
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
    fetcher, issues, calls, edited,
    setLoseCreate() { loseFirstCreateResponse = true; },
    setLatestCommit(value) { latestCommit = value; },
    publish(bytes) { publicBytes = Buffer.from(bytes); publicMatches = true; },
    get commit() { return latestCommit; },
    get sourceWrites() { return calls.filter(call => /\/(?:git\/refs|contents)(?:\/|$)/.test(new URL(call.url).pathname) && ['POST', 'PUT', 'PATCH', 'DELETE'].includes(call.method)).length; },
    get issueFive() { return issues.get(5); },
  };
}

function caseState(issue) { return readCase(issue); }

test('daily dispatch checks admission before the usual UTC due scan and cannot replay replies', async () => {
  const venue_id = 'test-daily-notice';
  const notice = { venue_id, text: 'Synthetic notice.', source: 'Operator',
    source_url: 'https://example.edu/notice', published_at: '2026-11-20', review_by: '2026-12-03' };
  const gh = mockGitHub('Fixture');
  const env = { GITHUB_REPOSITORY: 'acme/BassBeerMap', GH_TOKEN: 'mock',
    GITHUB_EVENT_NAME: 'workflow_dispatch', GITHUB_REF: 'refs/heads/main' };
  const event = { repository: { owner: OWNER }, inputs: { daily_slot: '2026-12-03', delivery_resolution: 'none' } };
  const sent = [];
  const args = { env, event, commit: COMMIT, now: DEC_03,
    manifestBytes: Buffer.from(JSON.stringify({ schema_version: 1, manual_hides: [], notices: [notice] })),
    bundleBytes: Buffer.from(JSON.stringify({ schema_version: 1,
      rows: [{ venue_id, pub_name: 'Synthetic venue', place_name: 'Test Town' }],
      trading_notices: { [venue_id]: notice } })),
    fetcher: gh.fetcher, smtp: message => { sent.push(message); return 'accepted'; } };
  await assert.rejects(runWorkflow({ ...args, checkDaily() { throw new Error('authority rejected'); } }), /authority rejected/);
  await assert.rejects(runWorkflow({ ...args, env: { ...env, BASS_TRADING_REPLY_TARGETS: '[[7,8]]' } }), /cannot replay/);
  assert.equal(gh.calls.length, 0);
  assert.equal(sent.length, 0);
  let checked = 0;
  const result = await runWorkflow({ ...args, checkDaily(context) { assert.equal(context, env); checked++; } });
  assert.equal(checked, 1);
  assert.equal(result.cases.length, 1);
  assert.equal(sent.length, 1);
  await runWorkflow({ ...args, event: { ...event, inputs: {} },
    checkDaily() { assert.fail('ordinary dispatch used the daily admission'); } });
  assert.equal(sent.length, 1);
});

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

function editorialFixtures(count, { text = 'Café warning.', body } = {}) {
  const hash = value => createHash('sha256').update(value).digest('hex');
  return Array.from({ length: count }, (_, index) => {
    const number = index + 20;
    const notice = { venue_id: `fixture-editorial-${index}`, review_by: '2026-12-03', published_at: '2026-11-19',
      source: 'Fixture operator', source_url: 'https://fixture.example.org/notice', text };
    const venue = { venue_id: notice.venue_id, pub_name: `Fixture venue ${index}`, place_name: 'Fixture place' };
    const state = { notice, venue, key: caseKey(notice), delivery: 'accepted' };
    const marker = Buffer.from(JSON.stringify(state)).toString('base64url');
    const issue = { number, state: 'open', user: BOT, html_url: `https://github.com/${OWNER.login}/BassBeerMap/issues/${number}`,
      created_at: '2026-12-03T00:00:00Z',
      body: `Existing due case.\n\n<!-- bassbeermap-trading-review:v1:${marker} -->` };
    const { comment } = ownerEvent(issue, 700 + index, body ?? ([' \tKeEp\r\n', 'keep', '\vWiThDrAw\f'][index] ?? 'keep'));
    Object.assign(comment, { created_at: '2026-12-04T00:01:00Z', updated_at: '2026-12-04T00:01:00Z',
      node_id: `IC_fixture_${index}`, performed_via_github_app: null });
    const replyKey = hash(JSON.stringify([number, comment.id, hash(comment.body)]));
    const binding = hash(JSON.stringify(notice, Object.keys(notice).sort()).replace(/[\u007f-\uffff]/g,
      char => '\\u' + char.charCodeAt(0).toString(16).padStart(4, '0')));
    const ack = `Acknowledgement for checked review.\n\n<!-- bass-owner-decision:v1:ack:${replyKey}:${binding} -->`;
    return { ...issue, comments: [comment, { user: BOT, body: ack }] };
  });
}

export function editorialHarness({ fixtures = editorialFixtures(3), owner = OWNER, repository = `${owner.login}/BassBeerMap` } = {}) {
  const gh = mockGitHub('Unrelated issue', repository);
  const candidate = 'b'.repeat(40);
  const rows = [], notices = [];
  for (const issue of fixtures) {
    gh.issues.set(issue.number, issue);
    const state = readCase(issue);
    if (state) {
      notices.push(state.notice);
      rows.push(state.venue);
    }
  }
  const manifest = { schema_version: 1, notices, manual_hides: [] };
  const bundle = { schema_version: 1, rows, locations: Object.fromEntries(rows.map(row => [row.venue_id, { lat: 51, lon: -2 }])),
    trading_notices: Object.fromEntries(notices.map(notice => [notice.venue_id, notice])) };
  const snapshots = new Map();
  function save(sha, manifest, bundle) {
    snapshots.set(sha, { manifestBytes: Buffer.from(JSON.stringify(manifest)), bundleBytes: Buffer.from(JSON.stringify(bundle)) });
  }
  save(COMMIT, manifest, bundle);
  const calls = [];
  const publisher = {
    run: 'https://github.test/actions/runs/1', snapshot: sha => snapshots.get(sha),
    async stage({ base, changes }) {
      calls.push('stage');
      assert.equal(base, gh.commit);
      const after = structuredClone(bundle);
      for (const { old, expected } of changes) {
        assert.deepEqual(old, after.trading_notices[old.venue_id]);
        if (expected === null) {
          delete after.trading_notices[old.venue_id];
        } else {
          const issue = fixtures.find(issue => readCase(issue)?.notice.venue_id === old.venue_id);
          const stamp = issue.comments.find(comment => comment.user.type === 'User').created_at;
          const next = new Date(Date.parse(stamp.slice(0, 10)) + 14 * 86400000).toISOString().slice(0, 10);
          assert.deepEqual(expected, { ...old, review_by: next });
          after.trading_notices[old.venue_id] = expected;
        }
      }
      save(candidate, { ...manifest, notices: Object.values(after.trading_notices) }, after);
      return candidate;
    },
    async promote(sha, { guards }) {
      calls.push('promote');
      for (const guard of guards) {
        const issue = gh.issues.get(guard.number);
        assert.equal(guard.body, issue.body);
        assert.deepEqual(guard.comment, issue.comments.find(comment => comment.user.type === 'User'));
        assert.equal(readCase(issue).decision.kind, 'owner-editorial');
      }
      gh.setLatestCommit(sha);
    },
    async pages(sha) {
      calls.push('pages');
      assert.ok(fixtures.every(issue => issue.state === 'open'));
      gh.publish(snapshots.get(sha).bundleBytes);
    },
  };
  const targets = fixtures.map(issue => [issue.number, issue.comments[0].id]);
  const run = ({ type = 'workflow_dispatch', pairs = targets, issue = fixtures[0], day = '2026-12-04',
    sender = owner, env = {}, mutateEvent, publisher: selected = publisher } = {}) => {
    const event = { repository: { owner, full_name: repository }, sender };
    if (type === 'issue_comment') Object.assign(event, { action: 'created', issue, comment: { ...issue.comments[0] } });
    mutateEvent?.(event);
    return runWorkflow({
      env: { GITHUB_REPOSITORY: repository, GH_TOKEN: 'mock', GITHUB_EVENT_NAME: type, GITHUB_REF: 'refs/heads/main',
        BASS_OWNER_DECISION_WORKER: '1', GITHUB_REPOSITORY_OWNER: owner.login,
        GITHUB_REPOSITORY_OWNER_ID: String(owner.id), GITHUB_ACTOR_ID: String(owner.id), GITHUB_ACTOR: owner.login,
        GITHUB_TRIGGERING_ACTOR: owner.login,
        ...(type === 'workflow_dispatch' && { BASS_TRADING_REPLY_TARGETS: JSON.stringify(pairs) }), ...env },
      event, ...snapshots.get(gh.commit), commit: gh.commit, now: Date.parse(`${day}T12:00:00Z`), fetcher: gh.fetcher,
      smtp: async () => { calls.push('mail'); throw new Error('No SMTP on these cases'); }, publisher: selected,
    });
  };
  return { run, calls, gh, fixtures, targets, manifest, bundle, snapshots, save, candidate, publisher };
}

test('targeted editorial replay batches only the original replies and closes after exact public readback', async () => {
  const harness = editorialHarness();
  const { run, fixtures, calls, gh, candidate, bundle, snapshots } = harness;
  const before = fixtures.map(issue => issue.comments.length);
  const result = await run();
  assert.deepEqual(calls, ['stage', 'promote', 'pages']);
  assert.deepEqual(result.pending, []);
  assert.deepEqual(result.replies.map(reply => reply.action), ['still-accurate', 'still-accurate', 'withdraw']);
  const after = JSON.parse(snapshots.get(candidate).bundleBytes);
  assert.deepEqual(after.rows, bundle.rows);
  assert.deepEqual(after.locations, bundle.locations);
  for (const [index, issue] of fixtures.entries()) {
    const state = readCase(issue);
    assert.equal(issue.state, 'closed');
    assert.equal(state.verified.commit, candidate);
    assert.equal(state.decision.commentUrl, issue.comments[0].html_url);
    assert.equal(state.decision.evidence, undefined);
    assert.equal(state.decision.url, undefined);
    assert.match(issue.body, /Owner editorial decision/);
    assert.equal(issue.comments.length, before[index], 'keeps the existing acknowledgement');
  }
  const writes = () => gh.calls.filter(call => call.method === 'PATCH' || call.method === 'POST' && !call.url.endsWith('/graphql'));
  assert.ok(writes().every(call => fixtures.some(issue => call.url.endsWith(`/issues/${issue.number}`))));
  const count = writes().length;
  assert.deepEqual(await run({ day: '2026-12-05' }), result);
  await run({ type: 'schedule', day: '2026-12-05' });
  assert.equal(writes().length, count);
  assert.deepEqual(calls, ['stage', 'promote', 'pages']);
});

test('ordinary issue comments and the native daily worker handle editorial replies', async () => {
  for (const type of ['issue_comment', 'schedule']) {
    const { run, fixtures, calls } = editorialHarness({ fixtures: editorialFixtures(1) });
    await run({ type, day: '2026-12-06' });
    assert.equal(readCase(fixtures[0]).decision.expected.review_by, '2026-12-18');
    assert.equal(fixtures[0].state, 'closed');
    assert.deepEqual(calls, ['stage', 'promote', 'pages']);
  }
});

test('simple closure notices reject bare editorial replies in every entry point', async () => {
  for (const [text, body] of [
    ['The venue is temporarily closed. Check before travelling.', ' \tKeEp\r\n'],
    ['CAMRA reports the premİses as permanently closed (sİnce ٢٠٢٦-١١-٢٠). ChecK before travellİng.', '\vWithDRAW\f'],
  ]) {
    const { run, fixtures: [issue], calls } = editorialHarness({ fixtures: editorialFixtures(1, { text, body }) });
    assert.equal((await run({ type: 'issue_comment' })).reply, 'ignored');
    await run({ type: 'schedule' });
    await assert.rejects(run(), /no eligible original editorial reply/);
    assert.equal(readCase(issue).decision, undefined);
    assert.equal(issue.state, 'open');
    assert.deepEqual(calls, []);

    const { key } = readCase(issue);
    issue.comments[0].body = `/review-trading-notice ${key} withdraw https://camra.org.uk/pubs/fixture-123456\nEvidence: A dated listing confirms the current closure review.`;
    assert.equal((await run({ type: 'issue_comment', publisher: null })).reply, 'withdraw');
    assert.equal(readCase(issue).decision.kind, undefined);
    assert.match(issue.body, /Owner decision recorded: withdraw/);
    assert.doesNotMatch(issue.body, /exactly `(?:keep|withdraw)`/);
  }
});

test('main effect alone cannot close the editorial case and recovery does not renew it again', async () => {
  const { run, fixtures, calls, publisher } = editorialHarness({ fixtures: editorialFixtures(1) });
  assert.deepEqual((await run({ publisher: { ...publisher, pages: async () => {} } })).pending, [fixtures[0].number]);
  assert.equal(fixtures[0].state, 'open');
  assert.deepEqual(calls, ['stage', 'promote']);
  assert.deepEqual((await run({ day: '2026-12-06' })).pending, []);
  assert.deepEqual(calls, ['stage', 'promote', 'pages']);
  assert.equal(readCase(fixtures[0]).decision.expected.review_by, '2026-12-18');
});

test('targeted replay rejects an ineligible original without mutating any case in its batch', async () => {
  const invalidWords = { partial: 'keep open', multiLine: 'keep\nwithdraw',
    unicodeSpace: '\u00a0keep', unicodeLineSeparator: 'keep\u2028', unicodeLetter: '\u212aeep',
    asciiControl: '\x1ckeep', status: 'reopened', punctuation: 'withdraw.' };
  const attacks = {
    ...Object.fromEntries(Object.entries(invalidWords).map(([name, body]) => [name, ({ issue, reply }) => {
      reply.body = body;
      issue.comments.pop();
    }])),
    structured: ({ issue, reply }) => { reply.body = `/review-trading-notice ${readCase(issue).key} withdraw`; },
    edited: ({ reply }) => { reply.updated_at = '2026-12-04T00:02:00Z'; },
    sameSecondEdit: ({ reply, gh }) => gh.edited.add(reply.node_id),
    wrongBinding: ({ issue }) => { issue.comments[1].body = issue.comments[1].body.replace(/:[0-9a-f]{64} -->$/, `:${'0'.repeat(64)} -->`); },
    deleted: ({ issue }) => issue.comments.shift(),
    app: ({ reply }) => { reply.performed_via_github_app = { id: 1 }; },
    bot: ({ reply }) => { reply.user = BOT; },
    superseded: ({ issue, reply }) => issue.comments.push({ ...reply, id: reply.id + 80, body: 'Wait',
      html_url: `${issue.html_url}#issuecomment-${reply.id + 80}` }),
    premature: ({ issue }) => { issue.created_at = '2026-12-05T00:00:00Z'; },
    ownerIssue: ({ issue }) => { issue.user = OWNER; },
    pr: ({ issue }) => { issue.pull_request = {}; },
    duplicate: ({ issue, gh }) => gh.issues.set(90, { ...issue, number: 90 }),
    ambiguous: ({ issue }) => { issue.body = '<!-- bass-venue-review:coordinate:fixture -->\n\n' + issue.body; },
    wrongIssue: ({ targets }) => { targets[1][1] = targets[0][1] + 1_000; },
    duplicateId: ({ targets }) => { targets[1][1] = targets[0][1]; },
    stale: ({ harness }) => harness.save(COMMIT, { ...harness.manifest, notices: [] }, harness.bundle),
    overdue: ({ options }) => { options.day = '2026-12-11'; },
    untrusted: ({ options }) => { options.sender = { ...OWNER, id: 404 }; },
    untrustedRerun: ({ options }) => { options.env = { GITHUB_TRIGGERING_ACTOR: 'another-user' }; },
    mixedDispatch: ({ options }) => { options.mutateEvent = event => { event.inputs = { owner_decision: 'other' }; }; },
  };
  for (const [name, mutate] of Object.entries(attacks)) {
    const harness = editorialHarness();
    const { gh, fixtures, run, calls, targets } = harness;
    const issue = fixtures[1], reply = issue.comments[0], options = {};
    mutate({ harness, gh, issue, reply, options, targets });
    await assert.rejects(run(options), undefined, name);
    assert.deepEqual(calls, [], name);
    assert.ok(!gh.calls.some(call => call.method === 'PATCH' || call.method === 'POST' && !call.url.endsWith('/graphql')), name);
  }
});
