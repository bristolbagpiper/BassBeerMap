"""Identity and date binding for the standalone daily pin review."""

from datetime import date, time, timezone
import re

from bass_maps_cases import APP_ACTOR, APP_LOGIN, REPO


WORKFLOW_ID = 453941745
WORKFLOW_NAME = 'Maps pin review'
WORKFLOW_PATH = '.github/workflows/bass-pin-review.yml'
DAILY_TITLE = 'Maps pin review · daily '
START = time(8, 31)
END = time(23)


def app_actor(actor):
    return isinstance(actor, dict) and (actor.get('id'), actor.get('login'), actor.get('type')) == (
        APP_ACTOR, APP_LOGIN, 'Bot')


def daily_slot(local):
    """Use the present slot only, with the same date as the review's UTC progress."""
    if START <= local.time() < END and local.date() == local.astimezone(timezone.utc).date():
        return local.date().isoformat()
    return None


def title_day(title):
    if isinstance(title, str) and title.startswith(DAILY_TITLE):
        day = title[len(DAILY_TITLE):]
        if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', day):
            try:
                return date.fromisoformat(day).isoformat()
            except ValueError:
                pass
    return None


def daily_run(run, day=None):
    slot = title_day(run.get('display_title'))
    return (slot is not None and (day is None or day == slot)
            and run.get('workflow_id') == WORKFLOW_ID and run.get('head_branch') == 'main'
            and run.get('path') in (WORKFLOW_PATH, WORKFLOW_PATH + '@refs/heads/main')
            and run.get('event') == 'workflow_dispatch' and run.get('run_attempt') == 1
            and app_actor(run.get('actor')) and app_actor(run.get('triggering_actor')))
