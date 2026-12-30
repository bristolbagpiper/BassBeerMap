"""Identify the App-only daily Trading notice review dispatch."""

from datetime import date, datetime, timezone
import re

from windows_directory_clock import (ACTOR, LOGIN, REPOSITORY, TRADING_FILE, TRADING_NAME as NAME,
                                     TRADING_TITLE as TITLE, TRADING_WORKFLOW_ID as WORKFLOW_ID,
                                     Actions, actor, need, positive, timestamp)

MAIN = 'refs/heads/main'
PATH = '.github/workflows/' + TRADING_FILE
EMPTY_INPUTS = {'owner_decision', 'maps_issue', 'maps_reconcile', 'maps_overlap', 'maps_reply_comment',
                'replay_replies', 'issue_number'}
DEFAULT_INPUTS = {'replay_kind', 'delivery_resolution'}


def slot_date(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise ValueError('invalid_trading_daily_slot')
    return date.fromisoformat(value)


def daily_intake(env, event, *, now=None):
    """Return the daily date only for the original, isolated App dispatch."""
    inputs = event.get('inputs') or {}
    slot = inputs.get('daily_slot')
    if slot in (None, ''):
        return None
    day = slot_date(slot)
    now = datetime.now(timezone.utc) if now is None else now
    repository = event.get('repository') or {}
    if not (day == now.astimezone(timezone.utc).date()
            and env.get('GITHUB_ACTIONS') == 'true' and env.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and env.get('GITHUB_REF') == MAIN and env.get('GITHUB_REF_PROTECTED') == 'true'
            and env.get('GITHUB_REPOSITORY') == repository.get('full_name') == REPOSITORY
            and repository.get('default_branch') == 'main' and event.get('ref') in ('main', MAIN)
            and env.get('GITHUB_WORKFLOW_REF') == f'{REPOSITORY}/{PATH}@{MAIN}'
            and env.get('GITHUB_ACTOR_ID') == str(ACTOR) and actor(event.get('sender'))
            and env.get('GITHUB_ACTOR') == env.get('GITHUB_TRIGGERING_ACTOR') == LOGIN
            and env.get('GITHUB_RUN_ATTEMPT') == '1'
            and not (inputs.keys() - EMPTY_INPUTS - DEFAULT_INPUTS - {'daily_slot'})
            and all(inputs.get(key) in (None, '') for key in EMPTY_INPUTS)
            and all(inputs.get(key) in (None, '', 'none') for key in DEFAULT_INPUTS)):
        raise ValueError('unauthorized_trading_daily_dispatch')
    return day


def admit(env, event):
    """Read back the original Actions run and reject competing daily work."""
    from zoneinfo import ZoneInfo

    day = daily_intake(env, event)
    run_id = int(env['GITHUB_RUN_ID'])
    need(day is not None and run_id > 0, 'trading_daily_run_required')
    api = Actions('trading', token=env['GH_TOKEN'], zone=ZoneInfo('Europe/London'))
    run = api.get(f'/actions/runs/{run_id}')
    title = TITLE + day.isoformat()
    need(positive(run.get('id')) and run['id'] == run_id
         and positive(run.get('workflow_id')) and run['workflow_id'] == WORKFLOW_ID
         and positive(run.get('run_attempt')) and run['run_attempt'] == 1
         and run['event'] == 'workflow_dispatch' and run['head_branch'] == 'main'
         and run['path'] in (PATH, PATH + '@' + MAIN) and run['name'] in (NAME, title)
         and run['head_sha'] == env['GITHUB_SHA'] and run['status'] == 'in_progress'
         and positive(event['repository'].get('id'))
         and all(run[key]['full_name'] == REPOSITORY and run[key]['id'] == event['repository']['id']
                 for key in ('repository', 'head_repository'))
         and all(actor(run[key]) for key in ('actor', 'triggering_actor'))
         and run['display_title'] == title
         and timestamp(run['created_at']).astimezone(timezone.utc).date() == day,
         'unexpected_trading_daily_run')
    need(not api.duplicates(day, exclude=run_id) and not api.legacy(day), 'competing_trading_daily_run')


if __name__ == '__main__':
    import json
    import os
    from pathlib import Path
    import sys

    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())
    if sys.argv[1:] == ['admit']:
        admit(os.environ, event)
    elif sys.argv[1:] == ['check']:
        if daily_intake(os.environ, event) is None:
            raise SystemExit('A trading daily dispatch is required')
    else:
        raise SystemExit('Use admit or check')
