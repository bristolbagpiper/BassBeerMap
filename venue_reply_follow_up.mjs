// Coordinate and held-postcode replies stay with the existing evidence and approval route.
const VENUE_CASE = /^<!-- bass-venue-review:(coordinate|pdf-postcode):v-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12} -->$/gm;
const EVIDENCE_ONLY_CASE = /<!-- bass-venue-review:pdf-(?:identity|duplicate):/;
const LEGACY_QUEUE = '<!-- bassbeermap-notification-state:';

const ownerUser = (user, owner) => Number.isSafeInteger(owner?.id) && owner.id > 0 &&
  user?.type === 'User' && user.id === owner.id && user.login === owner.login;
const utcDay = timestamp => new Date(timestamp).toISOString().slice(0, 10);
const dueDay = day => utcDay(Date.parse(day) + 7 * 86400000);

function venueMarker(issue, owner, bot) {
  if (issue.pull_request || issue.state !== 'open' || !(bot(issue.user) || ownerUser(issue.user, owner))) return;
  const body = issue.body ?? '';
  const markers = [...body.matchAll(VENUE_CASE)];
  const trading = body.includes('<!-- bassbeermap-trading-review:');
  if (markers.length === 1 && !trading && !body.includes(LEGACY_QUEUE) && !EVIDENCE_ONLY_CASE.test(body)) return markers[0][0];
}

function ownerComments(issue, comments, owner) {
  return comments.filter(comment => ownerUser(comment.user, owner) && Number.isSafeInteger(comment.id) &&
    comment.id > 0 && comment.html_url === `${issue.html_url}#issuecomment-${comment.id}` &&
    Number.isFinite(Date.parse(comment.created_at)) && typeof comment.body === 'string')
    .sort((left, right) => left.id - right.id);
}

async function venueReplies({ github, issue, owner, today, bot, eventComment, issues }) {
  const marker = venueMarker(issue, owner, bot);
  if (!marker) return;
  // The separate venue workflow owns approval, so this path only posts receipts or follow-up.
  const siblings = (issues ?? await github.issues()).filter(other => venueMarker(other, owner, bot) === marker);
  if (siblings.length !== 1 || siblings[0].number !== issue.number) return;
  const comments = await github.comments(issue.number);
  const replies = ownerComments(issue, comments, owner);
  if (eventComment && !replies.some(c => c.id === eventComment.id && c.body === eventComment.body &&
      c.created_at === c.updated_at)) return;
  const latest = replies.at(-1);
  if (!latest) return;
  const command = latest.body.trim();
  const manual = /^\/review-venue \S+ (?:hold |postcode )/.test(command);
  const structured = /^\/(?:verify-location|review-venue)(?:\s|$)/.test(command);
  const coordinate = marker.startsWith('<!-- bass-venue-review:coordinate:');
  const next = coordinate
    ? 'Check the named premises, full address and exact map point. Use the evidence-bound command in this case when it applies, or record the independent sources needed for a staged pin review.'
    : 'Confirm the full postcode and address for the same premises against a named postal-address source. Use the postcode command in this case and follow its staged review or source-correction instructions.';
  const deadline = dueDay(utcDay(latest.created_at));
  const recorded = `<!-- bass-venue-response:${latest.id}:recorded -->`;
  const has = key => comments.some(comment => bot(comment.user) && comment.body?.split('\n').includes(key));
  const acknowledgement = `<!-- bass-venue-follow-up:${latest.id}:ack -->`;
  const overdue = `<!-- bass-venue-follow-up:${latest.id}:overdue -->`;
  const isOverdue = today >= deadline && !has(overdue);
  if (structured && has(`<!-- bass-venue-response:${latest.id}:published -->`)) return;
  // A reply recovered after the deadline gets one combined acknowledgement and escalation.
  if (!isOverdue && (structured || has(acknowledgement) || has(overdue))) return;
  let state = 'The owner reply needs manual follow-through. A checked venue decision is required before publication.';
  if (manual && has(recorded)) state = 'The recorded decision still needs manual follow-through.';
  else if (structured) state = 'This command has no verified publication receipt. Check its run and the case evidence.';
  await github.comment(issue.number, [
    isOverdue ? `**Manual evidence follow-up overdue since ${deadline} UTC.**` : `**Awaiting manual evidence by ${deadline} UTC.**`,
    `${state} [Owner reply](${latest.html_url}).`, next,
    isOverdue ? `${acknowledgement}\n${overdue}` : acknowledgement,
  ].join('\n\n'));
  return isOverdue ? 'overdue' : 'manual-evidence';
}

export { dueDay, ownerComments, ownerUser, utcDay, venueMarker, venueReplies };
