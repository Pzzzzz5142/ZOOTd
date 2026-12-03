"""Select an installed route and check saved proxy in the launcher's owned session."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .copilot_navigation import detail_title_task
from .navigation_catalog import load_navigation, native_navigation_stages, title_text
from .prts import PrtsError
from .util import atomic_write_json


def discover_routes(root, activities, efficiencies, now, *, offline):
    """Only consult the game catalog for current material candidates missing a native task."""
    native = native_navigation_stages(root)
    missing = [(act, s) for act in activities if act.start <= now < act.end
               for s in act.stages if s.code not in native and s.code in efficiencies]
    custom = {}
    evidence = {'catalog': 'not-needed'}
    if missing:
        try:
            catalog = load_navigation(root, offline=offline, now=now.timestamp(), native_stages=native)
        except (OSError, ValueError, KeyError, TypeError, PrtsError) as exc:
            # Optional discovery cannot authorize a route or displace native tasks.
            return native, custom, {'catalog': 'unavailable', 'reason': str(exc)}
        evidence = {'catalog': 'available', **catalog.evidence}
        for act, stage in missing:
            stage_id = efficiencies[stage.code].stage_id
            route = catalog.routes.get(stage_id)
            if (route and route['provider'] == 'custom' and route['kind'] == 'activity'
                    and route['available'] and route['code'] == stage.code
                    and title_text(route['activity']) == title_text(act.name)
                    and route['activity_labels'] and route['zone_names']):
                custom[act.instance_id, stage.code] = stage_id
    return native, custom, evidence


def fight_panel_tasks(code):
    """Keep named Fight bound to the already selected detail and enabled proxy.

    Native Fight enters StageBegin and then tries LastBattleStageName before
    the named stage. All three entries must only read the guarded panel.
    """
    check = dict(detail_title_task(code), next=['UsePrtsSuccessCheck'])
    return {name: dict(check) for name in ('StageBegin', 'LastBattleStageName', code)}


def write_fight_view(view, code):
    # A distinct config root prevents the preflight Stop guards reaching Fight,
    # and keeps the active stage guard out of all other MaaCore processes.
    destination = view / 'panel-fight'
    destination.mkdir(exist_ok=True)
    for name in ('cli.toml', 'profiles', 'tasks'):
        link = destination / name
        if not link.is_symlink():
            link.symlink_to(view / name)
    atomic_write_json(destination / 'resource/tasks/tasks.json', fight_panel_tasks(code), mode=0o600)


def select_route(root, code, provider, stage_id):
    native = native_navigation_stages(root)
    if code in native:
        if provider == 'auto':
            # Archived SideStories can still have legacy live-banner tasks in
            # MAA resources; prefer a verified cached custom archive route when
            # present without adding network I/O to offline regular fallback.
            try:
                route = load_navigation(root, offline=True, native_stages=native).route(stage_id or code)
            except (OSError, ValueError, KeyError, TypeError, PrtsError):
                route = None
            if route and route['provider'] == 'custom' and route['code'] == code and not route['raid']:
                return route
        return {'provider': 'maa', 'code': code}
    if provider == 'maa':
        raise PrtsError('navigation_failure', 'The planned installed task disappeared.')
    catalog = load_navigation(root, offline=provider == 'custom', native_stages=native)
    route = catalog.route(stage_id or code)
    if (route['code'] != code or route['raid'] or (provider == 'custom'
            and (not stage_id or route['stage_id'] != stage_id or route['kind'] != 'activity'))):
        raise PrtsError('stage_identity', 'The requested normal stage does not match the route.')
    return route


def main(argv=None):
    from .navigation_cli import execute_navigation
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--stage', required=True)
    parser.add_argument('--provider', choices=('maa', 'custom', 'auto'), required=True)
    parser.add_argument('--stage-id', default='')
    parser.add_argument('--address', required=True)
    parser.add_argument('--config-view', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    # The launcher holds the global device lock across this call and Fight.
    run = args.output.with_suffix('.work')
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    audit = {'status': 'failed', 'category': 'navigation_failure', 'stage': args.stage,
             'provider': args.provider, 'run_dir': str(run), 'consumes_sanity': False}
    try:
        route = select_route(args.root, args.stage, args.provider, args.stage_id)
        audit.update(navigation=route, provider=route['provider'])
        atomic_write_json(args.output, audit, mode=0o600)
        observed = execute_navigation(args.root, run, args.address, route, check_proxy=True)
        if observed['status'] == 'success':
            write_fight_view(args.config_view, args.stage)
            audit.pop('category')
        audit.update(observed)
    except PrtsError as exc:
        if exc.category == 'stage_unavailable':
            audit['category'] = 'stage_closed'
        elif args.provider == 'auto' and exc.category == 'stage_identity':
            audit['category'] = 'navigation_missing'
        elif args.provider == 'auto' and exc.category == 'navigation_data':
            audit['category'] = 'catalog_unavailable'
        audit['error'] = str(exc)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        audit['error'] = str(exc)
    atomic_write_json(args.output, audit, mode=0o600)
    return 0


if __name__ == '__main__':
    sys.exit(main())
