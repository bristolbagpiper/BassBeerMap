import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { ReviewRun } from '../trading_notice_review.mjs';

const { template, bundle, venue, comments: replies, publishedNotice } = JSON.parse(readFileSync(0, 'utf8'));
const old = bundle.trading_notices[venue];
const owner = replies[0].user;
let issue, comments = [], unedited = true;
const github = {
  assertMain: async commit => assert.equal(commit, 'a'.repeat(40)),
  issues: async () => issue ? [structuredClone(issue)] : [],
  get: async () => structuredClone(issue),
  create: async fields => (issue = { ...template, ...fields }),
  update: async (_, fields) => Object.assign(issue, fields),
  comments: async () => structuredClone(comments),
  getComment: async id => structuredClone(comments.find(comment => comment.id === id)),
  unedited: async () => unedited,
};

function run(notice, isPublic = true) {
  const notices = notice ? [notice] : [];
  const trading_notices = Object.fromEntries(notices.map(record => [record.venue_id, record]));
  return new ReviewRun({ github, source: { schema_version: 1, notices, manual_hides: [] },
    bundle: { ...bundle, schema_version: 1, trading_notices }, today: '2026-12-12', commit: 'a'.repeat(40),
    send: async () => 'accepted', publicBundleMatches: async () => isPublic, ownerDecisionWorker: true });
}

const snapshot = () => structuredClone({ issue: { ...issue, comments: comments.length }, comments });
const states = {};
await run(old).scan({ owner });
states.open = snapshot();
comments = replies;
await run(old).scan({ owner });
states.pending = snapshot();

unedited = false;
await run(old).scan({ owner });
states.held = snapshot();
unedited = true;
const staleNotice = { ...old, text: 'A different notice.', review_by: '2026-12-31' };
await run(staleNotice).scan({ owner });
states.stale = { ...snapshot(), notice: staleNotice };

issue = structuredClone(states.pending.issue);
await run(publishedNotice, false).scan({ owner });
states.readback = snapshot();

const targets = [[issue.number, replies[0].id]];
const publisher = { stage: () => assert.fail('The effect is already on main') };
const completed = await run(publishedNotice).replayReplies({ targets, owner, publisher });
assert.equal(completed.replies.length, 1);
states.closed = snapshot();
assert.deepEqual(await run(publishedNotice).replayReplies({ targets, owner, publisher }), completed);
states.replay = snapshot();

process.stdout.write(JSON.stringify(states));
