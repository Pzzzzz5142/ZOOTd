"""Explicit zero-battle navigation; persist plans and evidence only under var/."""
from __future__ import annotations

import argparse
import json
import time
import uuid
from pathlib import Path

from .copilot_core import callbacks_are_fresh, device_statistics, navigation_complete
from .copilot_capability import proxy_check_outcome
from .copilot_navigation import navigation_tasks, zero_result_recovery_tasks, install_navigation_resources
from .copilot_run import command, device, device_lock, execute
from .navigation_catalog import load_navigation
from .prts import PrtsError
from .proxy import isolated_proxy_resource
from .runtime_receipt import validate_runtime_receipt
from .util import atomic_write_json


def execute_navigation(root, run, address, route, *, check_proxy=False):
    """Caller owns the device session and lock. This worker cannot start a fight."""
    code = route['code']
    route = dict(route, navigation_only=True, recover_zero_result=True, check_saved_proxy=check_proxy)
    atomic_write_json(run / 'navigation.json', route, mode=0o600)
    tasks = navigation_tasks(route)
    tasks.update(zero_result_recovery_tasks())
    tasks.update(isolated_proxy_resource())
    atomic_write_json(run / 'navigation/resource/tasks/tasks.json', tasks, mode=0o600)
    install_navigation_resources(run / 'navigation/resource')
    start = time.monotonic_ns()
    status = execute(root, run, address)
    end = time.monotonic_ns()
    audit = {'exit_code': status, 'status': 'failed', 'category': 'navigation_failure'}
    worker = json.loads((run / 'worker-result.json').read_bytes())
    events = [json.loads(line) for line in (run / 'callbacks.jsonl').read_text().splitlines()]
    if (worker.get('run_id') != run.name or worker.get('exit_code') != status
            or not callbacks_are_fresh(events, run_id=run.name, started_ns=start, finished_ns=end)):
        return audit
    # AsstDestroy emits a final empty Destroyed callback after the task list.
    if events[-1]['message'] == 5 and events[-1]['details'] == {}:
        events.pop()
    phase = worker.get('phase')
    if phase in ('stage_locked', 'stage_not_found_on_map'):
        return dict(audit, category=phase)
    boundary = worker.get('navigation_events') if check_proxy else len(events)
    if type(boundary) is not int or not 0 < boundary <= len(events):
        return audit
    navigation = events[:boundary]
    terminal = next((e for e in reversed(navigation) if e['message'] == 3), None)
    if not terminal:
        return audit
    device_id = terminal['details'].get('uuid')
    if (not all(device_statistics(e['message'], e['details'], device_id)
                for e in navigation if e['sequence'] > terminal['sequence'])
            or not navigation_complete(navigation, code, route=route)):
        return audit
    if check_proxy:
        tail = events[boundary:]
        if phase not in ('proxy_complete', 'proxy_check'):
            return audit
        outcome = proxy_check_outcome(tail, device_id)
        if outcome != 'ready':
            return dict(audit, category=outcome)
        if status != 0 or phase != 'proxy_complete':
            return audit
        proof = 'fresh_detail_and_saved_proxy'
    elif status == 0 and phase == 'navigation_complete':
        proof = 'fresh_detail_ocr_completed_custom_chain'
    else:
        return audit
    return {'exit_code': status, 'status': 'success', 'evidence_type': proof}


def navigate(root, stage, *, plan_only=False, refresh=False, check_proxy=False):
    run = root / 'var/state/navigation' / (time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:12])
    run.mkdir(parents=True, mode=0o700)
    audit = {'status': 'failed', 'requested_stage': stage, 'run_dir': str(run),
             'consumes_sanity': False}
    started = time.monotonic()
    try:
        with device_lock(root):
            catalog = load_navigation(root, refresh=refresh)
            route = catalog.route(stage)
            route['navigation_only'] = True
            route['recover_zero_result'] = True
            audit.update(navigation=route, sources=catalog.evidence)
            atomic_write_json(run / 'navigation.json', route, mode=0o600)
            if plan_only:
                audit['status'] = 'planned'
                return audit
            if command(['git', '-C', str(root), 'status', '--porcelain']).strip():
                raise PrtsError('dirty_worktree', 'Navigation requires a committed, clean checkout.')
            audit['git_head'] = command(['git', '-C', str(root), 'rev-parse', 'HEAD']).strip()
            audit['runtime'] = validate_runtime_receipt(root)
            with device(root, run) as address:
                audit.update(execute_navigation(root, run, address, route, check_proxy=check_proxy))
    except PrtsError as exc:
        audit.update(category=exc.category, error=str(exc))
    except (Exception, KeyboardInterrupt) as exc:
        audit['error'] = type(exc).__name__
    finally:
        audit['elapsed_seconds'] = round(time.monotonic() - started, 3)
        vision = run / 'map-vision-1/result.json'
        if vision.exists():
            audit['map_search'] = json.loads(vision.read_text())
        elif audit['status'] == 'success':
            audit['map_search'] = {'branch': 'maa_task_graph'}
        atomic_write_json(run / 'result.json', audit, mode=0o600)
    return audit


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root', type=Path, required=True)
    parser.add_argument('stage')
    parser.add_argument('--plan', action='store_true', help='Resolve data only, without starting the game')
    parser.add_argument('--refresh', action='store_true', help='Refresh the game data snapshot immediately')
    parser.add_argument('--check-proxy', action='store_true', help='Also check the saved proxy on the confirmed panel')
    args = parser.parse_args(argv)
    result = navigate(args.project_root.resolve(), args.stage, plan_only=args.plan,
                      refresh=args.refresh, check_proxy=args.check_proxy)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['status'] in ('success', 'planned') else 1


if __name__ == '__main__':
    raise SystemExit(main())
