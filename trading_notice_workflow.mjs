import { execFileSync, spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
import { ReviewRun, utcDay } from './trading_notice_review.mjs';
import { ownerUser } from './venue_reply_follow_up.mjs';

const PUBLIC_BUNDLE = 'https://bassbeermap.com/directory-release.json';

function githubApi(repository, token, fetcher) {
  if (!/^[\w.-]+\/[\w.-]+$/.test(repository ?? '') || !token) throw new Error('GitHub repository and workflow token are required.');
  const base = `https://api.github.com/repos/${repository}`;
  async function request(path, method = 'GET', body, allowMissing = false) {
    const response = await fetcher(path === '/graphql' ? 'https://api.github.com/graphql' : base + path, {
      method,
      headers: {
        Accept: 'application/vnd.github+json', Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json', 'X-GitHub-Api-Version': '2022-11-28',
        'Cache-Control': 'no-cache',
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      redirect: 'error', signal: AbortSignal.timeout(20000),
    });
    if (allowMissing && response.status === 404) return null;
    if (!response.ok) throw new Error(`GitHub ${method} ${path} returned HTTP ${response.status}.`);
    return response.json();
  }
  async function collect(path) {
    const all = [];
    for (let page = 1; page <= 100; page++) {
      const items = await request(`${path}${path.includes('?') ? '&' : '?'}per_page=100&page=${page}`);
      if (!Array.isArray(items)) throw new Error('GitHub returned an invalid collection.');
      all.push(...items);
      if (items.length < 100) return all;
    }
    throw new Error('Trading review issue pagination exceeded its bound.');
  }
  return {
    async assertMain(commit) {
      const { sha } = await request('/commits/main');
      if (sha !== commit) throw new Error('Production main advanced. Rerun against the current notice manifest.');
    },
    issues: () => collect('/issues?state=all&sort=created&direction=asc'),
    get: issue => request(`/issues/${issue}`),
    create: fields => request('/issues', 'POST', fields),
    update: (issue, fields) => request(`/issues/${issue}`, 'PATCH', fields),
    comments: issue => collect(`/issues/${issue}/comments`),
    getComment: id => request(`/issues/comments/${id}`, 'GET', undefined, true),
    comment: (issue, body) => request(`/issues/${issue}/comments`, 'POST', { body }),
    async unedited(comment) {
      if (!/^[a-zA-Z0-9_+=/-]{1,160}$/.test(comment.node_id ?? '')) return false;
      const result = await request('/graphql', 'POST', {
        variables: { id: comment.node_id },
        query: 'query($id: ID!) { node(id: $id) { ... on IssueComment { id url body createdAt updatedAt lastEditedAt } } }',
      });
      if (result.errors) throw new Error('GitHub comment edit metadata is unavailable.');
      const node = result.data?.node;
      return node?.id === comment.node_id && node.url === comment.html_url && node.body === comment.body &&
        node.createdAt === comment.created_at && node.updatedAt === comment.updated_at && node.lastEditedAt === null;
    },
  };
}

function replyTargets(env, event, owner) {
  if (env.GITHUB_EVENT_NAME !== 'workflow_dispatch' || env.GITHUB_REF !== 'refs/heads/main' ||
      env.BASS_OWNER_DECISION_WORKER !== '1' || event.repository?.full_name !== env.GITHUB_REPOSITORY ||
      !ownerUser(event.sender, owner) || env.GITHUB_ACTOR !== owner.login ||
      env.GITHUB_TRIGGERING_ACTOR !== owner.login ||
      env.GITHUB_ACTOR_ID !== String(owner.id) || env.GITHUB_REPOSITORY_OWNER_ID !== String(owner.id) ||
      env.GITHUB_REPOSITORY_OWNER !== owner.login || env.GITHUB_REPOSITORY.split('/')[0] !== owner.login ||
      ['owner_decision', 'issue_number', 'maps_issue', 'maps_reply_comment', 'maps_reconcile'].some(key => event.inputs?.[key]) ||
      (event.inputs?.delivery_resolution && event.inputs.delivery_resolution !== 'none')) {
    throw new Error('Targeted trading replies require a dedicated repository owner dispatch on main.');
  }
  const targets = JSON.parse(env.BASS_TRADING_REPLY_TARGETS);
  if (!Array.isArray(targets) || targets.length === 0 ||
      targets.some(pair => !Array.isArray(pair) || pair.length !== 2 ||
        pair.some(value => !Number.isSafeInteger(value) || value <= 0)) ||
      new Set(targets.map(([number]) => number)).size !== targets.length ||
      new Set(targets.map(([, id]) => id)).size !== targets.length) {
    throw new Error('Provide a nonempty list of unique trading issue and original comment ID pairs.');
  }
  return targets;
}

function sendUsingSmtp(message) {
  const result = spawnSync('python', ['send_trading_notice_email.py'], {
    input: JSON.stringify(message), encoding: 'utf8', timeout: 105000,
  });
  if (result.error?.code === 'ENOENT') return 'failed_pre_send';
  if (result.status !== 0) return 'uncertain';
  return result.stdout.trim();
}

function processPublisher(env) {
  if (!/^[0-9]+$/.test(env.GITHUB_RUN_ID)) throw new Error('A trusted Actions run is required.');
  function python(args, { input, extraEnv, timeout } = {}) {
    return execFileSync('python', args, { encoding: 'utf8', input, env: { ...env, ...extraEnv }, timeout,
      stdio: ['pipe', 'pipe', 'inherit'] }).trim();
  }
  return {
    run: `https://github.com/${env.GITHUB_REPOSITORY}/actions/runs/${env.GITHUB_RUN_ID}`,
    stage: plan => python(['trading_notice_candidate.py', 'stage'], { input: JSON.stringify(plan), timeout: 60000 }),
    promote: (candidate, { guards }) => console.log(python(['trading_notice_candidate.py', 'promote'], {
      input: JSON.stringify({ candidate, guards }), timeout: 22 * 60000,
    })),
    pages: commit => console.log(python(['request_pages_release.py'], {
      extraEnv: { EXPECTED_PAGES_COMMIT: commit }, timeout: 12 * 60000,
    })),
    snapshot: commit => ({ manifestBytes: gitFile(commit, 'trading-notices.json'), bundleBytes: gitFile(commit, 'directory-release.json') }),
  };
}

function gitFile(commit, path) {
  return execFileSync('git', ['show', `${commit}:${path}`], { maxBuffer: 24 * 1024 * 1024 });
}

function checkDailyDispatch(env) {
  execFileSync('python', ['-B', 'trading_review_clock.py', 'check'], {
    env, timeout: 15000, stdio: ['ignore', 'ignore', 'inherit'],
  });
}

async function runWorkflow({ env, event, manifestBytes, bundleBytes, commit,
  now = Date.now(), fetcher = fetch, smtp = sendUsingSmtp, publisher, checkDaily = checkDailyDispatch }) {
  if (!/^[a-f0-9]{40}$/.test(commit)) throw new Error('An exact production commit is required.');
  if (event.inputs?.daily_slot != null && event.inputs.daily_slot !== '') {
    if (env.BASS_TRADING_REPLY_TARGETS) throw new Error('Daily trading review cannot replay specific replies.');
    checkDaily(env);
  }
  const github = githubApi(env.GITHUB_REPOSITORY, env.GH_TOKEN, fetcher);
  async function checkPublicBundle(expectedBytes) {
    try {
      const response = await fetcher(PUBLIC_BUNDLE, {
        headers: { 'Cache-Control': 'no-cache' }, redirect: 'error', signal: AbortSignal.timeout(20000),
      });
      return response.ok && Buffer.from(await response.arrayBuffer()).equals(expectedBytes);
    } catch {
      return false;
    }
  }
  function review(commit, manifestBytes, bundleBytes) {
    let publicReadback;
    return new ReviewRun({ github, source: JSON.parse(manifestBytes), bundle: JSON.parse(bundleBytes),
      today: utcDay(now), commit, send: smtp, publicBundleMatches: () => publicReadback ??= checkPublicBundle(bundleBytes),
      ownerDecisionWorker: env.BASS_OWNER_DECISION_WORKER === '1' });
  }
  if (publisher) {
    publisher = { ...publisher,
      release: sha => {
        const snapshot = publisher.snapshot(sha);
        return review(sha, snapshot.manifestBytes, snapshot.bundleBytes);
      },
      readback: sha => {
        const { bundleBytes } = publisher.snapshot(sha);
        let result;
        return () => result ??= checkPublicBundle(bundleBytes);
      },
    };
  }
  const run = review(commit, manifestBytes, bundleBytes);
  const owner = event.repository?.owner;
  if (event.repository?.full_name && event.repository.full_name !== env.GITHUB_REPOSITORY) throw new Error('Repository event mismatch.');
  if (env.GITHUB_REPOSITORY_OWNER_ID && (String(owner?.id) !== env.GITHUB_REPOSITORY_OWNER_ID ||
      owner.login !== env.GITHUB_REPOSITORY_OWNER)) throw new Error('Repository owner context mismatch.');
  if (env.BASS_TRADING_REPLY_TARGETS) {
    return run.replayReplies({ targets: replyTargets(env, event, owner), owner, publisher });
  }
  if (env.GITHUB_EVENT_NAME === 'issue_comment') return { reply: await run.reply({ event, owner, publisher }) };
  if (!['schedule', 'workflow_dispatch'].includes(env.GITHUB_EVENT_NAME) || env.GITHUB_REF !== 'refs/heads/main') {
    throw new Error('Scan requires the main-branch schedule or dispatch.');
  }
  const action = event.inputs?.delivery_resolution;
  let resolution;
  if (action && action !== 'none') {
    const issue = Number(event.inputs.issue_number);
    if (!owner?.id || owner.login !== env.GITHUB_ACTOR || owner.id !== event.sender?.id ||
        !Number.isSafeInteger(issue) || issue <= 0) throw new Error('Delivery resolution requires the repository owner and a case issue number.');
    resolution = { action, issue };
  }
  return run.scan({ resolution, owner, publisher });
}

if (typeof process !== 'undefined' && process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const env = process.env;
  const event = JSON.parse(readFileSync(env.GITHUB_EVENT_PATH));
  const result = await runWorkflow({ env, event, manifestBytes: readFileSync('trading-notices.json'),
    bundleBytes: readFileSync('directory-release.json'), commit: execFileSync('git', ['rev-parse', 'HEAD'], { encoding: 'utf8' }).trim(),
    publisher: processPublisher(env) });
  console.log(JSON.stringify(result));
  if (result.deliveryFailures?.length || result.pending?.length) process.exitCode = 1;
}

export { runWorkflow };
